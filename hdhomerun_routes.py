from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse, StreamingResponse, RedirectResponse, Response, HTMLResponse, FileResponse
from sqlalchemy.orm import Session
from models import get_db, Item, get_app_config
from hdhomerun_emulator import HDHomeRunEmulator
from hls_utils import resolve_hls_variant
from streaming import metrics as stream_metrics, registry as stream_registry
import asyncio
import apart
import config
import logging
import re
import os
import threading
import time
import uuid
import requests
import subprocess
import json
import logos
import provider_pool
from typing import Iterator
from simple_view import templates

logger = logging.getLogger(__name__)
router = APIRouter()

# Create emulator instance but don't start it yet
hdhomerun_emulator = HDHomeRunEmulator()

# Module-level caches: guide_number -> source URL / display name / item_id (populated by load_channel_lineup)
_channel_source_urls: dict = {}
_channel_names: dict = {}
_channel_item_id: dict = {}   # guide_number -> item_id (for per-provider max_sessions)
_source_url_to_guide: dict = {}  # reverse: source_url -> guide_number
_channel_source_urls_lock = threading.Lock()


def get_guide_for_source_url(url: str) -> str | None:
    with _channel_source_urls_lock:
        return _source_url_to_guide.get(url)

# Active proxy streams — keyed by session UUID, value is session info dict
_active_streams: dict[str, dict] = {}
_active_streams_lock = threading.Lock()

# Sessions with no chunk activity for longer than this are considered dead
_SESSION_STALE_SECONDS = config.STREAM_SESSION_STALE_SECONDS

# IPs blocked after admin kill: ip -> unblock_timestamp
_blocked_ips: dict[str, float] = {}
_blocked_ips_lock = threading.Lock()
KILL_BLOCK_SECONDS = 60

# Seconds of live TV held back for Plex and Jellyfin (the live_reserve setting).
LIVE_RESERVES = ("0", "5", "10")
DEFAULT_LIVE_RESERVE = 10

# Shared per-provider HTTP session — reused across short-lived proxy fetches (VOD/series
# playback, MP4 previews) so repeated requests to the same provider host don't each pay a
# fresh TCP/TLS handshake.
#
# NOT used for live tuner (/auto/v{n}) connections: those rely on being able to close a
# specific stream's own `requests.Session` to interrupt a blocked `iter_content()` read on
# admin-kill (see `_close_session_connection` above). A session shared across concurrent
# viewers of the same provider would let killing one viewer's stream sever every other
# viewer's connection too, so that path keeps its own per-stream Session.
_provider_sessions: dict[int, requests.Session] = {}
_provider_sessions_lock = threading.Lock()


def get_provider_session(item_id: int) -> requests.Session:
    """Return a shared requests.Session for this provider, creating one on first use."""
    with _provider_sessions_lock:
        session = _provider_sessions.get(item_id)
        if session is None:
            session = requests.Session()
            _provider_sessions[item_id] = session
        return session


# A movie player with a full buffer stops reading for a while and goes on playing, so an open title
# counts as playing for this long after its last data. After that it is paused.
_TITLE_QUIET_SECONDS = 300


def is_playing(s: dict, now: float) -> bool:
    """Whether a session still uses its provider connection for someone who is watching."""
    quiet = max(_TITLE_QUIET_SECONDS, _SESSION_STALE_SECONDS) if s.get("title_open") else _SESSION_STALE_SECONDS
    return not s.get("killed") and s.get("last_chunk_at", 0) >= now - quiet


def _purge_stale_sessions():
    """Background thread: remove sessions with no recent chunk activity from the dict.

    An open movie or episode stays, however quiet: it removes itself when its connection closes."""
    while True:
        time.sleep(_SESSION_STALE_SECONDS)
        cutoff = time.time() - _SESSION_STALE_SECONDS
        with _active_streams_lock:
            stale = [sid for sid, s in _active_streams.items()
                     if s["last_chunk_at"] < cutoff and not s.get("title_open")]
            for sid in stale:
                _active_streams.pop(sid, None)
        if stale:
            import logging as _logging
            _logging.getLogger(__name__).debug(f"Purged {len(stale)} stale stream session(s)")


threading.Thread(target=_purge_stale_sessions, daemon=True, name="session-purge").start()


def _live_streams() -> list[dict]:
    """Return sessions that have had recent activity (not stale), and every open movie or episode,
    paused ones too."""
    cutoff = time.time() - _SESSION_STALE_SECONDS
    with _active_streams_lock:
        return [s for s in _active_streams.values()
                if s["last_chunk_at"] >= cutoff or (s.get("title_open") and not s.get("killed"))]


def get_active_stream_count() -> int:
    return len(get_active_streams())


def get_active_streams() -> list[dict]:
    """Legacy-path sessions (incl. VOD/series) plus viewers of streaming-engine channels."""
    return _live_streams() + stream_registry.active_sessions()


def _is_hls_url(url: str) -> bool:
    return url.split("?", 1)[0].lower().endswith(".m3u8")


def is_ip_blocked(ip: str) -> bool:
    with _blocked_ips_lock:
        until = _blocked_ips.get(ip)
        if until is None:
            return False
        if time.time() < until:
            return True
        del _blocked_ips[ip]
        return False


