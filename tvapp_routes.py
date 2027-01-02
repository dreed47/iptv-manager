"""Provider channels, picked movies and picked series for the iptv-me TV app.

One-off sports feeds ("NFL | 11 - 1pm Panthers at Steelers") come and go daily, so adding them
to the HDHomeRun lineup would clutter Plex and Jellyfin. The channel endpoints let the TV app find
such a channel by name and play it. Streams share the provider accounts and their connection
limits with /auto/v{n} (see provider_pool).

The movie and series lists hold what is picked on the Library page. Other titles can be looked up with
/find or /search and played by number, but only ones tagged with a language it offers (see tvapp_catalog). None of these take
the provider connection from someone watching live. No reply includes provider addresses or logins.
"""
import asyncio
import logging
import re
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

import config
import hdhomerun_routes as hdhr
import library_picks
import library_routes
import m3u_browser_index
import provider_pool
import tvapp_catalog
import tvapp_channels
import tvapp_guide
import xtream_server_routes as xtream
from models import Item, get_app_config, get_db
from streaming import alternates, output_ts

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/tv")


def streaming_provider(db: Session) -> Item:
    """The provider live channels are streamed from (falls back to the first one)."""
    provider = None
    try:
        provider = db.query(Item).filter(Item.id == int(get_app_config(db, "hdhr_stream_provider_id"))).first()
    except (TypeError, ValueError):
        pass
    provider = provider or db.query(Item).first()
    if not provider:
        raise HTTPException(status_code=404, detail="No provider is set up")
    return provider


def _searching_provider(db: Session) -> Item:
    """streaming_provider for a request that only reads it. Gives the database connection back before the slow part."""
    provider = streaming_provider(db)
    if db:
        db.close()      # the values already read stay on the provider
    return provider


# One search at a time. Each one reads a very long list, and several at once made them all slow and stopped live TV.
_searches = ThreadPoolExecutor(max_workers=1, thread_name_prefix="tv-search")
GONE_CHECK_SECONDS = 1


async def _in_turn(request: Request, work, *args):
    """work(*args) when the searches before it are done. Skipped when the one who asked has left by then."""
    job = _searches.submit(work, *args)
    answer = asyncio.wrap_future(job)
    while not (await asyncio.wait({answer}, timeout=GONE_CHECK_SECONDS))[0]:
        if await request.is_disconnected() and job.cancel():
            raise HTTPException(status_code=499, detail="Nobody is waiting for this search")
    return answer.result()


def stream_id(url: str) -> str | None:
    """The provider's number for a live channel, or None for anything that isn't one."""
    match = alternates._URL.match(url or "")
    return match.group(2) if match else None


def public_channels(channels: list[dict]) -> list[dict]:
    found = []
    for channel in channels:
        number = stream_id(channel["url"])
        if number:
            found.append({"id": number, "name": channel["name"], "group": channel["group"]})
    return found


def find_by_id(db_path: str, number: str) -> dict | None:
    """The channel with this provider number. Scans the index (well under a second)."""
    with m3u_browser_index._index_conn(db_path) as conn:
        rows = conn.execute(
            "SELECT name, url FROM channels WHERE url LIKE ? OR url LIKE ?", (f"%/{number}.ts", f"%/{number}")
        ).fetchall()
    for row in rows:
        if stream_id(row["url"]) == number:
            return {"name": row["name"], "url": row["url"]}
    return None


def _allowed_client(request: Request) -> str:
    client_ip = request.client.host if request.client else "unknown"
    if hdhr.is_ip_blocked(client_ip):
        raise HTTPException(
            status_code=429, detail="Stream was terminated — reconnect blocked briefly",
            headers={"Retry-After": str(hdhr.KILL_BLOCK_SECONDS)},
        )
    return client_ip


async def _index(item_id: int) -> m3u_browser_index.BrowserIndex:
    try:
        return await m3u_browser_index.get_browser_index(item_id)
    except (OSError, RuntimeError) as exc:
        logger.warning(f"TV app: no channel index for provider {item_id}: {exc}")
        raise HTTPException(status_code=503, detail="Provider channel list is not ready") from exc


