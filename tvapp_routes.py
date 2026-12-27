"""Provider channels, picked movies and picked series for the iptv-me TV app.

One-off sports feeds ("NFL | 11 - 1pm Panthers at Steelers") come and go daily, so adding them
to the HDHomeRun lineup would clutter Plex and Jellyfin. The channel endpoints let the TV app find
such a channel by name and play it. Both use the live streaming provider and its connection
limit, exactly like /auto/v{n}.

The movie and series endpoints cover only what is picked on the Library page, and never take the
provider connection from someone watching live. No reply includes provider addresses or logins.
"""
import asyncio
import logging
import os
import re
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy.orm import Session

import config
import hdhomerun_routes as hdhr
import library_picks
import library_routes
import m3u_browser_index
import xtream_server_routes as xtream
from models import Item, get_app_config, get_db
from streaming import alternates, output_ts, registry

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


async def _index_path(item_id: int) -> str:
    try:
        return (await m3u_browser_index.get_browser_index(item_id)).db_path
    except (OSError, RuntimeError) as exc:
        logger.warning(f"TV app: no channel index for provider {item_id}: {exc}")
        raise HTTPException(status_code=503, detail="Provider channel list is not ready") from exc


@router.get("/channels")
async def search_channels(
    search: str = Query(min_length=2, max_length=100),
    limit: int = Query(default=50, ge=1, le=200),
    db: Session = Depends(get_db),
):
    db_path = await _index_path(streaming_provider(db).id)
    channels, _ = await asyncio.to_thread(m3u_browser_index.query_channels, db_path, search, "", "", 1, limit)
    return {"channels": public_channels(channels)}


@router.get("/channels/{number}/stream")
async def stream_provider_channel(number: str, request: Request, cushion: float = 0, db: Session = Depends(get_db)):
    """Play a provider channel by its number. ?cushion= works as it does on /auto/v{n}."""
    if not (number.isascii() and number.isdigit() and len(number) <= 12):
        raise HTTPException(status_code=404, detail="Channel not found")
    if config.STREAM_ENGINE != "engine":
        raise HTTPException(status_code=501, detail="Needs STREAM_ENGINE=engine")
    client_ip = _allowed_client(request)
    provider = streaming_provider(db)
    channel = await asyncio.to_thread(find_by_id, await _index_path(provider.id), number)
    if not channel:
        raise HTTPException(status_code=404, detail="Channel not found")
    return await output_ts.ts_response(
        item_id=provider.id,
        url=channel["url"],
        label=f"tv {number} '{channel['name']}'",
        max_sessions=int(provider.max_sessions) if provider.max_sessions is not None else 1,
        client_ip=client_ip,
        user_agent=request.headers.get("user-agent", "unknown"),
        channel=number,
        channel_name=channel["name"],
        source="tvapp",
        busy_status=503,
        cushion=min(max(cushion, 0), config.ENGINE_MAX_CUSHION_SECS),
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
    try:
        with open(os.path.join(library_routes.library_dir(), ".refresh"), encoding="utf-8") as stamp:
            return int(datetime.fromisoformat(stamp.read().strip()).timestamp())
    except (OSError, ValueError):
        return None


def _picked(provider: Item, number: str, kind: str) -> dict:
    for pick in picked(provider.id, kind):
        if pick["id"] == number:
            return pick
    raise HTTPException(status_code=404, detail=f"{kind.capitalize()} not found")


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
    """One picked movie with plot, genres and pictures. Asks the provider, so callers should cache it."""
    provider = streaming_provider(db)
    movie = await asyncio.to_thread(_picked, provider, number, "movie")
    row = await _catalog_row(db, provider, number, "movie")
    reply = await asyncio.to_thread(xtream._fetch_vod_info, row["tvg_id"], provider)
    if reply is None:
        raise HTTPException(status_code=502, detail="The provider did not send the movie's details")
    info = reply.get("info") if isinstance(reply, dict) else None
    private = [provider.username, provider.user_pass]
    details = details_of(info if isinstance(info, dict) else {}, private)
    details["poster"] = details["poster"] or _picture(row["logo"], private)
    return {**movie, **details}


def _make_room(provider: Item, client_ip: str) -> None:
    limit = int(provider.max_sessions) if provider.max_sessions is not None else 1
    if not registry.make_room(provider.id, client_ip, limit):
        raise HTTPException(
            status_code=429, detail="Provider connection is in use", headers={"Retry-After": "30"},
        )


@router.get("/movies/{number}/stream")
async def stream_movie(number: str, request: Request, db: Session = Depends(get_db)):
    """Play a picked movie. Range requests work, so players can skip around."""
    client_ip = _allowed_client(request)
    provider = streaming_provider(db)
    await asyncio.to_thread(_picked, provider, number, "movie")
    _make_room(provider, client_ip)
    return await xtream.play_movie(int(number), request, db, provider)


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


# Which episodes each picked series has, so that skipping around doesn't ask the provider every time.
_series_episodes: dict[str, set[str]] = {}


async def _series_info(db: Session, provider: Item, number: str) -> dict:
    row = await _catalog_row(db, provider, number, "series")
    reply = await asyncio.to_thread(xtream._fetch_series_info_from_row, row, db)
    if not reply["episodes"]:       # also what a failed request looks like
        raise HTTPException(status_code=502, detail="The provider did not send the series' episodes")
    _series_episodes[number] = {ep["id"] for listed in reply["episodes"].values() for ep in listed}
    return reply


@router.get("/series")
async def list_series(db: Session = Depends(get_db)):
    return {"series": await asyncio.to_thread(picked, streaming_provider(db).id, "series"), "refreshed": refreshed()}


@router.get("/series/{number}")
async def get_series(number: str, db: Session = Depends(get_db)):
    """One picked series with its details and episodes. Asks the provider, so callers should cache it."""
    provider = streaming_provider(db)
    series = await asyncio.to_thread(_picked, provider, number, "series")
    reply = await _series_info(db, provider, number)
    private = [provider.username, provider.user_pass]
    info = reply["info"] if isinstance(reply["info"], dict) else {}
    details = details_of(info, private)
    del details["seconds"]
    return {**series, **details, "episodes": episode_list(reply["episodes"], private)}


@router.get("/series/{number}/episodes/{episode}/stream")
async def stream_episode(number: str, episode: str, request: Request, db: Session = Depends(get_db)):
    """Play one episode of a picked series. Range requests work, so players can skip around."""
    client_ip = _allowed_client(request)
    provider = streaming_provider(db)
    await asyncio.to_thread(_picked, provider, number, "series")
    url = xtream.episode_url(episode) if episode in _series_episodes.get(number, ()) else None
    if url is None:
        await _series_info(db, provider, number)
        url = xtream.episode_url(episode) if episode in _series_episodes[number] else None
    if url is None:
        raise HTTPException(status_code=404, detail="Episode not found")
    _make_room(provider, client_ip)
    reply = await xtream.play_episode(int(episode), url, request, db, provider)
    if reply.status_code == 502:
        _series_episodes.pop(number, None)      # the file may have been replaced: look again next time
    return reply