def _close_session_connection(s: dict):
    """Interrupt a streaming session as fast as possible.

    Hub-based consumers (Xtream live): inject a None sentinel into the consumer queue
    to wake a blocked queue.get() without closing the shared hub connection.
    Legacy per-session producers (HDHomeRun): close the http_session to interrupt iter_content.
    """
    consumer_q = s.get("consumer_q")
    if consumer_q is not None:
        try:
            consumer_q.put_nowait(None)
        except Exception:
            pass
    http_session = s.get("http_session")
    if http_session:
        try:
            http_session.close()
        except Exception:
            pass


def try_admit_session(client_ip: str, new_channel: str, item_id: int | None,
                       max_sessions: int, session_id: str) -> tuple[bool, int]:
    """Kill sessions from this IP that are on a DIFFERENT channel (tuner/channel switch),
    count unique OTHER client IPs currently streaming this provider, and — only if that
    count is under `max_sessions` — atomically reserve a placeholder slot for `session_id`
    in the same locked section.

    Reserving the slot as part of the same critical section that computes the count closes
    a race where two concurrent requests could both read the same under-limit count and
    both get admitted before either finishes registering (a plain "check, then separately
    register" sequence allows this whenever anything awaits in between, e.g. the VOD/series
    URL resolution or upstream connect). The caller's own later registration step (whichever
    of `_register_session` / the HDHomeRun `generate()` setup applies) then simply overwrites
    this same session_id with the full session info once the stream actually starts — same
    slot, no double-count.

    Same-channel connections from the same IP (e.g. Apple TV multi-probe) are left alive and
    never counted against the requesting IP's own slot.

    Returns: (admitted, live_count) — live_count is the number of unique OTHER client IPs
    active for this provider at the time of the check, for the caller's 429 message.
    """
    now = time.time()
    killed_sessions = []
    with _active_streams_lock:
        for sid, s in list(_active_streams.items()):
            if (s.get("client_ip") == client_ip
                    and not s.get("killed")
                    and (item_id is None or s.get("item_id") == item_id)):
                old_ch = s.get("channel_name") or s.get("channel", "?")
                if old_ch == new_channel:
                    continue  # same channel: multi-connection client, leave alive
                # Different channel = real channel/tuner switch, kill old session
                s["killed"] = True
                killed_sessions.append((sid, old_ch, s))
        # Count unique OTHER IPs as viewer slots (current IP always = 1 slot regardless of N connections)
        other_ips: set[str] = {
            s["client_ip"]
            for s in _active_streams.values()
            if is_playing(s, now)
            and (item_id is None or s.get("item_id") == item_id)
            and s.get("client_ip") != client_ip
        }
        live_count = len(other_ips)
        admitted = live_count < max_sessions
        if admitted:
            _active_streams[session_id] = {
                "session_id": session_id,
                "channel": new_channel,
                "channel_name": new_channel,
                "item_id": item_id,
                "client_ip": client_ip,
                "user_agent": "",
                "started_at": now,
                "last_chunk_at": now,
                "bytes_sent": 0,
                "killed": False,
            }
    for sid, old_ch, s in killed_sessions:
        _close_session_connection(s)
        logger.info(f"Auto-replaced session {sid}: IP {client_ip} switched from '{old_ch}' to '{new_channel}'")
    return admitted, live_count


def kill_stream(session_id: str, block_ip: bool = True) -> bool:
    """Mark a session as killed. If block_ip=True, rejects reconnects from that IP for KILL_BLOCK_SECONDS."""
    client_ip = stream_registry.kill(session_id)
    if client_ip is None:
        with _active_streams_lock:
            s = _active_streams.get(session_id)
            if not s:
                return False
            s["killed"] = True
            client_ip = s.get("client_ip")
        _close_session_connection(s)
    if block_ip and client_ip and client_ip not in ("unknown", ""):
        with _blocked_ips_lock:
            _blocked_ips[client_ip] = time.time() + KILL_BLOCK_SECONDS
        logger.info(f"Admin killed stream session={session_id} ip={client_ip} blocked for {KILL_BLOCK_SECONDS}s")
    else:
        logger.info(f"Killed stream session={session_id} (no IP block)")
    return True


def register_extra_channels(url_map: dict, name_map: dict | None = None, item_id_map: dict | None = None):
    """Register source URLs (and optionally display names) for extra channels."""
    with _channel_source_urls_lock:
        _channel_source_urls.update(url_map)
        _source_url_to_guide.update({v: k for k, v in url_map.items()})
        if name_map:
            _channel_names.update(name_map)
        if item_id_map:
            _channel_item_id.update(item_id_map)

def get_advertised_base_url() -> str:
    return config.ADVERTISED_BASE_URL

def swap_channel_urls(item_id: int, swap) -> None:
    """Pass one provider's channel addresses through `swap`, after its login changed."""
    global _channel_source_urls, _source_url_to_guide
    with _channel_source_urls_lock:
        _channel_source_urls = {
            guide: swap(url) if _channel_item_id.get(guide) in (None, item_id) else url
            for guide, url in _channel_source_urls.items()
        }
        _source_url_to_guide = {url: guide for guide, url in _channel_source_urls.items()}