async def _index_path(item_id: int) -> str:
    return (await _index(item_id)).db_path


@router.get("/channels")
async def search_channels(
    search: str = Query(min_length=2, max_length=100),
    limit: int = Query(default=50, ge=1, le=200),
    db: Session = Depends(get_db),
):
    db_path = await _index_path(_searching_provider(db).id)
    channels, _ = await asyncio.to_thread(m3u_browser_index.query_channels, db_path, search, "", "", 1, limit)
    return {"channels": public_channels(channels)}


def _safe_logos(channels: list[dict | None], provider: Item) -> list[dict | None]:
    private = [provider.username, provider.user_pass]
    return [c and {**c, "logo": _picture(c["logo"], private)} for c in channels]


@router.get("/channels/find")
async def find_channels(
    request: Request,
    q: str = Query(min_length=2, max_length=100),
    language: Literal[tuple(tvapp_channels.COUNTRIES)] = "en",
    limit: int = Query(default=40, ge=1, le=100),
    db: Session = Depends(get_db),
):
    """Live channels by name for a person to choose from: one entry for all copies of a channel."""
    provider = _searching_provider(db)
    index = await _index(provider.id)
    found = await _in_turn(
        request, tvapp_channels.search, index.db_path, q, language, limit, tuple(index.fingerprint))
    return {"channels": _safe_logos(found, provider)}


class KeptChannel(BaseModel):
    id: str = Field(pattern=r"^[0-9]{1,12}$")
    name: str = Field(min_length=1, max_length=300)


class KeptChannels(BaseModel):
    channels: list[KeptChannel] = Field(max_length=500)


@router.post("/channels/current")
async def current_channels(kept: KeptChannels, request: Request, db: Session = Depends(get_db)):
    """The numbers that channels kept earlier have now, in the same order. None for one that is gone."""
    provider = _searching_provider(db)
    index = await _index(provider.id)
    now = await _in_turn(
        request, tvapp_channels.current, index.db_path, [c.model_dump() for c in kept.channels], tuple(index.fingerprint))
    return {"channels": _safe_logos(now, provider)}


@router.post("/channels/guide")
async def kept_channels_guide(kept: KeptChannels, db: Session = Depends(get_db)):
    """Coming shows of channels kept by the TV app, in the same order. Empty for one without listings.

    The first request after a start or a day can take a minute, while the listings are downloaded.
    """
    offset = get_app_config(db, "epg_time_offset_hours")
    return {"channels": await asyncio.to_thread(
        tvapp_guide.listings, _searching_provider(db).id, [c.name for c in kept.channels],
        int(offset) if offset is not None else config.EPG_TIME_OFFSET_HOURS)}


@router.get("/channels/{number}/stream")
async def stream_provider_channel(number: str, request: Request, cushion: float = 0, backup: int = 0,
                                  db: Session = Depends(get_db)):
    """Play a provider channel by its number. ?cushion= and ?backup= work as they do on /auto/v{n}."""
    if not (number.isascii() and number.isdigit() and len(number) <= 12):
        raise HTTPException(status_code=404, detail="Channel not found")
    if config.STREAM_ENGINE != "engine":
        raise HTTPException(status_code=501, detail="Needs STREAM_ENGINE=engine")
    client_ip = _allowed_client(request)
    provider = streaming_provider(db)
    channel = await asyncio.to_thread(find_by_id, await _index_path(provider.id), number)
    if not channel:
        raise HTTPException(status_code=404, detail="Channel not found")
    pool = await provider_pool.accounts(db, provider)
    try:
        choice = provider_pool.choose(pool, channel["url"], client_ip, one_screen=True)
    except provider_pool.AllBusy:
        raise HTTPException(status_code=503, detail="All provider connections in use", headers={"Retry-After": "10"})
    return await output_ts.ts_response(
        item_id=choice.account.id if choice else provider.id,
        url=choice.url if choice else channel["url"],
        label=f"tv {number} '{channel['name']}'",
        max_sessions=choice.engine_limit if choice else pool[0].limit,
        client_ip=client_ip,
        user_agent=request.headers.get("user-agent", "unknown"),
        channel=number,
        channel_name=channel["name"],
        source="tvapp",
        busy_status=503,
        cushion=min(max(cushion, 0), config.ENGINE_MAX_CUSHION_SECS),
        backup=max(backup, 0),
    )


