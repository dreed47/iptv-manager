"""Movies and series picker. Add and remove save the list. Refresh writes files."""

import asyncio
import datetime
import logging
import os
import re
import sqlite3
import threading
import time
import urllib.parse

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session

import config
import library_picks
import provider_pool
import xtream_server_routes as xtream
from models import DATA_DIR, Item, SessionLocal, get_app_config, get_db, set_app_config
from simple_view import templates

logger = logging.getLogger(__name__)
router = APIRouter()

_SEED = (
    (2, 210053606, "movie"),
    (2, 220004552, "series"),
)

_SCHEDULER_STARTED = False
_SCHEDULER_LOCK = threading.Lock()
_SCHEDULE_LAST_RUN_KEY = ""
_SCHEDULE_DEFAULT_TIME = "03:15"
_REFRESH_LOCK = threading.Lock()     # one refresh at a time writes the files


def picks_path() -> str:
    return os.path.join(DATA_DIR, "library_picks.db")


def library_dir() -> str:
    return os.environ.get("LIBRARY_DIR", "/app/library")


def _providers(db: Session):
    return db.query(Item).filter(Item.enabled == 1).order_by(Item.id).all()


def _selected_provider(db: Session, requested: str):
    providers = _providers(db)
    wanted = None
    if requested:
        try:
            wanted = int(requested)
        except ValueError:
            wanted = None
    if wanted is None:
        saved = get_app_config(db, "hdhr_provider_id")
        try:
            wanted = int(saved) if saved else None
        except ValueError:
            wanted = None
    for item in providers:
        if item.id == wanted:
            return item, providers
    return (providers[0] if providers else None), providers


async def _shared_accounts(item: Item | None, providers) -> list[str]:
    """Names of all accounts when they have the same lists, so there is nothing to choose between."""
    if item is None or len(providers) < 2:
        return []
    for other in providers:
        if other.id != item.id and not await asyncio.to_thread(provider_pool.same_lists, item.id, other.id):
            return []
    return [other.name for other in providers]


def _kind(value: str) -> str:
    return "series" if value == "series" else "movie"


def _clean_lang(value: str | None) -> str:
    text = (value or "EN").strip().upper()
    if text in ("ALL", "NONE"):
        return text
    if len(text) in (2, 3, 4) and text.isalpha():
        return text
    return "EN"


def _seed_once(con, catalog_path: str) -> None:
    row = con.execute("SELECT value FROM meta WHERE key = 'seeded'").fetchone()
    if row:
        return
    if os.path.isfile(catalog_path):
        catalog = sqlite3.connect(catalog_path)
        try:
            for provider_id, stream_id, stream_type in _SEED:
                found = catalog.execute(
                    "SELECT name, stream_type FROM streams WHERE stream_id = ?",
                    (stream_id,),
                ).fetchone()
                if found and found[1] == stream_type:
                    library_picks.add_pick(con, provider_id, stream_id, stream_type, found[0])
        finally:
            catalog.close()
    con.execute("INSERT INTO meta (key, value) VALUES ('seeded', '1')")
    con.commit()


def _catalog_row(catalog_path: str, stream_id: int):
    con = sqlite3.connect(catalog_path)
    con.row_factory = sqlite3.Row
    try:
        row = con.execute("SELECT * FROM streams WHERE stream_id = ?", (int(stream_id),)).fetchone()
        return dict(row) if row else None
    finally:
        con.close()


def _back(provider_id: int, kind: str, **extra) -> str:
    params = {"provider": str(provider_id), "kind": kind}
    for key, value in extra.items():
        if value:
            params[key] = str(value)
    return "/library?" + urllib.parse.urlencode(params)


def _clean_schedule_time(value: str) -> str:
    text = (value or "").strip()
    try:
        parsed = datetime.datetime.strptime(text, "%H:%M")
        return parsed.strftime("%H:%M")
    except ValueError:
        return _SCHEDULE_DEFAULT_TIME


def _nightly_schedule(db: Session) -> tuple[bool, str]:
    enabled_raw = (get_app_config(db, "library_nightly_enabled", "0") or "0").strip()
    enabled = enabled_raw in ("1", "true", "yes", "on")
    when = _clean_schedule_time(get_app_config(db, "library_nightly_time", _SCHEDULE_DEFAULT_TIME))
    return enabled, when


def _refresh_library_for_provider(db: Session, provider_id: int) -> dict:
    with _REFRESH_LOCK:
        return _write_library_for_provider(db, provider_id)