def load_channel_lineup(db: Session = Depends(get_db)) -> list:
    """Load channels from the global hdhr_filtered_playlist.m3u with de-duplication and explicit numbering preference."""
    channels = []

    # Update device ID based on advertised IP/port
    base_url = get_advertised_base_url()
    import urllib.parse
    parsed = urllib.parse.urlparse(base_url)
    ip = parsed.hostname or "127.0.0.1"
    port = int(parsed.port) if parsed.port else 5005
    hdhomerun_emulator.update_device_id((ip, port))

    from m3u_service import HDHR_PLAYLIST_FILENAME
    hdhr_path = os.path.join(config.M3U_DIR, HDHR_PLAYLIST_FILENAME)
    if not os.path.exists(hdhr_path):
        logger.warning("hdhr_filtered_playlist.m3u not found — HDHR lineup empty")
        return channels

    # Helpers for name normalization
    import unicodedata
    import re as _re
    def _normalize(s: str) -> str:
        s = (s or "").lower().strip()
        s = unicodedata.normalize('NFKD', s)
        s = ''.join(c for c in s if not unicodedata.combining(c))
        s = ' '.join(s.split())
        return s
    def _strict_norm(s: str) -> str:
        return _re.sub(r'[^a-z0-9]+', '', _normalize(s))

    # Track used channel numbers to avoid conflicts and deduplicate by name
    used_guide_numbers = set()
    next_available_number = 1
    channels_by_name = {}
    channel_count = 0

    with open(hdhr_path, 'r') as f:
        lines = f.readlines()

    i = 0
    while i < len(lines):
        line = lines[i].strip()
        if line.startswith('#EXTINF'):
            if i + 1 < len(lines):
                # Parse the EXTINF line
                if ',' in line:
                    attrs, name = line.split(',', 1)
                    name = name.strip()

                    # Extract metadata
                    tvg_id = ""
                    tvg_name = ""
                    tvg_chno = ""
                    group = ""
                    item_id = None

                    id_match = re.search(r'tvg-id="([^"]+)"', attrs)
                    if id_match:
                        tvg_id = id_match.group(1)

                    name_match = re.search(r'tvg-name="([^"]+)"', attrs)
                    if name_match:
                        tvg_name = name_match.group(1)

                    chno_match = re.search(r'tvg-chno="([^"]+)"', attrs)
                    if chno_match:
                        tvg_chno = chno_match.group(1)

                    group_match = re.search(r'group-title="([^"]+)"', attrs)
                    if group_match:
                        group = group_match.group(1)

                    logo = ""
                    logo_match = re.search(r'tvg-logo="([^"]+)"', attrs)
                    if logo_match:
                        logo = logo_match.group(1)

                    # x-item-id is embedded by build_hdhr_playlist for stream routing
                    item_id_match = re.search(r'x-item-id="([^"]+)"', attrs)
                    if item_id_match:
                        try:
                            item_id = int(item_id_match.group(1))
                        except ValueError:
                            pass

                    # Prefer tvg-name over channel name if available
                    display_name = tvg_name or name
                    display_name = display_name.replace('_', ' ').strip()

                    url = lines[i + 1].strip()

                    # Determine guide number - prefer explicit tvg-chno when present
                    explicit_number = False
                    if tvg_chno:
                        guide_number = tvg_chno
                        explicit_number = True
                    else:
                        while str(next_available_number) in used_guide_numbers:
                            next_available_number += 1
                        guide_number = str(next_available_number)
                        next_available_number += 1

                    channel_data = {
                        "GuideNumber": guide_number,
                        "GuideName": display_name,
                        "GuideSourceID": tvg_id,
                        "HD": 1,
                        "URL": f"{base_url}/auto/v{guide_number}",
                        "Favorite": 0,
                        "DRM": 0,
                        "VideoCodec": "H264",
                        "AudioCodec": "AAC",
                        "_ExplicitNumber": 1 if explicit_number else 0,
                        "_SourceURL": url,
                        "_ItemId": item_id,
                    }
                    if logo:
                        channel_data["ImageURL"] = logo
                    if group:
                        channel_data["NetworkName"] = group
                        channel_data["NetworkAffiliate"] = group

                    norm_name = _strict_norm(display_name)
                    existing = channels_by_name.get(norm_name)
                    if existing is None:
                        channels_by_name[norm_name] = channel_data
                        used_guide_numbers.add(guide_number)
                        channel_count += 1
                    elif (not existing.get("_ExplicitNumber")) and channel_data.get("_ExplicitNumber"):
                        used_guide_numbers.discard(existing.get("GuideNumber", ""))
                        channels_by_name[norm_name] = channel_data
                        used_guide_numbers.add(guide_number)

            i += 2
        else:
            i += 1

    logger.debug(f"Loaded {channel_count} channels from hdhr_filtered_playlist.m3u")

    # Produce final channel list from dedup map
    channels = list(channels_by_name.values())

    # Update module-level caches before stripping internal fields
    new_urls = {ch["GuideNumber"]: ch["_SourceURL"] for ch in channels if "_SourceURL" in ch}
    new_names = {ch["GuideNumber"]: ch.get("GuideName", ch["GuideNumber"]) for ch in channels}
    new_item_ids = {ch["GuideNumber"]: ch["_ItemId"] for ch in channels if "_ItemId" in ch}
    new_reverse = {v: k for k, v in new_urls.items()}
    global _channel_source_urls, _channel_names, _channel_item_id, _source_url_to_guide
    with _channel_source_urls_lock:
        _channel_source_urls = new_urls
        _channel_names = new_names
        _channel_item_id = new_item_ids
        _source_url_to_guide = new_reverse

    # Remove internal flags
    for ch in channels:
        ch.pop("_ExplicitNumber", None)
        ch.pop("_SourceURL", None)
        ch.pop("_ItemId", None)

    logger.debug(f"Total: Loaded {len(channels)} channels for HDHomeRun lineup")

    if channels:
        logger.debug("First channel example: %s", json.dumps(channels[0], indent=2))

    logos.apply_overrides(channels, base_url)
    return channels