def picked(provider_id: int, kind: str) -> list[dict]:
    """The movies or series picked on the Library page, by title. added is UTC."""
    con = library_picks.connect(library_routes.picks_path())
    try:
        rows = con.execute(
            "SELECT stream_id, name, added_at FROM picks WHERE provider_id = ? AND stream_type = ?",
            (provider_id, kind),
        ).fetchall()
    finally:
        con.close()
    found = [
        {
            "id": str(number),
            "title": library_picks.short_show(name),
            "year": library_picks.year_of(name),
            "is_4k": bool(re.match(r"\s*4K\b", name, re.IGNORECASE)),
            "added": added,
        }
        for number, name, added in rows
    ]
    return sorted(found, key=lambda pick: (pick["title"].lower(), pick["id"]))


def refreshed() -> int | None:
    """When Refresh last ran, in seconds since 1970, so the TV app can look for new episodes too."""
    moment = library_routes.last_refresh()
    return int(moment.timestamp()) if moment else None


async def _title(db: Session, provider: Item, number: str, kind: str) -> tuple[dict, sqlite3.Row]:
    """A title the TV app may show and play, with its catalog row: a picked one, or any in a language it offers."""
    missing = HTTPException(status_code=404, detail=f"{kind.capitalize()} not found")
    if not (number.isascii() and number.isdigit() and len(number) <= 12 and str(int(number)) == number):
        raise missing
    pick = next((p for p in await asyncio.to_thread(picked, provider.id, kind) if p["id"] == number), None)
    row = await _catalog_row(db, provider, number, kind)
    if pick:
        return {**pick, "picked": True}, row
    parts = tvapp_catalog.split_name(row["name"])
    if not parts:
        raise missing
    return {"id": number, "title": parts["title"], "year": parts["year"], "is_4k": parts["is_4k"],
            "added": "", "picked": False}, row


def _picture(value, private: list[str]) -> str:
    """A picture address that is safe to hand out: web only, and without the provider's login."""
    if isinstance(value, list):
        value = value[0] if value else ""
    text = value.strip() if isinstance(value, str) else ""
    if not text.lower().startswith(("http://", "https://")) or any(p and p in text for p in private):
        return ""
    return text


def _words(value) -> str:
    return value.strip() if isinstance(value, str) else ""


def _number(value) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def details_of(info: dict, private: list[str]) -> dict:
    return {
        "plot": _words(info.get("plot")) or _words(info.get("description")),
        "genres": [g.strip() for g in re.split(r"[,/|]", _words(info.get("genre"))) if g.strip()],
        "seconds": _number(info.get("duration_secs")),
        "rating": str(info.get("rating") or ""),
        "poster": _picture(info.get("movie_image"), private) or _picture(info.get("cover_big"), private)
        or _picture(info.get("cover"), private),
        "backdrop": _picture(info.get("backdrop_path"), private),
    }


class Wanted(BaseModel):
    kind: Literal["movie", "series"]
    title: str = Field(min_length=1, max_length=300)
    year: int | None = None
    service: str = Field(default="", max_length=20)
    countries: list[str] = Field(default=[], max_length=20)


class Search(BaseModel):
    titles: list[Wanted] = Field(max_length=1000)
    language: Literal[tuple(tvapp_catalog.TAGS)] = "en"


