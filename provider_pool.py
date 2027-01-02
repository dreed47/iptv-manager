"""Picks the provider account that plays a stream.

Someone with two accounts at the same provider has the same channels, movies and series twice.
This module treats such accounts as one pool: a stream starts on the first account with a free
connection, so two screens can play different things without anyone choosing an account.

An account joins the pool only when it is enabled and its lists match (see same_lists). A stream
address that belongs to no account in the pool, such as an antenna channel, is left alone.

Two kinds of client ask for streams. A TV running the iptv-me app is one screen with its own
address, so whatever it played before is over when it asks for something new. Plex and Jellyfin send
every viewer's stream from one address, so their other streams count as other people's.
"""
import asyncio
import logging
import os
import re
import sqlite3
import threading
import time
from contextlib import closing
from dataclasses import dataclass
from urllib.parse import unquote

import account_health
import config
import hdhomerun_routes as hdhr
from models import Item, get_app_config
from fastapi import HTTPException
from streaming import metrics as stream_metrics, output_ts, registry

logger = logging.getLogger(__name__)

_SAMPLE = 200
_MOST_TUNERS = 8    # an account set to "unlimited" counts as 99 streams
_MATCH = 0.9        # accounts refresh at different moments, so a few titles may differ
# Providers rename event channels every day, and one account's list can be days older than the other's.
# The numbers stay, so they decide. The names only tell two providers with the same numbers apart.
_LIVE_NAMES = 0.5
_ADDRESS = re.compile(r"^https?://[^/]+/(live|movie|series)/([^/]+)/([^/]+)/(.+)$")


@dataclass(frozen=True)
class Account:
    """What playing needs to know about a provider account. Outlives the database session."""
    id: int
    name: str
    server_url: str
    username: str
    user_pass: str
    limit: int


@dataclass(frozen=True)
class Choice:
    account: Account
    url: str
    engine_limit: int       # connections the account has left for live channels


class AllBusy(Exception):
    """Other viewers hold every connection of every account."""


def account_of(item) -> Account:
    limit = int(item.max_sessions) if item.max_sessions is not None else 1
    return Account(item.id, item.name, item.server_url, item.username, item.user_pass, max(1, limit))


# --- Which accounts have the same lists ---------------------------------------------------------

_same: dict[tuple[int, int], tuple[tuple, bool]] = {}


def _catalog(item_id: int) -> str:
    return os.path.join(config.M3U_DIR, f"catalog_{item_id}.db")


def _channels(item_id: int) -> str:
    return os.path.join(config.M3U_DIR, f"m3u_browser_index_{item_id}.db")


def _stamp(path: str) -> float | None:
    try:
        return os.stat(path).st_mtime
    except OSError:
        return None


def _open_db(path: str):
    return closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True))


def _titles_match(a: int, b: int, kind: str) -> bool | None:
    """None when neither account lists any."""
    with _open_db(_catalog(a)) as first, _open_db(_catalog(b)) as second:
        sample = first.execute(
            "SELECT stream_id, name FROM streams WHERE item_id = ? AND stream_type = ? ORDER BY RANDOM() LIMIT ?",
            (a, kind, _SAMPLE),
        ).fetchall()
        if not sample:
            other = second.execute(
                "SELECT 1 FROM streams WHERE item_id = ? AND stream_type = ? LIMIT 1", (b, kind)).fetchone()
            return False if other else None
        shift = (b - a) * 100_000_000       # numbers start with the account's own id
        found = sum(
            second.execute("SELECT name FROM streams WHERE stream_id = ?", (number + shift,)).fetchone() == (name,)
            for number, name in sample
        )
    return found >= len(sample) * _MATCH


def _live_match(a: int, b: int) -> bool | None:
    """None when there is no channel list to compare."""
    if _stamp(_channels(a)) is None or _stamp(_channels(b)) is None:
        return None

    def channels(item_id: int) -> dict:
        with _open_db(_channels(item_id)) as con:
            return {stream_metrics.channel_key(0, url)[1]: name
                    for name, url in con.execute("SELECT name, url FROM channels WHERE url LIKE '%/live/%'")}

    first, second = channels(a), channels(b)
    if not first or not second:
        return False if first or second else None
    shared = first.keys() & second.keys()
    same_names = sum(first[number] == second[number] for number in shared)
    return len(shared) >= len(first) * _MATCH and same_names >= len(shared) * _LIVE_NAMES