def live_reserve(db: Session) -> int:
    """Seconds of live TV held back for Plex, Jellyfin and other players without a buffer choice."""
    saved = get_app_config(db, "live_reserve")
    return int(saved) if saved in LIVE_RESERVES else DEFAULT_LIVE_RESERVE


def _reserve_for(request: Request, asked: float | None, db: Session) -> float:
    if "cushion" in request.query_params:
        return 0                        # this player keeps its own buffer
    if asked is None:
        return live_reserve(db)
    return min(max(asked, 0), config.ENGINE_MAX_CUSHION_SECS)


@router.get("/auto/v{channel_number:path}")
async def stream_channel(channel_number: str, request: Request, cushion: float = 0, backup: int = 0,
                         reserve: float | None = None, db: Session = Depends(get_db)):
    """Stream proxy for HDHomeRun channel requests from Plex.

    ?cushion=SECONDS is opt-in (the iptv-me TV app uses it): start that far behind live, using
    video already held, so the player can ride out provider reconnects.

    Plex and Jellyfin don't send it. They get the reserve chosen on the HDHomeRun page instead: the
    server holds that many seconds back and sends at playing speed. ?reserve=0 turns it off for
    one player.

    ?backup=N is opt-in too: start on the channel's Nth backup feed, because its own feed keeps
    stopping. A channel someone already watches stays on the feed it has.
    """
    with _channel_source_urls_lock:
        source_url = _channel_source_urls.get(channel_number)
    if not source_url:
        load_channel_lineup(db)
        with _channel_source_urls_lock:
            source_url = _channel_source_urls.get(channel_number)

    if not source_url:
        raise HTTPException(status_code=404, detail=f"Channel {channel_number} not found")

    client_ip = request.client.host if request.client else "unknown"
    if is_ip_blocked(client_ip):
        logger.warning(f"Stream reconnect blocked for {client_ip} (recently killed)")
        raise HTTPException(status_code=429, detail="Stream was terminated — reconnect blocked briefly", headers={"Retry-After": str(KILL_BLOCK_SECONDS)})

    with _channel_source_urls_lock:
        channel_item_id = _channel_item_id.get(channel_number)

    # Use the explicit streaming provider if configured, otherwise fall back to the channel's own provider
    hdhr_stream_provider_id = get_app_config(db, "hdhr_stream_provider_id")
    if hdhr_stream_provider_id:
        try:
            session_item_id = int(hdhr_stream_provider_id)
        except (ValueError, TypeError):
            session_item_id = channel_item_id
    else:
        session_item_id = channel_item_id

    if session_item_id:
        provider = db.query(Item).filter(Item.id == session_item_id).first()
    else:
        provider = db.query(Item).first()
    max_sessions = int(provider.max_sessions) if provider and provider.max_sessions is not None else 1

    if config.STREAM_ENGINE == "engine" and not _is_hls_url(source_url):
        with _channel_source_urls_lock:
            channel_name = _channel_names.get(channel_number, channel_number)
        pool = await provider_pool.accounts(db, provider) if provider else []
        return await provider_pool.play_live(
            pool, source_url, client_ip,
            home_id=session_item_id or (provider.id if provider else 0),
            home_limit=max_sessions,
            # Only the TV app sends cushion, and it is one screen. Plex and Jellyfin serve many.
            one_screen="cushion" in request.query_params,
            label=f"ch {channel_number} '{channel_name}'",
            user_agent=request.headers.get("user-agent", "unknown"),
            channel=channel_number,
            channel_name=channel_name,
            source="hdhr",
            busy_status=503,   # HDHomeRun convention for "no tuner available"
            cushion=min(max(cushion, 0), config.ENGINE_MAX_CUSHION_SECS),
            backup=max(backup, 0),
            reserve=_reserve_for(request, reserve, db),
        )

    session_id = str(uuid.uuid4())
    admitted, active_count = try_admit_session(client_ip, f"ch {channel_number}", session_item_id,
                                                max_sessions, session_id)
    if not admitted:
        logger.warning(
            f"Stream rejected for channel {channel_number}: {active_count}/{max_sessions} sessions active"
        )
        raise HTTPException(
            status_code=429,
            detail=f"Session limit reached ({active_count}/{max_sessions} active streams)",
            headers={"Retry-After": "30"},
        )

    if config.HLS_MAX_BANDWIDTH_KBPS:
        original_url = source_url
        source_url = await asyncio.to_thread(
            resolve_hls_variant, source_url, requests.Session(), config.HLS_MAX_BANDWIDTH_KBPS
        )
        if source_url != original_url:
            logger.debug(f"Channel {channel_number}: HLS variant resolved → {source_url}")
        else:
            logger.debug(f"Channel {channel_number}: HLS resolution — no variant change")
    else:
        logger.debug(f"Channel {channel_number}: HLS resolution disabled (HLS_MAX_BANDWIDTH_KBPS=0)")

    logger.info(f"Stream start: channel {channel_number} → {source_url}")

    proxy_headers = {
        "User-Agent": config.PROXY_USER_AGENT,
        "Accept": "*/*",
        "Connection": "keep-alive",
    }

    chunk_size      = config.STREAM_CHUNK_KB * 1024
    prebuffer_kb    = config.STREAM_PREBUFFER_KB
    prebuffer_bytes = prebuffer_kb * 1024
    max_retries     = config.STREAM_MAX_RETRIES
    retry_delay     = config.STREAM_RETRY_DELAY
    read_timeout    = config.STREAM_READ_TIMEOUT

    user_agent = request.headers.get("user-agent", "unknown")

    with _channel_source_urls_lock:
        channel_name = _channel_names.get(channel_number, channel_number)
    with _active_streams_lock:
        _active_streams[session_id] = {
            "session_id": session_id,
            "channel": channel_number,
            "channel_name": channel_name,
            "item_id": session_item_id,
            "client_ip": client_ip,
            "user_agent": user_agent,
            "started_at": time.time(),
            "last_chunk_at": time.time(),
            "bytes_sent": 0,
            "killed": False,
        }

    def generate() -> Iterator[bytes]:
        bytes_sent = 0
        attempt = 0
        effective_max_retries = max_retries  # local copy so we can extend it once
        url_refreshed = False  # have we already tried refreshing the lineup URL?
        prebuf: list[bytes] = []
        prebuf_size = 0
        prebuffering = prebuffer_bytes > 0
        session = requests.Session()
        with _active_streams_lock:
            if session_id in _active_streams:
                _active_streams[session_id]["http_session"] = session
        # Use a mutable container so inner reconnect logic can update the URL.
        current_url = [source_url]
        bytes_at_last_connect = 0  # track how much was sent when the last connection opened
        last_exc: Exception | None = None  # last error seen, for the final give-up log line
        obs = (
            stream_metrics.acquire(session_item_id, source_url, f"ch {channel_number} '{channel_name}'", "hdhr")
            if config.STREAM_OBSERVE else None
        )
        upstream_connects = 0
        try:
            while attempt <= effective_max_retries:
                if attempt > 0:
                    # Re-read the URL on every reconnect — the lineup may have been refreshed
                    # in the background (e.g. by a scheduled M3U fetch) with a new token.
                    with _channel_source_urls_lock:
                        fresh = _channel_source_urls.get(channel_number)
                    if fresh and fresh != current_url[0]:
                        logger.debug(
                            f"Channel {channel_number}: URL changed since stream started, using refreshed URL"
                        )
                        current_url[0] = fresh

                    # If all attempts are spent and we haven't tried a lineup reload yet, do it now.
                    if attempt == effective_max_retries and not url_refreshed:
                        logger.warning(
                            f"Channel {channel_number}: all {effective_max_retries} reconnect attempts failed — "
                            f"forcing lineup reload to refresh URL before final retry"
                        )
                        try:
                            from models import SessionLocal
                            with SessionLocal() as db_refresh:
                                load_channel_lineup(db_refresh)
                            with _channel_source_urls_lock:
                                fresh = _channel_source_urls.get(channel_number)
                            if fresh:
                                current_url[0] = fresh
                            url_refreshed = True
                            effective_max_retries += 1  # grant one extra attempt with the new URL
                        except Exception as reload_exc:
                            logger.error(f"Lineup reload failed: {reload_exc}")

                    logger.warning(
                        f"Reconnect attempt {attempt}/{effective_max_retries} for channel {channel_number} "
                        f"after {bytes_sent} bytes — waiting {retry_delay}s..."
                    )
                    time.sleep(retry_delay)
                    # Don't re-prebuffer if we already started streaming
                    if bytes_sent > 0:
                        prebuffering = False

                try:
                    bytes_at_last_connect = bytes_sent
                    logger.debug(
                        f"Connecting upstream for channel {channel_number} "
                        f"(attempt={attempt} chunk={chunk_size//1024}KB prebuffer={prebuffer_kb}KB read_timeout={read_timeout}s)"
                    )
                    with session.get(
                        current_url[0],
                        headers=proxy_headers,
                        stream=True,
                        timeout=(config.STREAM_CONNECT_TIMEOUT, read_timeout),
                    ) as resp:
                        resp.raise_for_status()
                        logger.info(
                            f"Upstream connected for channel {channel_number}: status={resp.status_code}"
                        )
                        upstream_connects += 1
                        if obs:
                            obs.new_session("initial" if upstream_connects == 1 else "reconnect")

                        for chunk in resp.iter_content(chunk_size=chunk_size):
                            if not chunk:
                                continue
                            if obs:
                                obs.feed(chunk)
                            if _active_streams.get(session_id, {}).get("killed"):
                                logger.info(f"Stream {session_id} channel={channel_number} terminated by admin")
                                return
                            if prebuffering:
                                prebuf.append(chunk)
                                prebuf_size += len(chunk)
                                if prebuf_size >= prebuffer_bytes:
                                    logger.debug(
                                        f"Pre-buffer filled ({prebuf_size//1024}KB), "
                                        f"starting stream for channel {channel_number}"
                                    )
                                    for c in prebuf:
                                        bytes_sent += len(c)
                                        yield c
                                    prebuf = []
                                    prebuffering = False
                            else:
                                bytes_sent += len(chunk)
                                s = _active_streams.get(session_id)
                                if s:
                                    s["bytes_sent"] = bytes_sent
                                    s["last_chunk_at"] = time.time()
                                yield chunk

                    # Upstream closed connection cleanly — flush any partial prebuffer first
                    if prebuf:
                        for c in prebuf:
                            bytes_sent += len(c)
                            yield c
                        prebuf = []
                        prebuffering = False
                    # If this connection delivered substantial data, the close was a healthy
                    # segment boundary (this kind of channel is served as a sequence of distinct
                    # segments, e.g. stitched episodes) rather than a real failure. Splicing the
                    # next segment silently into the same response hands the player a sudden
                    # timestamp discontinuity — Plex/tvOS reacts to this by rewinding a few
                    # seconds mid-playback. End the response cleanly here instead and let the
                    # client reconnect for the next segment, exactly like the Xtream hub already
                    # does for its own consumers at the same kind of boundary (see _ChannelHub._run
                    # in xtream_server_routes.py). A fresh generate() call for the reconnect starts
                    # with its own full retry budget, so there's nothing to reset here.
                    delivered = bytes_sent - bytes_at_last_connect
                    if delivered >= config.STREAM_HEALTHY_SEGMENT_BYTES:
                        logger.info(
                            f"Upstream closed stream for channel {channel_number} at a healthy "
                            f"segment boundary after {bytes_sent} bytes; ending response for a "
                            f"clean client reconnect"
                        )
                        return
                    logger.warning(
                        f"Upstream closed stream for channel {channel_number} "
                        f"after {bytes_sent} bytes; reconnecting..."
                    )

                except GeneratorExit:
                    raise
                except Exception as exc:
                    last_exc = exc
                    logger.error(
                        f"Stream error for channel {channel_number} after {bytes_sent} bytes "
                        f"(attempt {attempt}/{max_retries}): {exc}"
                    )
                    # Auth/session errors (401, 403, 407, 458) mean the token or session is dead.
                    # 458 is a provider-specific "session rejected" code — treat it like token expiry.
                    http_status = (
                        exc.response.status_code
                        if isinstance(exc, requests.exceptions.HTTPError) and exc.response is not None
                        else None
                    )
                    is_session_error = http_status in (401, 403, 407, 458)
                    if is_session_error and not url_refreshed:
                        logger.warning(
                            f"Channel {channel_number}: session error ({http_status}) — "
                            f"forcing immediate lineup reload for fresh URL"
                        )
                        try:
                            from models import SessionLocal
                            with SessionLocal() as db_refresh:
                                load_channel_lineup(db_refresh)
                            with _channel_source_urls_lock:
                                fresh = _channel_source_urls.get(channel_number)
                            if fresh:
                                current_url[0] = fresh
                            url_refreshed = True
                        except Exception as reload_exc:
                            logger.error(f"Lineup reload failed: {reload_exc}")
                    # 458 from a fresh connection (0 bytes) means the provider is rate-limiting or
                    # blocking rapid reconnects — wait longer than the normal retry delay.
                    if http_status == 458 and bytes_sent - bytes_at_last_connect == 0:
                        logger.warning(
                            f"Channel {channel_number}: 458 with 0 bytes — provider likely rate-limiting; "
                            f"sleeping {retry_delay * 4:.0f}s before next attempt"
                        )
                        time.sleep(retry_delay * 4)
                    # Flush any partial prebuffer before retrying
                    if prebuf:
                        for c in prebuf:
                            bytes_sent += len(c)
                            yield c
                        prebuf = []
                        prebuffering = False

                attempt += 1

            logger.error(
                f"Max retries ({effective_max_retries}) reached for channel {channel_number}, giving up "
                f"(last error: {last_exc})"
            )

        except GeneratorExit:
            logger.debug(f"Client disconnected for channel {channel_number} after {bytes_sent} bytes")
        finally:
            with _active_streams_lock:
                _active_streams.pop(session_id, None)
            session.close()
            if obs:
                stream_metrics.release(obs)
            logger.info(f"Stream ended: channel {channel_number}, {bytes_sent} bytes sent")

    return StreamingResponse(
        generate(),
        media_type="video/mp2t",
        headers={"Cache-Control": "no-cache, no-store"},
    )