@router.post("/find")
async def find_titles(body: Search, request: Request, db: Session = Depends(get_db)):
    """The provider's copy of each title, or null, in the order asked. For lists such as "popular on Netflix"."""
    provider = _searching_provider(db)
    cache = await xtream.get_xtream_cache(db, provider)

    def look():
        have = {kind: {int(p["id"]) for p in picked(provider.id, kind)} for kind in ("movie", "series")}
        return tvapp_catalog.find(cache.db_path, [w.model_dump() for w in body.titles], have, body.language)

    return {"found": await _in_turn(request, look)}


@router.get("/search")
async def search_titles(
    request: Request,
    kind: Literal["movie", "series"],
    q: str = Query(min_length=2, max_length=100),
    language: Literal[tuple(tvapp_catalog.TAGS)] = "en",
    db: Session = Depends(get_db),
):
    """Everything the provider has whose title fits the words typed, not only what is picked."""
    provider = _searching_provider(db)
    cache = await xtream.get_xtream_cache(db, provider)

    def look():
        have = {int(p["id"]) for p in picked(provider.id, kind)}
        return tvapp_catalog.search(cache.db_path, q, kind, have, language, stamp=cache.fingerprint)

    private = [provider.username, provider.user_pass]
    return {"found": [
        {**{k: v for k, v in title.items() if k != "logo"}, "poster": _picture(title["logo"], private)}
        for title in await _in_turn(request, look)
    ]}


async def _add(db: Session, number: str, kind: str) -> dict:
    """Pick a title, as Add does on the Library page. Jellyfin gets it at the next Refresh there."""
    provider = streaming_provider(db)
    title, row = await _title(db, provider, number, kind)

    def save():
        con = library_picks.connect(library_routes.picks_path())
        try:
            library_picks.add_pick(con, provider.id, int(number), kind, row["name"])
        finally:
            con.close()

    if not title["picked"]:
        await asyncio.to_thread(save)
    return {"ok": True}


@router.put("/movies/{number}/picked")
async def add_movie(number: str, db: Session = Depends(get_db)):
    return await _add(db, number, "movie")


@router.put("/series/{number}/picked")
async def add_series(number: str, db: Session = Depends(get_db)):
    return await _add(db, number, "series")


async def _remove(db: Session, number: str, kind: str) -> dict:
    """Take a title off the picks, as Remove does on the Library page. Its files go at the next Refresh there."""
    provider = streaming_provider(db)

    def save():
        if not any(p["id"] == number for p in picked(provider.id, kind)):
            return
        con = library_picks.connect(library_routes.picks_path())
        try:
            library_picks.remove_pick(con, provider.id, int(number))
        finally:
            con.close()

    await asyncio.to_thread(save)
    return {"ok": True}


@router.delete("/movies/{number}/picked")
async def remove_movie(number: str, db: Session = Depends(get_db)):
    return await _remove(db, number, "movie")


@router.delete("/series/{number}/picked")
async def remove_series(number: str, db: Session = Depends(get_db)):
    return await _remove(db, number, "series")


@router.get("/movies")
async def list_movies(db: Session = Depends(get_db)):
    return {"movies": await asyncio.to_thread(picked, streaming_provider(db).id, "movie"), "refreshed": refreshed()}


async def _catalog_row(db: Session, provider: Item, number: str, kind: str):
    cache = await xtream.get_xtream_cache(db, provider)
    row = await asyncio.to_thread(xtream._catalog_lookup, cache.db_path, int(number))
    if not row or row["stream_type"] != kind:
        raise HTTPException(status_code=404, detail=f"{kind.capitalize()} is no longer in the provider's list")
    return row


@router.get("/movies/{number}")
async def get_movie(number: str, db: Session = Depends(get_db)):
    """One movie with plot, genres and pictures. Asks the provider, so callers should cache it."""
    provider = streaming_provider(db)
    movie, row = await _title(db, provider, number, "movie")
    reply = await asyncio.to_thread(xtream._fetch_vod_info, row["tvg_id"], provider)
    if reply is None:
        raise HTTPException(status_code=502, detail="The provider did not send the movie's details")
    info = reply.get("info") if isinstance(reply, dict) else None
    private = [provider.username, provider.user_pass]
    details = details_of(info if isinstance(info, dict) else {}, private)
    details["poster"] = details["poster"] or _picture(row["logo"], private)
    return {**movie, **details}