def same_lists(a: int, b: int) -> bool:
    """Whether two accounts offer the same channels, movies and series. Remembers the answer
    until a list changes."""
    if _stamp(_catalog(a)) is None or _stamp(_catalog(b)) is None:
        return False
    stamps = tuple(_stamp(path) for path in (_catalog(a), _catalog(b), _channels(a), _channels(b)))
    known = _same.get((a, b))
    if known and known[0] == stamps:
        return known[1]
    try:
        checks = [_titles_match(a, b, "movie"), _titles_match(a, b, "series"), _live_match(a, b)]
    except sqlite3.Error as exc:        # a list being rebuilt: look again next time
        logger.warning(f"Could not compare the lists of providers {a} and {b}: {exc}")
        return False
    same = True in checks and False not in checks
    _same[(a, b)] = (stamps, same)
    logger.info(f"Providers {a} and {b} {'have the same lists: their connections are shared' if same else 'have different lists'}")
    return same


def _enabled(db) -> list:
    return db.query(Item).filter(Item.enabled.is_(True)).order_by(Item.id).all()


async def accounts(db, home) -> list[Account]:
    """The home account first, then every enabled account with the same lists."""
    pool = [account_of(home)]
    for other in [account_of(item) for item in _enabled(db) if item.id != home.id]:
        if await asyncio.to_thread(same_lists, home.id, other.id):
            pool.append(other)
    return pool


async def tuner_count(db) -> int:
    """How many channels Plex and Jellyfin may ask for at once: HDHR_TUNER_COUNT, or else as many
    as the accounts that play live channels allow."""
    if config.HDHR_TUNER_COUNT:
        return config.HDHR_TUNER_COUNT
    chosen = str(get_app_config(db, "hdhr_stream_provider_id") or "")
    home = db.query(Item).filter(Item.id == int(chosen)).first() if chosen.isdigit() else None
    # Without a chosen provider, each channel plays from the account it came from.
    pool = await accounts(db, home) if home else [account_of(item) for item in _enabled(db)]
    return min(max(1, sum(account.limit for account in pool)), _MOST_TUNERS)


# --- Which account is free ----------------------------------------------------------------------

# Movies and episodes with an open provider connection: session id -> (account id, client, title).
# A paused title sends nothing and in time stops counting as playing, yet it still holds its connection.
_open_titles: dict[str, tuple[int, str, str]] = {}
_open_lock = threading.Lock()


def title_opened(session_id: str, item_id: int, client_ip: str, title: str) -> None:
    with _open_lock:
        _open_titles[session_id] = (item_id, client_ip, title)


def title_closed(session_id: str) -> None:
    with _open_lock:
        _open_titles.pop(session_id, None)


@dataclass
class _Use:
    others_live: int = 0
    others_titles: int = 0
    own_live: int = 0
    own_titles: int = 0
    paused: int = 0         # other people's, or another title of this client


def _uses(account: Account, client_ip: str) -> _Use:
    use = _Use()
    for _, viewers in registry.live_engines(account.id):
        if viewers - {client_ip}:
            use.others_live += 1
        elif viewers:
            use.own_live += 1
    now = time.time()
    with hdhr._active_streams_lock:
        active = {
            sid: s for sid, s in hdhr._active_streams.items()
            if s.get("item_id") == account.id and hdhr.is_playing(s, now)
        }
    use.others_titles = len({s["client_ip"] for s in active.values() if s["client_ip"] != client_ip})
    use.own_titles = len({s.get("channel_name") for s in active.values() if s["client_ip"] == client_ip})
    playing = {(s["client_ip"], s.get("channel_name")) for s in active.values()}
    with _open_lock:
        held = {(ip, title) for sid, (item_id, ip, title) in _open_titles.items() if item_id == account.id}
    use.paused = len(held - playing)
    return use


def _plays_title(account: Account, client_ip: str, title: str) -> bool:
    with _open_lock:
        if (account.id, client_ip, title) in _open_titles.values():
            return True
    with hdhr._active_streams_lock:
        return any(
            s.get("item_id") == account.id and s.get("client_ip") == client_ip
            and s.get("channel_name") == title and not s.get("killed")
            for s in hdhr._active_streams.values()
        )