@router.get("/epg.xml")
async def serve_epg(db: Session = Depends(get_db)):
    """
    Serve a combined XMLTV EPG file built from iptv-org US guide data.
    Pass this URL to Plex DVR as your guide source instead of a zip code:
      http://<your-ip>:5005/epg.xml
    Cached for 12 hours; force-refresh via POST /epg/refresh.
    Only includes channels from the configured HDHomeRun provider (or all providers if none set).
    """
    import asyncio
    from epg_manager import run_epg_build, EPG_CACHE_PATH
    from models import get_epg_channel_map
    hdhr_provider_id = get_app_config(db, "hdhr_provider_id")
    item_ids = [int(hdhr_provider_id)] if hdhr_provider_id else None
    channel_map = get_epg_channel_map(db)
    raw_offset = get_app_config(db, "epg_time_offset_hours")
    time_offset = int(raw_offset) if raw_offset is not None else None

    await asyncio.to_thread(apart.run, run_epg_build, False, item_ids, channel_map, time_offset)
    return FileResponse(
        EPG_CACHE_PATH,
        media_type="application/xml",
        headers={"Cache-Control": "max-age=3600", "Access-Control-Allow-Origin": "*"},
    )


@router.post("/epg/refresh")
async def refresh_epg(db: Session = Depends(get_db)):
    """Force a rebuild of the EPG cache from source URLs."""
    import asyncio
    from epg_manager import run_epg_build
    from models import get_epg_channel_map
    hdhr_provider_id = get_app_config(db, "hdhr_provider_id")
    item_ids = [int(hdhr_provider_id)] if hdhr_provider_id else None
    channel_map = get_epg_channel_map(db)
    raw_offset = get_app_config(db, "epg_time_offset_hours")
    time_offset = int(raw_offset) if raw_offset is not None else None

    await asyncio.to_thread(apart.run, run_epg_build, True, item_ids, channel_map, time_offset)
    return RedirectResponse(url="/?success=EPG refreshed successfully", status_code=303)