@router.get("/movies/{number}/stream")
async def stream_movie(number: str, request: Request, db: Session = Depends(get_db)):
    """Play a movie. Range requests work, so players can skip around."""
    _allowed_client(request)
    provider = streaming_provider(db)
    await _title(db, provider, number, "movie")
    return await xtream.play_movie(int(number), request, db, provider, one_screen=True)


_EPISODE_CODE = re.compile(r"\bS\d{1,3}\s*E\d{1,4}\b[\s:.-]*(.*)$", re.IGNORECASE)


def episode_name(title) -> str:
    """"EN - Andor - S01E01 - Kassa" becomes "Kassa". Many episodes have no name of their own."""
    match = _EPISODE_CODE.search(_words(title))
    return match.group(1).strip() if match else ""


def episode_list(seasons: dict, private: list[str]) -> list[dict]:
    """Every episode in viewing order, with the specials (season 0) last."""
    episodes = []
    for key, listed in seasons.items():
        for ep in listed:
            info = ep.get("info") if isinstance(ep.get("info"), dict) else {}
            season = ep.get("season")
            episodes.append({
                "id": ep["id"],
                "season": _number(key if season in (None, "") else season),
                "number": _number(ep.get("episode_num")),
                "name": episode_name(ep.get("title")),
                "plot": _words(info.get("plot")) or _words(info.get("overview")),
                "seconds": _number(info.get("duration_secs")),
                "aired": _words(info.get("air_date")) or _words(info.get("releasedate")),
                "picture": _picture(info.get("movie_image"), private) or _picture(info.get("cover_big"), private),
            })
    return sorted(episodes, key=lambda ep: (ep["season"] == 0, ep["season"], ep["number"]))


# Which episodes each series has, so that skipping around doesn't ask the provider every time.
_series_episodes: dict[str, set[str]] = {}


async def _series_info(db: Session, row: sqlite3.Row) -> dict:
    reply = await asyncio.to_thread(xtream._fetch_series_info_from_row, row, db)
    if not reply["episodes"]:       # also what a failed request looks like
        raise HTTPException(status_code=502, detail="The provider did not send the series' episodes")
    if len(_series_episodes) >= 200:
        _series_episodes.clear()
    _series_episodes[str(row["stream_id"])] = {ep["id"] for listed in reply["episodes"].values() for ep in listed}
    return reply


@router.get("/series")
async def list_series(db: Session = Depends(get_db)):
    return {"series": await asyncio.to_thread(picked, streaming_provider(db).id, "series"), "refreshed": refreshed()}


@router.get("/series/{number}")
async def get_series(number: str, db: Session = Depends(get_db)):
    """One series with its details and episodes. Asks the provider, so callers should cache it."""
    provider = streaming_provider(db)
    series, row = await _title(db, provider, number, "series")
    reply = await _series_info(db, row)
    private = [provider.username, provider.user_pass]
    info = reply["info"] if isinstance(reply["info"], dict) else {}
    details = details_of(info, private)
    del details["seconds"]
    return {**series, **details, "episodes": episode_list(reply["episodes"], private)}


@router.get("/series/{number}/episodes/{episode}/stream")
async def stream_episode(number: str, episode: str, request: Request, db: Session = Depends(get_db)):
    """Play one episode. Range requests work, so players can skip around."""
    _allowed_client(request)
    provider = streaming_provider(db)
    _, row = await _title(db, provider, number, "series")
    url = xtream.episode_url(episode) if episode in _series_episodes.get(number, ()) else None
    if url is None:
        await _series_info(db, row)
        url = xtream.episode_url(episode) if episode in _series_episodes[number] else None
    if url is None:
        raise HTTPException(status_code=404, detail="Episode not found")
    reply = await xtream.play_episode(int(episode), url, request, db, provider, one_screen=True)
    if reply.status_code == 502:
        _series_episodes.pop(number, None)      # the file may have been replaced: look again next time
    return reply
