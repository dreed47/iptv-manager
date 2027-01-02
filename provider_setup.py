"""First setup: check a new provider in plain words, then get its channels and say how far it is.

One provider, one job. The state is saved, so closing the page or restarting the app loses nothing.
"""
import datetime
import json
import logging
import os
import threading
import time
import urllib.parse
from dataclasses import dataclass

import requests

import config
import simple_view
from m3u_service import fetch_m3u, run_hdhr_playlist_build
from models import Item, SessionLocal, get_app_config, set_app_config
from redact import redact
from services import create_item, update_item

logger = logging.getLogger(__name__)

STATE, PROVIDER = "setup_state", "setup_provider_id"
GETTING, FAILED, DONE = "getting", "failed", "done"
STEPS = ("signin", "live", "movie", "series", "saving", "guide")
_TIMEOUT = 15           # seconds
_ASK_AGAIN = 3          # seconds
_WAITS = (5, 15, 30)    # seconds before each new try of the first download
_STREAMS_MAX = 50
_ANSWER_MAX = 1_000_000  # bytes


@dataclass
class Login:
    server: str
    username: str
    password: str


def read_login(server: str, username: str, password: str) -> tuple[Login, bool]:
    """What a person typed, cleaned up, and whether they gave http:// or https:// themselves.
    Providers often send one long link, so a login inside the pasted address counts too."""
    text = "".join((server or "").split())
    has_scheme = "://" in text
    try:
        parts = urllib.parse.urlsplit(text if has_scheme else f"http://{text}")
        host, port = parts.hostname, parts.port
    except ValueError:
        parts, host, port = None, None, None
    username, password = (username or "").strip(), (password or "").strip()
    if not host or parts.scheme.lower() not in ("http", "https"):
        return Login("", username, password), has_scheme
    query = urllib.parse.parse_qs(parts.query)
    username = username or query.get("username", [""])[0]
    password = password or query.get("password", [""])[0]
    # Keep a folder in front of the page name, drop the page itself.
    path = parts.path.rstrip("/")
    if path.endswith(".php"):
        path = path.rpartition("/")[0]
    host = f"[{host}]" if ":" in host else host
    address = f"{parts.scheme.lower()}://{host}{f':{port}' if port else ''}{path}"
    return Login(address, username, password), has_scheme


def _ask(login: Login, timeout: float | None = None) -> tuple[int, bytes]:
    """Status and body. A login answer is tiny, so stop reading anything that goes on and on."""
    with requests.get(f"{login.server}/player_api.php", timeout=timeout or _TIMEOUT, stream=True,
                      params={"username": login.username, "password": login.password},
                      headers={"User-Agent": config.PROXY_USER_AGENT}) as reply:
        body = b""
        for piece in reply.iter_content(65536):
            body += piece
            if len(body) > _ANSWER_MAX:
                break
        return reply.status_code, body


def _no(message: str, **more) -> dict:
    return {"ok": False, "message": message, **more}


def _date(stamp) -> datetime.datetime | None:
    try:
        return datetime.datetime.fromtimestamp(int(stamp)) if int(stamp) > 0 else None
    except (ValueError, TypeError, OverflowError, OSError):
        return None


def _long_date(day: datetime.datetime) -> str:
    return f"{day:%B} {day.day}, {day.year}"


def check(server: str, username: str, password: str, timeout: float | None = None) -> tuple[dict, Login]:
    """Ask the provider if this login works. The answer never holds the login or an address.

    "refused" in the answer says why the provider turned the account down: ended, off, login, or
    blocked. Without it, a failed check says nothing about the account."""
    login, has_scheme = read_login(server, username, password)
    if not (server or "").strip():
        return _no("Type the server address your provider sent you."), login
    if not login.server:
        return _no("That doesn't look like a server address. Example: http://example.com:8080"), login
    if not login.username or not login.password:
        return _no("Type the username and the password your provider sent you."), login
    try:
        try:
            code, body = _ask(login, timeout)
        except requests.exceptions.ConnectionError:
            if has_scheme:
                raise
            login.server = login.server.replace("http://", "https://", 1)
            code, body = _ask(login, timeout)
        if code == 404:     # some providers answer this when asked twice in a row
            time.sleep(_ASK_AGAIN)
            code, body = _ask(login, timeout)
    except requests.exceptions.Timeout:
        return _no("The provider didn't answer in time. Check the address and the number after the colon, or try again in a few minutes."), login
    except requests.exceptions.ConnectionError as error:
        logger.warning(f"Setup check: {redact(error)}")
        return _no("Nothing answers at that address. Check the spelling. If your provider gave you "
                   "a number after a colon, such as :8080, include it."), login
    except (requests.exceptions.RequestException, UnicodeError) as error:
        logger.warning(f"Setup check: {redact(error)}")
        return _no("That address doesn't work. Check it against what your provider sent you."), login
    return _read_answer(code, body), login