def has_login(url: str) -> bool:
    """Whether the address holds a provider login. An antenna channel's doesn't."""
    return bool(_ADDRESS.match(url or ""))


def owner_of(pool: list[Account], url: str) -> Account | None:
    match = _ADDRESS.match(url or "")
    if not match:
        return None
    login = match.group(2, 3)
    for account in pool:
        if (account.username, account.user_pass) in (login, tuple(map(unquote, login))):
            return account
    return None


def _address(pool: list[Account], url: str, account: Account) -> str:
    owner = owner_of(pool, url)
    if owner is None or owner.id == account.id:
        return url
    kind, _, _, rest = _ADDRESS.match(url).groups()
    return f"{account.server_url.rstrip('/')}/{kind}/{account.username}/{account.user_pass}/{rest}"


def choose(pool: list[Account], url: str, client_ip: str, *, title: str | None = None,
           one_screen: bool = False) -> Choice | None:
    """The account to play url on, or None when the url isn't the pool's. Raises AllBusy.

    An account the provider refuses is skipped while another one works. title is the session label
    of a movie or episode; leave it out for a live channel. Doesn't
    reserve anything: open the stream before the next await."""
    if owner_of(pool, url) is None:
        return None
    use = {account.id: _uses(account, client_ip) for account in pool}
    working = [account for account in pool if not account_health.refused(account)] or pool

    def result(account: Account) -> Choice:
        taken = use[account.id].others_titles
        if title is None and not one_screen:
            taken += use[account.id].own_titles
        return Choice(account, _address(pool, url, account), max(1, account.limit - taken))

    def first(fits, among: list[Account]) -> Choice | None:
        return next((result(account) for account in among if fits(account, use[account.id])), None)

    def others(u: _Use) -> int:
        return u.others_live + u.others_titles

    # Already open: another viewer of a channel shares it, and skipping in a title stays put.
    if title is None:
        joined = first(lambda a, u: any(
            key == stream_metrics.channel_key(a.id, url) for key, _ in registry.live_engines(a.id)), pool)
    else:
        joined = first(lambda a, u: _plays_title(a, client_ip, title) and others(u) < a.limit, working)
    if joined:
        return joined

    if one_screen:
        steps = (
            lambda a, u: (u.own_live or u.own_titles) and others(u) < a.limit,
            lambda a, u: others(u) + u.paused < a.limit,
            lambda a, u: others(u) < a.limit,
        )
    else:
        steps = (
            lambda a, u: others(u) + u.own_live + u.own_titles + u.paused < a.limit,
            lambda a, u: others(u) + u.own_live + u.own_titles < a.limit,
            # As with a single account: a new channel replaces this server's old channel, a new
            # title its old title.
            lambda a, u: others(u) + (u.own_titles if title is None else u.own_live) < a.limit,
        )
    for step in steps:
        found = first(step, working)
        if found:
            if found.account.id != pool[0].id:
                why = "is refused" if pool[0] not in working else "is in use"
                logger.info(f"Provider {pool[0].id} {why}: playing on provider {found.account.id}")
            return found
    raise AllBusy()


async def play_live(pool: list[Account], url: str, client_ip: str, *, home_id: int, home_limit: int,
                    busy_status: int, one_screen: bool = False, **viewer):
    """Open a live channel on the first account that can play it, and move on when the provider turns
    out to refuse that account. home_id and home_limit are for an address the pool doesn't know."""
    tried = set()
    refusal = None
    while True:
        # Nothing may await between choosing and opening, or two viewers could get one connection.
        try:
            choice = choose(pool, url, client_ip, one_screen=one_screen)
        except AllBusy:
            raise HTTPException(status_code=busy_status, detail="All provider connections in use",
                                headers={"Retry-After": "10"})
        account_id = choice.account.id if choice else home_id
        if account_id in tried:
            raise refusal
        tried.add(account_id)
        try:
            return await output_ts.ts_response(
                item_id=account_id, url=choice.url if choice else url,
                max_sessions=choice.engine_limit if choice else home_limit,
                client_ip=client_ip, busy_status=busy_status, **viewer)
        except output_ts.AccountRefused as exc:
            refusal = exc
