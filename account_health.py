"""
account_health.py — Knows which provider accounts ended or had their login refused.

Streams then start on another account with the same lists, and the Home page says what to fix.
Only a clear "no" from the provider counts. A provider that is down, slow or out of free
connections says nothing about the account, so that never marks it.

Kept in memory: a restart looks again.
"""
import logging
import threading
import time
from dataclasses import dataclass

import provider_setup
from models import Item, SessionLocal

logger = logging.getLogger(__name__)

_FRESH_SECS = 60            # failing streams ask the provider at most this often
_ASK_AGAIN_SECS = 3         # a refusal counts when the provider repeats it
_PLAY_TIMEOUT = 5           # a viewer is waiting
_TICK_SECS = 300
_RECHECK_SECS = 3600
_RECHECK_REFUSED_SECS = 900 # so a renewed account comes back by itself

_WORDS = {
    "ended": "This subscription ended{when}. Renew it with your provider.",
    "off": "Your provider turned this account off. Ask them why.",
    "login": "Your provider doesn't accept this username and password anymore. Check them, or ask your provider for new ones.",
    "blocked": "Your provider refuses this account. Check the username and password, or ask your provider.",
}
_STATUS = {"ended": "Expired", "off": "Disabled", "login": "Refused", "blocked": "Refused"}


@dataclass
class _Record:
    login: tuple
    checked: float
    problem: str = ""       # empty: nothing known to be wrong
    since: float = 0


_records: dict[int, _Record] = {}
_locks: dict[int, threading.Lock] = {}
_guard = threading.Lock()


def _login(account) -> tuple:
    return account.server_url, account.username, account.user_pass


def _known(account) -> _Record | None:
    """What was found for this account. A changed login starts from nothing."""
    record = _records.get(account.id)
    return record if record and record.login == _login(account) else None


def refused(account) -> bool:
    """Whether the account is known to be refused. Asks nobody."""
    record = _known(account)
    return bool(record and record.problem)


def forget(account_id: int) -> None:
    """The account was just seen working."""
    _records.pop(account_id, None)


def _problem(answer: dict, stream_failed: bool) -> str | None:
    """The problem in words, "" when the account works, or None when the answer doesn't tell."""
    if answer["ok"]:
        return ""
    kind = answer.get("refused")
    # A bare 401 or 403 can also be the provider's firewall, so alone it proves nothing.
    if not kind or (kind == "blocked" and not stream_failed):
        return None
    when = f" on {answer['ended']}" if answer.get("ended") else ""
    return _WORDS[kind].format(when=when)


def check(account, *, stream_failed: bool = False) -> bool:
    """Ask the provider about the account, and say whether it is refused. Blocks: never call it on
    the event loop."""
    with _guard:
        lock = _locks.setdefault(account.id, threading.Lock())
    with lock:
        before = _known(account)
        if stream_failed and before and time.time() - before.checked < _FRESH_SECS:
            return bool(before.problem)

        def ask():
            reply = provider_setup.check(*_login(account), timeout=_PLAY_TIMEOUT if stream_failed else None)[0]
            return reply, _problem(reply, stream_failed)

        answer, problem = ask()
        if problem and not (before and before.problem):
            time.sleep(_ASK_AGAIN_SECS)
            answer, problem = ask()
        had = before.problem if before else ""
        now = time.time()
        found = had if problem is None else problem
        _records[account.id] = _Record(_login(account), now, found, before.since if before and had and found else now)
        if found and not had:
            logger.warning(f"Provider {account.id} is refused: {found}")
        elif had and not found:
            logger.info(f"Provider {account.id} works again")
        if problem is not None:
            _save(account, answer)
        return bool(found)


def _save(account, answer: dict) -> None:
    """Keep the state shown on the provider pages up to date."""
    try:
        with SessionLocal() as db:
            item = db.get(Item, account.id)
            if item is None or _login(item) != _login(account):
                return
            status = answer["status"] if answer["ok"] else _STATUS[answer["refused"]]
            ends = answer["ends"] if answer["ok"] else answer.get("ended") or item.provider_exp_date
            if (item.provider_status, item.provider_exp_date) != (status, ends):
                item.provider_status, item.provider_exp_date = status, ends
                db.commit()
    except Exception as exc:
        logger.warning(f"Could not save the state of provider {account.id}: {type(exc).__name__}")


def stream_refused(account_id: int, url: str) -> bool:
    """A stream from this account failed. Is the account the reason? Blocks, and never raises.
    Addresses without the account's login, such as an antenna channel's, are never the account's fault."""
    import provider_pool    # it reads this module's answers
    if not provider_pool.has_login(url):
        return False
    try:
        with SessionLocal() as db:
            item = db.get(Item, account_id)
            account = provider_pool.account_of(item) if item else None
        return bool(account and provider_pool.owner_of([account], url) and check(account, stream_failed=True))
    except Exception as exc:
        logger.warning(f"Could not check provider {account_id}: {type(exc).__name__}")
        return False


def explain(account_id: int) -> str:
    record = _records.get(account_id)
    return record.problem if record else ""


def _enabled() -> list:
    import provider_pool
    with SessionLocal() as db:
        return [provider_pool.account_of(item) for item in provider_pool._enabled(db)
                if item.server_url and item.username and item.user_pass]


def _stand_in_for(account, others: list):
    import provider_pool
    return next((other for other in others if other.id != account.id and not refused(other)
                 and provider_pool.same_lists(account.id, other.id)), None)


def asker(account):
    """Who to ask about a movie or series of this account: itself, or another one with the same lists
    while it is refused."""
    if not refused(account):
        return account
    return _stand_in_for(account, _enabled()) or account


def problems() -> list[dict]:
    """The refused accounts, for the Home page and IPTV Me. Never holds a login or an address."""
    accounts = _enabled()
    return [{"id": account.id, "name": account.name or f"Provider {account.id}",
             "message": explain(account.id), "since": int(_records[account.id].since),
             "covered": _stand_in_for(account, accounts) is not None}
            for account in accounts if refused(account)]


def check_due() -> None:
    """Look at every enabled account whose turn it is. A disabled account is left alone."""
    for account in _enabled():
        record = _known(account)
        wait = _RECHECK_REFUSED_SECS if record and record.problem else _RECHECK_SECS
        if record is None or time.time() - record.checked >= wait:
            check(account)


async def watch() -> None:
    import asyncio
    await asyncio.sleep(60)     # let the start finish first
    while True:
        try:
            await asyncio.to_thread(check_due)
        except Exception as exc:
            logger.warning(f"Could not check the provider accounts: {type(exc).__name__}")
        await asyncio.sleep(_TICK_SECS)