@router.on_event("startup")
async def startup_event():
    logger.debug("HDHomeRun emulator lazy-start enabled (will start on first HDHR request)")
    # Pre-populate channel lineup so lineup_status.json never needs a DB hit during Plex polling
    try:
        from models import SessionLocal
        with SessionLocal() as db:
            load_channel_lineup(db)
    except Exception as exc:
        logger.warning(f"Could not pre-load channel lineup at startup: {exc}")

def ensure_emulator_started(force=False) -> bool:
    """Start the emulator thread if it's not already running.
    
    Args:
        force: If True, attempt to start even if disabled via environment variable
    """
    try:
        if not hdhomerun_emulator.is_running():
            logger.debug("Starting HDHomeRun emulator thread on demand...")
            result = hdhomerun_emulator.start(force=force)
            if result:
                logger.debug("HDHomeRun emulator thread started")
            else:
                logger.warning("HDHomeRun emulator thread failed to start (may be disabled)")
            return result
        return True
    except Exception as e:
        logger.error(f"Failed to start emulator: {e}")
        return False

@router.post("/hdhr/enable")
async def enable_discovery(next: str = Form(default="/hdhomerun")):
    """Enable HDHomeRun discovery"""
    # Use force=True to override environment variable
    if ensure_emulator_started(force=True):
        success_msg = "HDHomeRun discovery enabled successfully"
        if hdhomerun_emulator.is_env_disabled():
            success_msg += " (Note: Port 1900/UDP may not be exposed - check docker-compose.yml)"
        return RedirectResponse(url=f"{next}?success={success_msg}", status_code=303)
    return RedirectResponse(url=f"{next}?error=Failed to start HDHomeRun emulator - port 1900/UDP may not be exposed", status_code=303)

