"""Provider channels and picked movies for the iptv-me TV app.

One-off sports feeds ("NFL | 11 - 1pm Panthers at Steelers") come and go daily, so adding them
to the HDHomeRun lineup would clutter Plex and Jellyfin. The channel endpoints let the TV app find
such a channel by name and play it. Both use the live streaming provider and its connection
limit, exactly like /auto/v{n}.

The movie endpoints cover only movies picked on the Library page, and never take the provider
connection from someone watching live. No reply includes provider addresses or logins.
"""
import asyncio
import logging
import re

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


def picked_movies(provider_id: int) -> list[dict]:
    """Movies picked on the Library page, by title. added is UTC."""
    con = library_picks.connect(library_routes.picks_path())
    try:
        rows = con.execute(
            "SELECT stream_id, name, added_at FROM picks WHERE provider_id = ? AND stream_type = 'movie'",
            (provider_id,),
        ).fetchall()
    finally:
        con.close()
    movies = [
        {
            "id": str(number),
            "title": library_picks.short_show(name),
            "year": library_picks.year_of(name),
            "is_4k": bool(re.match(r"\s*4K\b", name, re.IGNORECASE)),
            "added": added,
        }
        for number, name, added in rows
    ]
    return sorted(movies, key=lambda movie: (movie["title"].lower(), movie["id"]))


def _picked(provider: Item, number: str) -> dict:
    for movie in picked_movies(provider.id):
        if movie["id"] == number:
            return movie
    raise HTTPException(status_code=404, detail="Movie not found")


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


def movie_details(info: dict, private: list[str]) -> dict:
    try:
        seconds = max(0, int(info.get("duration_secs") or 0))
    except (TypeError, ValueError):
        seconds = 0
    return {
        "plot": _words(info.get("plot")) or _words(info.get("description")),
        "genres": [g.strip() for g in re.split(r"[,/|]", _words(info.get("genre"))) if g.strip()],
        "seconds": seconds,
        "rating": str(info.get("rating") or ""),
        "poster": _picture(info.get("movie_image"), private) or _picture(info.get("cover_big"), private),
        "backdrop": _picture(info.get("backdrop_path"), private),
    }


@router.get("/movies")
async def list_movies(db: Session = Depends(get_db)):
    return {"movies": await asyncio.to_thread(picked_movies, streaming_provider(db).id)}


async def _catalog_row(db: Session, provider: Item, number: str):
    cache = await xtream.get_xtream_cache(db, provider)
    row = await asyncio.to_thread(xtream._catalog_lookup, cache.db_path, int(number))
    if not row or row["stream_type"] != "movie":
        raise HTTPException(status_code=404, detail="Movie is no longer in the provider's list")
    return row


@router.get("/movies/{number}")
async def get_movie(number: str, db: Session = Depends(get_db)):
    """One picked movie with plot, genres and pictures. Asks the provider, so callers should cache it."""
    provider = streaming_provider(db)
    movie = await asyncio.to_thread(_picked, provider, number)
    row = await _catalog_row(db, provider, number)
    reply = await asyncio.to_thread(xtream._fetch_vod_info, row["tvg_id"], provider)
    if reply is None:
        raise HTTPException(status_code=502, detail="The provider did not send the movie's details")
    info = reply.get("info") if isinstance(reply, dict) else None
    private = [provider.username, provider.user_pass]
    details = movie_details(info if isinstance(info, dict) else {}, private)
    details["poster"] = details["poster"] or _picture(row["logo"], private)
    return {**movie, **details}


@router.get("/movies/{number}/stream")
async def stream_movie(number: str, request: Request, db: Session = Depends(get_db)):
    """Play a picked movie. Range requests work, so players can skip around."""
    client_ip = _allowed_client(request)
    provider = streaming_provider(db)
    await asyncio.to_thread(_picked, provider, number)
    limit = int(provider.max_sessions) if provider.max_sessions is not None else 1
    if not registry.make_room(provider.id, client_ip, limit):
        raise HTTPException(
            status_code=429, detail="Provider connection is in use", headers={"Retry-After": "30"},
        )
    return await xtream.play_movie(int(number), request, db, provider)