def _write_library_for_provider(db: Session, provider_id: int) -> dict:
    item = db.query(Item).filter(Item.id == provider_id, Item.enabled == 1).first()
    if not item or not item.slug or not item.proxy_username or not item.proxy_password:
        return {"ok": False, "error": "Provider is missing a proxy login", "written": 0, "removed": 0, "failed": 0}

    catalog_path = os.path.join(config.M3U_DIR, f"catalog_{item.id}.db")
    con = library_picks.connect(picks_path())
    try:
        movies = library_picks.list_picks(con, item.id, "movie")
        series = library_picks.list_picks(con, item.id, "series")
        keep = library_picks.other_provider_dirs(con, item.id)
    finally:
        con.close()

    files = {}
    failed = 0
    base = config.ADVERTISED_BASE_URL
    for stream_id, name in movies:
        row = _catalog_row(catalog_path, stream_id)
        ext = ""
        if row:
            try:
                ext = _movie_ext(stream_id, row.get("tvg_id") or "", row.get("item_id") or item.id, db)
            except Exception:
                logger.warning("movie refresh failed for stream %s", stream_id)
                ext = ""
        if not ext:
            failed += 1
            keep.append(os.path.dirname(library_picks.movie_relpath(name)))
            continue
        files[library_picks.movie_relpath(name)] = library_picks.movie_stream_url(
            base, item.slug, item.proxy_username, item.proxy_password, stream_id, ext
        )

    for stream_id, name in series:
        row = _catalog_row(catalog_path, stream_id)
        episodes = {}
        if row:
            try:
                info = xtream._fetch_series_info_from_row(row, db)
                episodes = info.get("episodes") or {}
            except Exception:
                logger.warning("series refresh failed for stream %s", stream_id)
                episodes = {}
        if isinstance(episodes, list):
            episodes = {"1": episodes}
        if not episodes:
            failed += 1
            keep.append(f"TV/{library_picks.series_folder(name)}")
            continue
        for season, eps in episodes.items():
            for ep in eps:
                episode_num = ep.get("episode_num")
                season_num = ep.get("season") or season
                episode_id = ep.get("id")
                if episode_num in (None, "") or not episode_id:
                    continue
                ext = library_picks.safe_ext(ep.get("container_extension") or "mp4")
                rel = library_picks.episode_relpath(name, season_num, episode_num)
                files[rel] = library_picks.episode_stream_url(
                    base, item.slug, item.proxy_username, item.proxy_password, episode_id, ext
                )

    stats = library_picks.write_tree(library_dir(), files, keep_prefixes=keep)
    logger.info(
        "library refresh provider=%s written=%s removed=%s failed=%s",
        item.id, stats["written"], stats["removed"], failed,
    )
    return {
        "ok": True,
        "provider_id": item.id,
        "written": int(stats.get("written", 0)),
        "removed": int(stats.get("removed", 0)),
        "failed": int(failed),
    }


def run_nightly_library_refresh() -> None:
    """Refresh selected movies/series for all enabled providers."""
    with SessionLocal() as db:
        providers = db.query(Item).filter(Item.enabled == 1).order_by(Item.id).all()
        for item in providers:
            try:
                result = _refresh_library_for_provider(db, item.id)
                if not result.get("ok"):
                    logger.warning("nightly library refresh skipped provider=%s: %s", item.id, result.get("error"))
            except Exception as exc:
                logger.warning("nightly library refresh failed provider=%s: %s", item.id, exc, exc_info=True)


def start_library_refresh_scheduler() -> None:
    global _SCHEDULER_STARTED, _SCHEDULE_LAST_RUN_KEY
    if _SCHEDULER_STARTED:
        return
    _SCHEDULER_STARTED = True

    def _run():
        global _SCHEDULE_LAST_RUN_KEY
        while True:
            try:
                with SessionLocal() as db:
                    enabled, schedule_time = _nightly_schedule(db)
                now = datetime.datetime.now()
                minute_key = now.strftime("%Y-%m-%d %H:%M")
                if enabled and now.strftime("%H:%M") == schedule_time:
                    with _SCHEDULER_LOCK:
                        if _SCHEDULE_LAST_RUN_KEY != minute_key:
                            _SCHEDULE_LAST_RUN_KEY = minute_key
                            logger.info("nightly library refresh starting at %s", schedule_time)
                            run_nightly_library_refresh()
                            logger.info("nightly library refresh completed")
            except Exception as exc:
                logger.warning("nightly library scheduler error: %s", exc, exc_info=True)
            time.sleep(20)

    thread = threading.Thread(target=_run, name="library-nightly-refresh", daemon=True)
    thread.start()
    logger.info("library nightly refresh scheduler started")


_TMDB_SIZE = re.compile(r"^https?://image\.tmdb\.org/t/p/[^/]+/")