def _read_answer(code: int, body: bytes) -> dict:
    if code in (401, 403):
        return _no("The provider refused this login. Check the username and password. Big and small letters matter.",
                   refused="blocked")
    if code == 429 or code >= 500:
        return _no("The provider's server has a problem right now. Try again in a few minutes.")
    not_iptv = _no("That address works, but it isn't an IPTV login address. Use the server address "
                   "from your provider, not their website.")
    try:
        user = json.loads(body).get("user_info")
        answer = user.get("auth")
    except (ValueError, AttributeError):
        return not_iptv
    if code >= 400:
        return not_iptv
    if str(answer) != "1":
        return _no("Wrong username or password. Check both. Big and small letters matter.", refused="login")
    status, ends = str(user.get("status") or "").strip(), _date(user.get("exp_date"))
    if status.lower() == "expired" or (ends and ends < datetime.datetime.now()):
        past = ends if ends and ends < datetime.datetime.now() else None
        when = f" on {_long_date(past)}" if past else ""
        return _no(f"The login is right, but this account ended{when}. Renew it with your provider.",
                   refused="ended", ended=past.strftime("%b %d, %Y") if past else "")
    if status.lower() in ("banned", "disabled"):
        return _no("The login is right, but your provider turned this account off. Ask them why.", refused="off")
    try:
        streams = min(max(int(user.get("max_connections") or 0), 0), _STREAMS_MAX)
    except (ValueError, TypeError):
        streams = 0
    message = "It works."
    if ends:
        message += f" Your account runs until {_long_date(ends)}."
    if streams:
        message += f" It allows {streams} stream{'' if streams == 1 else 's'} at the same time."
    return {"ok": True, "message": message, "streams": streams, "status": status,
            "ends": ends.strftime("%b %d, %Y") if ends else ""}


# ---------------------------------------------------------------------------
# The saved provider and its first download
# ---------------------------------------------------------------------------

_lock = threading.Lock()        # one provider is made, and one download runs, at a time
_running = False
_step = ""
_counts: dict[str, int] = {}
_problem = ""
_again = False          # the provider said no, and the download tries again


def _playlist(item_id: int) -> str:
    return os.path.join(config.M3U_DIR, f"xtream_playlist_{item_id}.m3u")


def _has_channels(item_id: int) -> bool:
    try:
        return os.path.getsize(_playlist(item_id)) > len("#EXTM3U\n")
    except OSError:
        return False


def state(db) -> tuple[str, Item | None]:
    """Where setup is: '' (no provider yet), getting, failed or done. An install that had
    its provider before setup existed is done."""
    number = get_app_config(db, PROVIDER)
    item = db.query(Item).filter(Item.id == int(number)).first() if number else None
    if not item:
        return (DONE if db.query(Item.id).first() else ""), None
    saved = get_app_config(db, STATE) or DONE
    # Fetched by hand on the provider page, after setup gave up.
    if saved == FAILED and not _running and _has_channels(item.id):
        return DONE, item
    return saved, item


def _save_state(value: str) -> None:
    with SessionLocal() as db:
        set_app_config(db, STATE, value)


def save_provider(login: Login, answer: dict, streams: int) -> bool:
    """Keep the checked login and start the download. False when setup isn't open for it."""
    with _lock:
        with SessionLocal() as db:
            where, item = state(db)
            if where not in ("", FAILED) or _running:
                return False
            fields = {"server_url": login.server, "username": login.username, "user_pass": login.password,
                      "max_sessions": min(max(streams, 1), _STREAMS_MAX)}
            if item:
                item = update_item(db, item.id, **fields)
            else:
                item = create_item(db, "My provider", languages=None, includes=None, excludes=None,
                                   m3u_refresh_hours=24, **fields)
            if not item:
                return False
            item.provider_status, item.provider_exp_date = answer["status"], answer["ends"]
            for key, value in ((PROVIDER, item.id), (STATE, GETTING),
                               ("hdhr_provider_id", item.id), ("hdhr_stream_provider_id", item.id),
                               (simple_view.KEY, 1)):
                set_app_config(db, key, str(value))
            db.commit()
            item_id = item.id
        _start(item_id)
    return True


def _start(item_id: int) -> None:
    """The caller holds the lock."""
    global _running, _step, _problem, _again
    _running, _step, _problem, _again = True, STEPS[0], "", False
    _counts.clear()
    threading.Thread(target=_run, args=(item_id,), name="first-setup", daemon=True).start()


def resume() -> None:
    """Go on with a download that a restart cut off."""
    with _lock:
        with SessionLocal() as db:
            where, item = state(db)
            if where == GETTING and not _running:
                _start(item.id)


def retry() -> None:
    with _lock:
        with SessionLocal() as db:
            where, item = state(db)
            if where != FAILED or _running:
                return
            item_id = item.id
            set_app_config(db, STATE, GETTING)
        _start(item_id)


def _on_step(step: str, **counts) -> None:
    global _step, _again
    _step, _again = step, False
    _counts.update(counts)


def _download(item_id: int) -> str:
    """One try. What went wrong, or nothing."""
    ok, message, _ = fetch_m3u(item_id, on_step=_on_step)
    if not ok:
        logger.warning(f"First setup: {redact(message)}")
        return "Your provider didn't send its channel list. This is often short-lived."
    if not _has_channels(item_id):
        return "Your provider sent an empty channel list. This is often short-lived."
    return ""


def _run(item_id: int) -> None:
    global _running, _problem, _step, _again
    problem = ""
    try:
        problem = _download(item_id)
        # The login was just checked, so a no is most likely a provider that wants a pause.
        for wait in _WAITS:
            if not problem:
                break
            _counts.clear()
            _step, _again = STEPS[0], True
            time.sleep(wait)
            problem = _download(item_id)
        if not problem:
            run_hdhr_playlist_build()
    except Exception as error:
        logger.exception("First setup failed")
        problem = "Your provider's lists could not be saved. Check that this computer has free disk space." \
            if isinstance(error, OSError) and not isinstance(error, requests.exceptions.RequestException) \
            else "Something went wrong while getting your channels."
    try:
        _save_state(FAILED if problem else DONE)
    finally:
        with _lock:
            _problem, _running = problem, False


def progress() -> dict:
    with SessionLocal() as db:
        where, _ = state(db)
    if _running:
        where = GETTING
    return {"state": where, "step": _step, "counts": dict(_counts), "again": _running and _again,
            "problem": _problem or ("Getting your channels didn't finish." if where == FAILED else "")}