@router.post("/hdhr/disable")
async def disable_discovery(next: str = Form(default="/hdhomerun")):
    """Disable HDHomeRun discovery"""
    try:
        if hdhomerun_emulator.stop():
            return RedirectResponse(url=f"{next}?success=HDHomeRun discovery disabled", status_code=303)
        return RedirectResponse(url=f"{next}?error=Failed to stop HDHomeRun emulator", status_code=303)
    except Exception as e:
        logger.error(f"Failed to stop emulator: {e}")
        return RedirectResponse(url=f"{next}?error=Failed to stop HDHomeRun emulator", status_code=303)

@router.get("/discover.json")
async def hdhr_discover(db: Session = Depends(get_db)):
    """Return device discovery info"""
    # Note: SSDP doesn't need to be running for HTTP endpoints to work
    base_url = get_advertised_base_url()
    return {
        "FriendlyName": hdhomerun_emulator.friendly_name,
        "ModelNumber": hdhomerun_emulator.model,
        "FirmwareName": "hdhomerun_iptv",
        "FirmwareVersion": "1.0",
        "DeviceID": hdhomerun_emulator.device_id,
        "DeviceAuth": "iptv_emulator",
        "BaseURL": base_url,
        "LineupURL": f"{base_url}/lineup.json",
        "TunerCount": await provider_pool.tuner_count(db)
    }

@router.get("/lineup_status.json")
async def hdhr_lineup_status():
    """Return scanning status"""
    return {
        "ScanInProgress": 0,
        "ScanPossible": 1,
        "Source": "Cable",
        "SourceList": ["Cable"],
        "Found": len(_channel_source_urls)  # GIL-safe scalar read
    }

@router.get("/lineup.json")
async def hdhr_lineup(db: Session = Depends(get_db)):
    """Return channel lineup"""
    # Note: SSDP doesn't need to be running for HTTP endpoints to work
    channels = load_channel_lineup(db)
    return channels

@router.get("/channels", response_class=HTMLResponse)
async def channel_browser(request: Request):
    """Channel browser page — click to open streams in VLC or IINA"""
    template = templates.get_template("channels.html")
    rendered = template.render({"request": request, "active_page": "channels"})
    return HTMLResponse(content=rendered)