def _poster(url: str) -> str:
    """Poster address for the page: TMDB pictures in a small size, other web pictures as they are."""
    url = (url or "").strip()
    if _TMDB_SIZE.match(url):
        return _TMDB_SIZE.sub("https://image.tmdb.org/t/p/w185/", url)
    return url if url.startswith(("http://", "https://")) else ""


def _posters(catalog_path: str, stream_ids) -> dict:
    ids = [int(stream_id) for stream_id in stream_ids]
    found = {}
    if not ids or not os.path.isfile(catalog_path):
        return found
    con = sqlite3.connect(catalog_path)
    try:
        for start in range(0, len(ids), 500):
            part = ids[start:start + 500]
            marks = ",".join("?" * len(part))
            for stream_id, logo in con.execute(f"SELECT stream_id, logo FROM streams WHERE stream_id IN ({marks})", part):
                found[int(stream_id)] = _poster(logo)
    except sqlite3.Error:
        logger.warning("could not read posters from the catalog")
    finally:
        con.close()
    return found


def _cards(catalog_path: str, rows, kind: str, picked=()) -> list[dict]:
    posters = _posters(catalog_path, [row[0] for row in rows])
    return [
        {
            "id": row[0],
            "kind": kind,
            "name": library_picks.clean_title(row[1]),
            "language": library_picks.language_of(row[1]),
            "poster": posters.get(int(row[0]), ""),
            "picked": row[0] in picked,
        }
        for row in rows
    ]


def _sort_title(card: dict) -> str:
    """A to Z the way a shelf is sorted: without a leading article."""
    return re.sub(r"^(the|a|an)\s+", "", card["name"].casefold())


def last_refresh() -> datetime.datetime | None:
    """When Refresh last ran, or None when it never has."""
    try:
        with open(os.path.join(library_dir(), ".refresh"), encoding="utf-8") as stamp:
            return datetime.datetime.fromisoformat(stamp.read().strip())
    except (OSError, ValueError):
        return None


def _when(moment: datetime.datetime | None) -> str:
    """Local time in plain words, such as "today at 5:00 AM"."""
    if moment is None:
        return ""
    local = moment.astimezone()
    days = (datetime.datetime.now().astimezone().date() - local.date()).days
    day = {0: "today", 1: "yesterday"}.get(days) or f"{local:%b} {local.day}"
    return f"{day} at {local.hour % 12 or 12}:{local:%M %p}"


def _clock(value: str) -> str:
    """05:00 as 5:00 AM."""
    hour, minute = (int(part) for part in value.split(":"))
    return f"{hour % 12 or 12}:{minute:02d} {'AM' if hour < 12 else 'PM'}"


def _load_page(item: Item, kind: str, q: str, lang: str) -> dict:
    """Everything that reads the big catalog, so the page can do it in a thread."""
    catalog_path = os.path.join(config.M3U_DIR, f"catalog_{item.id}.db")
    con = library_picks.connect(picks_path())
    try:
        _seed_once(con, catalog_path)
        picks = {each: library_picks.list_picks(con, item.id, each) for each in ("movie", "series")}
    finally:
        con.close()
    found = {"movie": [], "series": []}
    if q:
        for each in found:
            rows = library_picks.search_catalog(catalog_path, each, q, [], language=lang)
            found[each] = _cards(catalog_path, rows, each, {row[0] for row in picks[each]})
    return {
        "counts": {each: len(rows) for each, rows in picks.items()},
        "selected": sorted(_cards(catalog_path, picks[kind], kind), key=_sort_title),
        "found": found,
        "languages": library_picks.list_languages(catalog_path, kind),
    }


@router.get("/library", response_class=HTMLResponse)
async def library_page(
    request: Request,
    provider: str = "",
    kind: str = "movie",
    q: str = "",
    added: str = "",
    removed: str = "",
    refreshed: str = "",
    failed: str = "",
    error: str = "",
    scheduled: str = "",
    db: Session = Depends(get_db),
):
    item, providers = _selected_provider(db, provider)
    selected_kind = _kind(kind)
    selected_lang = _clean_lang(get_app_config(db, "library_language"))
    loaded = {
        "counts": {"movie": 0, "series": 0},
        "selected": [],
        "found": {"movie": [], "series": []},
        "languages": [],
    }
    undo = None
    ready = not item or await asyncio.to_thread(xtream.catalog_ready, item.id)
    if not ready:
        xtream.prepare_catalog(item.id)
    if item and ready:
        loaded = await asyncio.to_thread(_load_page, item, selected_kind, q, selected_lang)
        if removed.isdigit():
            row = _catalog_row(os.path.join(config.M3U_DIR, f"catalog_{item.id}.db"), int(removed))
            if row and row.get("stream_type") == selected_kind:
                undo = {"id": int(removed), "name": library_picks.clean_title(row["name"])}

    nightly_enabled, nightly_time = _nightly_schedule(db)
    rendered = templates.get_template("library.html").render({
        "request": request,
        "friendly_name": "IPTV Manager",
        "page_title": "Movies and series",
        "active_page": "library",
        "providers": providers,
        "provider": item,
        "ready": ready,
        "shared": await _shared_accounts(item, providers),
        "kind": selected_kind,
        "q": q,
        "lang": selected_lang,
        **loaded,
        "added": added,
        "removed": removed,
        "undo": undo,
        "refreshed": refreshed,
        "failed": failed,
        "error": error,
        "scheduled": scheduled,
        "last_refresh": _when(last_refresh()),
        "nightly_enabled": nightly_enabled,
        "nightly_time": nightly_time,
        "nightly_text": _clock(nightly_time),
    })
    return HTMLResponse(rendered)


@router.post("/library/add")
async def library_add(
    provider_id: int = Form(...),
    kind: str = Form(...),
    stream_id: int = Form(...),
    q: str = Form(""),
    db: Session = Depends(get_db),
):
    selected_kind = _kind(kind)
    item = db.query(Item).filter(Item.id == provider_id, Item.enabled == 1).first()
    if not item:
        return RedirectResponse("/library?error=Provider+not+found", status_code=303)
    row = _catalog_row(os.path.join(config.M3U_DIR, f"catalog_{item.id}.db"), stream_id)
    if not row or row.get("stream_type") != selected_kind:
        return RedirectResponse(_back(item.id, selected_kind, error="Title+not+found"), status_code=303)
    con = library_picks.connect(picks_path())
    try:
        library_picks.add_pick(con, item.id, stream_id, selected_kind, row["name"])
    finally:
        con.close()
    return RedirectResponse(_back(item.id, selected_kind, q=q, added="1"), status_code=303)


@router.post("/library/remove")
async def library_remove(
    provider_id: int = Form(...),
    kind: str = Form(...),
    stream_id: int = Form(...),
    q: str = Form(""),
    db: Session = Depends(get_db),
):
    con = library_picks.connect(picks_path())
    try:
        library_picks.remove_pick(con, provider_id, stream_id)
    finally:
        con.close()
    return RedirectResponse(_back(provider_id, _kind(kind), q=q, removed=str(stream_id)), status_code=303)


@router.post("/library/language")
async def library_language_save(
    lang: str = Form("EN"),
    provider_id: int = Form(0),
    kind: str = Form("movie"),
    q: str = Form(""),
    db: Session = Depends(get_db),
):
    """The language that searches use, until it is changed again."""
    set_app_config(db, "library_language", _clean_lang(lang))
    return RedirectResponse(_back(provider_id, _kind(kind), q=q), status_code=303)


@router.post("/library/schedule")
async def library_schedule_save(
    nightly_enabled: str = Form("0"),
    nightly_time: str = Form(_SCHEDULE_DEFAULT_TIME),
    provider_id: int = Form(0),
    kind: str = Form("movie"),
    db: Session = Depends(get_db),
):
    enabled = "1" if nightly_enabled in ("1", "true", "on", "yes") else "0"
    schedule_time = _clean_schedule_time(nightly_time)
    set_app_config(db, "library_nightly_enabled", enabled)
    set_app_config(db, "library_nightly_time", schedule_time)
    return RedirectResponse(
        _back(provider_id, _kind(kind), scheduled="1"),
        status_code=303,
    )


def _movie_ext(stream_id: int, tvg_id: str, item_id: int, db: Session) -> str:
    upstream = xtream._fetch_vod_url(stream_id, tvg_id, item_id, db)
    if not upstream or "." not in upstream.rsplit("/", 1)[-1]:
        return ""
    return library_picks.safe_ext(upstream.rsplit(".", 1)[-1])


@router.post("/library/refresh")
async def library_refresh(
    provider_id: int = Form(...),
    kind: str = Form("movie"),
    db: Session = Depends(get_db),
):
    try:
        # In a thread: it asks the provider about each title, and live TV must keep flowing meanwhile.
        result = await asyncio.to_thread(_refresh_library_for_provider, db, provider_id)
    except Exception:
        logger.exception("library refresh write failed")
        return RedirectResponse(_back(provider_id, _kind(kind), error="Refresh+failed"), status_code=303)

    if not result.get("ok"):
        return RedirectResponse(_back(provider_id, _kind(kind), error=result.get("error") or "Refresh+failed"), status_code=303)

    return RedirectResponse(
        _back(
            provider_id,
            _kind(kind),
            refreshed=str(result.get("written", 0)),
            failed=str(result.get("failed", 0)) if result.get("failed", 0) else "",
        ),
        status_code=303,
    )