@router.get("/player/{channel_number:path}", response_class=HTMLResponse)
async def player_page(channel_number: str, request: Request, name: str = None, db: Session = Depends(get_db)):
    """Full-page video player for a single channel using mpegts.js"""
    # Ensure channel source URLs are populated
    with _channel_source_urls_lock:
        source_url = _channel_source_urls.get(channel_number)
    if not source_url:
        load_channel_lineup(db)
        with _channel_source_urls_lock:
            source_url = _channel_source_urls.get(channel_number)
    if not source_url:
        raise HTTPException(status_code=404, detail=f"Channel {channel_number} not found")

    channel_name = name or f"Channel {channel_number}"
    import urllib.parse as _up
    # Build the proxy stream URL (goes through /auto/v{num} so the server handles auth)
    base = str(request.base_url).rstrip("/")
    stream_url = f"{base}/auto/v{channel_number}?reserve=0"

    stash_kb    = config.PLAYER_STASH_KB
    latency_max = config.PLAYER_LATENCY_MAX
    latency_min = config.PLAYER_LATENCY_MIN

    template = templates.get_template("player.html")
    rendered = template.render({
        "request": request,
        "channel_number": channel_number,
        "channel_name": channel_name,
        "channel_name_encoded": _up.quote(channel_name),
        "stream_url_encoded": _up.quote(stream_url, safe=""),
        "stream_url_json": json.dumps(stream_url),
        # Same channel with AAC sound: browsers can't play AC-3. VLC and IINA get the plain stream.
        "browser_url_json": json.dumps(f"{base}/setup/try/{_up.quote(channel_number)}"),
        "vlc_href": f"/watch/{channel_number}?name={_up.quote(channel_name)}",
        "stash_kb": stash_kb,
        "latency_max": latency_max,
        "latency_min": latency_min,
    })
    return HTMLResponse(content=rendered)

@router.get("/watch/{channel_number:path}")
async def watch_channel(channel_number: str, request: Request, name: str = None):
    """
    Return a single-entry M3U playlist for the given channel number.
    macOS hands audio/x-mpegurl to whichever player handles .m3u files (VLC, IINA, etc.).
    Pass ?name=Channel+Name to embed a friendly title in the EXTINF line.
    """
    safe_name = name or f"Channel {channel_number}"
    # Build the stream URL from the request's base URL so VLC can reach the proxy
    base = str(request.base_url).rstrip("/")
    stream_url = f"{base}/auto/v{channel_number}?reserve=0"
    # Sanitise name for content-disposition header
    safe_filename = "".join(c for c in safe_name if c.isalnum() or c in " _-").strip() or f"channel_{channel_number}"
    m3u = f"#EXTM3U\n#EXTINF:-1 tvg-name=\"{safe_name}\",{safe_name}\n{stream_url}\n"
    return Response(
        content=m3u,
        media_type="application/octet-stream",
        headers={"Content-Disposition": f'attachment; filename="{safe_filename}.m3u"'},
    )

@router.get("/logos", response_class=HTMLResponse)
async def logos_page(request: Request, saved: str = "", removed: str = "", error: str = "", db: Session = Depends(get_db)):
    """Review and replace channel logos. A numbered file overrides ImageURL only."""
    channels = load_channel_lineup(db)
    rows = []
    for channel in channels:
        number = str(channel.get("GuideNumber") or "")
        if not logos.valid_number(number):
            continue
        rows.append({
            "number": number,
            "name": channel.get("GuideName") or number,
            "image": channel.get("ImageURL") or "",
            "custom": logos.find_override(number) is not None,
        })
    rows.sort(key=lambda row: int(row["number"]))
    template = templates.get_template("logos.html")
    rendered = template.render({
        "request": request,
        "active_page": "logos",
        "channels": rows,
        "custom_count": sum(1 for row in rows if row["custom"]),
        "saved": saved if logos.valid_number(saved) else "",
        "removed": removed if logos.valid_number(removed) else "",
        "error": error[:200],
    })
    return HTMLResponse(content=rendered)


@router.get("/logos/{filename}")
async def serve_logo(filename: str):
    path = logos.safe_file(filename)
    if not path:
        raise HTTPException(status_code=404, detail="Logo not found")
    return FileResponse(path, headers={"Cache-Control": "no-cache"})



def _sync_logo(number: str) -> None:
    """Update the cached guide icon and the Jellyfin channel picture."""
    try:
        import logo_publish
        from m3u_service import HDHR_PLAYLIST_FILENAME
        logo_publish.sync_number(
            number,
            get_advertised_base_url(),
            os.path.join(config.M3U_DIR, "generated_epg.xml"),
            os.path.join(config.M3U_DIR, HDHR_PLAYLIST_FILENAME),
        )
    except Exception:
        logger.exception("logo sync failed for %s", number)


@router.post("/logos/upload")
async def upload_logo(number: str = Form(""), file: UploadFile = File(...)):
    if not logos.valid_number(number):
        return RedirectResponse("/logos?error=Bad+channel+number", status_code=303)
    data = await file.read(logos.MAX_BYTES + 1)
    try:
        logos.save_override(number, data)
    except ValueError as exc:
        return RedirectResponse(f"/logos?error={exc}", status_code=303)
    _sync_logo(number)
    return RedirectResponse(f"/logos?saved={number}#ch{number}", status_code=303)


@router.post("/logos/delete")
async def delete_logo(number: str = Form("")):
    if logos.valid_number(number):
        logos.delete_override(number)
        _sync_logo(number)
    return RedirectResponse(f"/logos?removed={number}#ch{number}", status_code=303)
