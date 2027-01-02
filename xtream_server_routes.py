from fastapi import APIRouter, Depends, HTTPException, Query, Form, Request
from fastapi.responses import JSONResponse, StreamingResponse, RedirectResponse, Response, FileResponse
from sqlalchemy.orm import Session
from models import get_db, Item, SessionLocal
from hdhomerun_routes import register_extra_channels, _active_streams, _active_streams_lock, _SESSION_STALE_SECONDS, get_active_stream_count, is_ip_blocked, try_admit_session, KILL_BLOCK_SECONDS, get_provider_session, _is_hls_url
import account_health
import apart
import provider_pool
from streaming import registry
import asyncio
import collections
import config
import gc
import hashlib
import json
import logging
import os
import re
import fnmatch
import sqlite3
import time
import queue as _queue
import threading
import uuid
import unicodedata
import urllib.parse
import requests
from contextlib import closing, contextmanager
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Optional
from hls_utils import resolve_hls_variant
from redact import redact
from streaming import metrics as stream_metrics

logger = logging.getLogger(__name__)
router = APIRouter()

M3U_DIR = config.M3U_DIR


# ---------------------------------------------------------------------------
# Credentials
# ---------------------------------------------------------------------------

def verify_credentials(username: str, password: str, item: Item) -> bool:
    expected_user = item.proxy_username or "iptv"
    expected_pass = item.proxy_password or "iptv"
    return username == expected_user and password == expected_pass


def _get_item_by_credentials(username: str, password: str, db: Session):
    """Look up provider by proxy credentials. Returns first match or None."""
    items = db.query(Item).all()
    matches = [
        i for i in items
        if i.enabled
        and (i.proxy_username or "iptv") == username
        and (i.proxy_password or "iptv") == password
    ]
    if not matches:
        return None
    if len(matches) > 1:
        logger.warning(
            f"Multiple providers share credentials '{username}' — using '{matches[0].name}'. "
            "Set unique proxy credentials per provider in Settings."
        )
    return matches[0]


def _item_id_from_stream_id(stream_id: int) -> int:
    """Extract provider item_id from a namespaced stream_id."""
    if stream_id >= 1_000_000_000:
        return stream_id // 1_000_000_000   # episode namespace: item_id * 1e9 + ep_id
    return stream_id // 100_000_000          # live/VOD/series namespace: item_id * 1e8 + offset


def _get_item_by_stream_id(stream_id: int, db: Session):
    """Look up provider by extracting item_id from namespaced stream_id."""
    item_id = _item_id_from_stream_id(stream_id)
    return db.query(Item).filter(Item.id == item_id).first()


def _unauthorized() -> JSONResponse:
    return JSONResponse({"user_info": {"auth": 0}}, status_code=401)


def _get_base_url() -> str:
    return config.ADVERTISED_BASE_URL


async def get_item_for_slug(provider_slug: str, db: Session = Depends(get_db)) -> Item:
    item = db.query(Item).filter(Item.slug == provider_slug).first()
    if not item or not item.enabled:
        all_items = db.query(Item).all()
        available = [f"/{i.slug}/" for i in all_items if i.slug and i.enabled]
        raise HTTPException(
            status_code=404,
            detail={"error": "Provider not found", "available_providers": available},
        )
    return item


# ---------------------------------------------------------------------------
# Data models
# ---------------------------------------------------------------------------

@dataclass(slots=True)
class StreamEntry:
    stream_id: int
    name: str
    logo: str
    category_name: str
    category_id: str
    url: str            # actual upstream URL — never exposed to clients
    stream_type: str    # "live" only (VOD/series are in SQLite)
    guide_number: str
    tvg_id: str
    item_id: int = 0


@dataclass(slots=True)
class XtreamCache:
    fingerprint: tuple
    live_streams: list           # StreamEntry list — live channels only (~100–200 entries)
    live_stream_map: dict        # stream_id -> StreamEntry (live only)
    live_categories: list
    vod_categories: list
    series_categories: list
    live_id_to_guide: dict
    extra_channel_urls: dict
    extra_channel_names: dict
    db_path: str                 # SQLite catalog (VOD + Series rows)
    vod_json_path: str           # pre-built JSON array for get_vod_streams
    series_json_path: str        # pre-built JSON array for get_series
    item_id: int                 # primary provider item id


# Per-item cache: item_id -> XtreamCache
_cache: dict[int, XtreamCache] = {}
_cache_lock = asyncio.Lock()

def invalidate_xtream_cache(item_id: int) -> None:
    """Drop cached catalog for a provider so the next request rebuilds it."""
    _cache.pop(item_id, None)

# Tracks last build failure time per item_id to prevent tight rebuild loops
_build_failures: dict[int, float] = {}
_BUILD_RETRY_COOLDOWN = 60.0  # seconds before retrying after a failed build


# ---------------------------------------------------------------------------
# Stream ID helpers
# ---------------------------------------------------------------------------

def _make_id(item_id: int, tvg_id_str: str, type_offset: int) -> int:
    base = item_id * 100_000_000 + type_offset
    try:
        return base + int(tvg_id_str)
    except (ValueError, TypeError):
        return base + (int(hashlib.md5(tvg_id_str.encode()).hexdigest(), 16) % 9_000_000)


def _live_id(item_id: int, tvg_id: str) -> int:
    return _make_id(item_id, tvg_id, 0)


def _vod_id(item_id: int, tvg_id: str) -> int:
    return _make_id(item_id, tvg_id, 10_000_000)


def _series_id(item_id: int, tvg_id: str) -> int:
    return _make_id(item_id, tvg_id, 20_000_000)


def _episode_id(item_id: int, upstream_ep_id: int) -> int:
    return item_id * 1_000_000_000 + upstream_ep_id


# ---------------------------------------------------------------------------
# Lazy URL caches (populated on first play)
# ---------------------------------------------------------------------------

_episode_cache: dict = {}
_episode_cache_lock = threading.Lock()

_vod_url_cache: dict = {}
_vod_url_cache_lock = threading.Lock()

_CACHE_MAX = 10_000

_UPSTREAM_HEADERS = {
    "User-Agent": config.PROXY_USER_AGENT,
    "Accept": "application/json, text/plain, */*",
}


def swap_cached_urls(item_id: int, swap) -> None:
    """Pass the addresses held in memory through `swap`, after a provider's login changed."""
    invalidate_xtream_cache(item_id)
    for lock, urls in ((_episode_cache_lock, _episode_cache), (_vod_url_cache_lock, _vod_url_cache)):
        with lock:
            for key, url in urls.items():
                urls[key] = swap(url)


# ---------------------------------------------------------------------------
# M3U parsing helpers
# ---------------------------------------------------------------------------

def _normalize(s: str) -> str:
    s = (s or "").lower().strip()
    s = unicodedata.normalize("NFKD", s)
    s = "".join(c for c in s if not unicodedata.combining(c))
    return " ".join(s.split())


def _strict_norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", _normalize(s))


def _split_extinf(line: str):
    """Split #EXTINF line into (attrs_str, display_name) respecting quoted values."""
    in_quotes = False
    for idx, c in enumerate(line):
        if c == '"':
            in_quotes = not in_quotes
        elif c == ',' and not in_quotes:
            return line[:idx], line[idx + 1:].strip()
    return line, ""


_ATTR_RE = re.compile(r'(tvg-id|tvg-name|tvg-logo|group-title|tvg-chno)="([^"]*)"')


def _stream_m3u_file(path: str):
    """Stream M3U entries one at a time — O(1) memory regardless of file size."""
    try:
        f = open(path, "r", encoding="utf-8", errors="ignore")
    except FileNotFoundError:
        return
    try:
        prev_extinf = None
        first = True
        for raw in f:
            line = raw.rstrip("\n")
            if first:
                first = False
                if line.strip() == "#EXTM3U":
                    continue
            if line.startswith("#EXTINF"):
                prev_extinf = line
            elif prev_extinf is not None:
                url = line.strip()
                attrs_str, display_name = _split_extinf(prev_extinf)
                attrs = dict(_ATTR_RE.findall(attrs_str))
                yield {
                    "tvg_id": attrs.get("tvg-id", ""),
                    "tvg_name": attrs.get("tvg-name", ""),
                    "logo": attrs.get("tvg-logo", ""),
                    "group_title": attrs.get("group-title", ""),
                    "tvg_chno": attrs.get("tvg-chno", ""),
                    "display_name": display_name,
                    "url": url,
                }
                prev_extinf = None
    finally:
        f.close()


def _xi_display_norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", (s or ""))
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = s.lower()
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


# ---------------------------------------------------------------------------
# SQLite catalog helpers
# ---------------------------------------------------------------------------

_CATALOG_SCHEMA = """
CREATE TABLE IF NOT EXISTS streams (
    stream_id   INTEGER PRIMARY KEY,
    tvg_id      TEXT    NOT NULL DEFAULT '',
    name        TEXT    NOT NULL DEFAULT '',
    logo        TEXT    NOT NULL DEFAULT '',
    category_name TEXT  NOT NULL DEFAULT '',
    category_id TEXT    NOT NULL DEFAULT '1',
    url         TEXT    NOT NULL DEFAULT '',
    stream_type TEXT    NOT NULL,
    item_id     INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_item_type ON streams(item_id, stream_type);
"""


@contextmanager
def _catalog_conn(db_path: str):
    conn = sqlite3.connect(db_path, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()


def _catalog_lookup(db_path: str, stream_id: int):
    with _catalog_conn(db_path) as conn:
        return conn.execute(
            "SELECT * FROM streams WHERE stream_id=?", (stream_id,)
        ).fetchone()


# ---------------------------------------------------------------------------
# Cache fingerprint + build
# ---------------------------------------------------------------------------

def _compute_fingerprint(items: list) -> tuple:
    parts = []
    for item in items:
        for fname in (f"xtream_playlist_{item.id}.m3u", f"filtered_playlist_{item.id}.m3u"):
            path = os.path.join(M3U_DIR, fname)
            try:
                st = os.stat(path)
                parts.append((path, st.st_mtime, st.st_size))
            except FileNotFoundError:
                parts.append((path, 0, 0))
        parts.append(("xtream_includes", item.id, getattr(item, "xtream_includes", None) or ""))
    return tuple(parts)


def _build_categories(streams: list) -> tuple:
    """Return (category_list, name_to_id_map). IDs assigned alphabetically."""
    seen = {}
    for s in streams:
        if s.category_name not in seen:
            seen[s.category_name] = str(len(seen) + 1)
    cat_list = [
        {"category_id": cid, "category_name": name, "parent_id": 0}
        for name, cid in sorted(seen.items())
    ]
    return cat_list, seen


def _build_cache(items: list, fingerprint: tuple) -> XtreamCache:  # noqa: C901
    primary_item_id = items[0].id
    db_key = "_".join(str(i.id) for i in items)
    db_path = os.path.join(M3U_DIR, f"catalog_{db_key}.db")
    vod_json_path = os.path.join(M3U_DIR, f"vod_cache_{db_key}.json")
    series_json_path = os.path.join(M3U_DIR, f"series_cache_{db_key}.json")

    # ---- Live channels: stream filtered playlists (small files) ----
    used_guide_numbers: set = set()
    next_available = 1
    channels_by_name: dict = {}

    for item in items:
        filtered_path = os.path.join(M3U_DIR, f"filtered_playlist_{item.id}.m3u")
        for e in _stream_m3u_file(filtered_path):
            display = (e["tvg_name"] or e["display_name"]).replace("_", " ").strip()
            norm = _strict_norm(display)

            tvg_chno = e["tvg_chno"]
            if tvg_chno:
                guide_num = tvg_chno
                explicit = True
            else:
                while str(next_available) in used_guide_numbers:
                    next_available += 1
                guide_num = str(next_available)
                next_available += 1
                explicit = False

            sid = _live_id(item.id, e["tvg_id"])
            entry = StreamEntry(
                stream_id=sid,
                name=display,
                logo=e["logo"],
                category_name=e["group_title"] or "Live",
                category_id="",
                url=e["url"],
                stream_type="live",
                guide_number=guide_num,
                tvg_id=e["tvg_id"],
                item_id=item.id,
            )

            existing = channels_by_name.get(norm)
            if existing is None:
                channels_by_name[norm] = (entry, explicit)
                used_guide_numbers.add(guide_num)
            elif not existing[1] and explicit:
                used_guide_numbers.discard(existing[0].guide_number)
                channels_by_name[norm] = (entry, explicit)
                used_guide_numbers.add(guide_num)

    # ---- Pre-build extra channel pattern matchers (one per item) ----
    def _make_matcher(compiled_patterns):
        def _matches(display: str) -> bool:
            norm_d = _xi_display_norm(display)
            for kind, matcher in compiled_patterns:
                if kind == "word":
                    if matcher.search(norm_d):
                        return True
                else:
                    if fnmatch.fnmatch(re.sub(r"\s+", "", norm_d), matcher):
                        return True
            return False
        return _matches

    item_matchers = []  # list of (item, has_patterns, match_fn)
    for item in items:
        raw_xi = getattr(item, "xtream_includes", None) or ""
        patterns = [p.strip() for p in raw_xi.split(",") if p.strip()]
        if not patterns:
            item_matchers.append((item, False, None))
            continue

        compiled = []
        for p in patterns:
            # Behavior:
            # - If user supplies '*' wildcards, treat as fnmatch on normalized alphanum.
            # - If no '*', treat as a word/phrase match (more user-friendly than exact match).
            if "*" in p:
                if p.startswith("*") and p.endswith("*") and p.count("*") == 2:
                    inner = _xi_display_norm(p[1:-1])
                    if inner:
                        words = inner.split()
                        rx = re.compile(r"\b" + r"\s+".join(re.escape(w) for w in words) + r"\b")
                        compiled.append(("word", rx))
                else:
                    compiled.append(("fnmatch", re.sub(r"[^a-z0-9*]+", "", p.lower())))
            else:
                inner = _xi_display_norm(p)
                if inner:
                    words = inner.split()
                    rx = re.compile(r"\b" + r"\s+".join(re.escape(w) for w in words) + r"\b")
                    compiled.append(("word", rx))

        item_matchers.append((item, bool(compiled), _make_matcher(compiled)))

    # ---- Single-pass streaming: VOD + Series → SQLite + JSON; live → extra channels ----
    vod_tmp = vod_json_path + ".tmp"
    series_tmp = series_json_path + ".tmp"

    conn = sqlite3.connect(db_path, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.executescript(_CATALOG_SCHEMA)
    conn.execute("DELETE FROM streams")

    batch: list = []
    BATCH_SIZE = 2000

    def _flush():
        if batch:
            conn.executemany(
                "INSERT OR REPLACE INTO streams "
                "(stream_id,tvg_id,name,logo,category_name,category_id,url,stream_type,item_id) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                batch,
            )
            batch.clear()

    extra_channel_urls: dict = {}
    extra_channel_names: dict = {}

    with open(vod_tmp, "w", encoding="utf-8") as vod_f, \
         open(series_tmp, "w", encoding="utf-8") as series_f:
        vod_f.write("[")
        series_f.write("[")
        vod_first = series_first = True

        for item, has_patterns, _matches in item_matchers:
            full_path = os.path.join(M3U_DIR, f"xtream_playlist_{item.id}.m3u")

            for e in _stream_m3u_file(full_path):
                gt = e["group_title"]
                display = (e["tvg_name"] or e["display_name"]).strip()
                if not display:
                    continue

                if gt == "VOD":
                    sid = _vod_id(item.id, e["tvg_id"])
                    batch.append((sid, e["tvg_id"], display, e["logo"] or "",
                                  "VOD", "1", e["url"] or "", "movie", item.id))
                    if len(batch) >= BATCH_SIZE:
                        _flush()
                    obj = {
                        "num": sid, "name": display, "stream_type": "movie",
                        "stream_id": sid, "stream_icon": e["logo"] or "",
                        "rating": "0", "added": "0",
                        "category_id": "1", "category_name": "VOD",
                        "container_extension": "mp4", "custom_sid": "",
                        "direct_source": "",
                    }
                    if not vod_first:
                        vod_f.write(",")
                    vod_f.write(json.dumps(obj, ensure_ascii=False))
                    vod_first = False

                elif gt == "Series":
                    sid = _series_id(item.id, e["tvg_id"])
                    batch.append((sid, e["tvg_id"], display, e["logo"] or "",
                                  "Series", "1", e["url"] or "", "series", item.id))
                    if len(batch) >= BATCH_SIZE:
                        _flush()
                    obj = {
                        "num": sid, "name": display, "series_id": sid,
                        "stream_icon": e["logo"] or "",
                        "rating": "0", "added": "0",
                        "category_id": "1", "category_name": "Series",
                        "cover": e["logo"] or "", "plot": "", "cast": "",
                        "director": "", "genre": "", "release_date": "",
                        "last_modified": "0", "episode_run_time": "0",
                        "youtube_trailer": "",
                    }
                    if not series_first:
                        series_f.write(",")
                    series_f.write(json.dumps(obj, ensure_ascii=False))
                    series_first = False

                elif has_patterns:
                    # Extra channel candidate — live channel not in filtered playlist
                    disp = display.replace("_", " ").strip()
                    norm_name = _strict_norm(disp)
                    if norm_name in channels_by_name:
                        continue
                    if not _matches(disp):
                        continue
                    sid = _live_id(item.id, e["tvg_id"])
                    guide_num = e["tvg_id"]
                    entry = StreamEntry(
                        stream_id=sid,
                        name=disp,
                        logo=e["logo"],
                        category_name=gt or "Live",
                        category_id="",
                        url=e["url"],
                        stream_type="live",
                        guide_number=guide_num,
                        tvg_id=e["tvg_id"],
                        item_id=item.id,
                    )
                    channels_by_name[norm_name] = (entry, False)
                    used_guide_numbers.add(guide_num)
                    extra_channel_urls[guide_num] = e["url"]
                    extra_channel_names[guide_num] = disp

        vod_f.write("]")
        series_f.write("]")

    _flush()
    conn.commit()
    conn.close()

    os.replace(vod_tmp, vod_json_path)
    os.replace(series_tmp, series_json_path)

    # ---- Assemble live streams ----
    live_streams = []
    live_stream_map = {}
    live_id_to_guide = {}
    for entry, _ in channels_by_name.values():
        live_streams.append(entry)
        live_stream_map[entry.stream_id] = entry
        live_id_to_guide[entry.stream_id] = entry.guide_number

    live_cats, live_cat_map = _build_categories(live_streams)
    for s in live_streams:
        s.category_id = live_cat_map.get(s.category_name, "1")

    vod_cats = [{"category_id": "1", "category_name": "VOD", "parent_id": 0}]
    series_cats = [{"category_id": "1", "category_name": "Series", "parent_id": 0}]

    gc.collect()

    try:
        with _catalog_conn(db_path) as conn:
            vod_count = conn.execute(
                "SELECT COUNT(*) FROM streams WHERE stream_type='movie'"
            ).fetchone()[0]
            series_count = conn.execute(
                "SELECT COUNT(*) FROM streams WHERE stream_type='series'"
            ).fetchone()[0]
    except Exception:
        vod_count = series_count = 0

    provider_label = ", ".join(f"'{i.name}'" for i in items)
    logger.info(
        f"Xtream cache built [{provider_label}]: {len(live_streams)} live, "
        f"{vod_count} VOD, {series_count} series → {db_path}"
    )

    return XtreamCache(
        fingerprint=fingerprint,
        live_streams=live_streams,
        live_stream_map=live_stream_map,
        live_categories=live_cats,
        vod_categories=vod_cats,
        series_categories=series_cats,
        live_id_to_guide=live_id_to_guide,
        extra_channel_urls=extra_channel_urls,
        extra_channel_names=extra_channel_names,
        db_path=db_path,
        vod_json_path=vod_json_path,
        series_json_path=series_json_path,
        item_id=primary_item_id,
    )


async def get_xtream_cache(db: Session, item: Item) -> XtreamCache:
    global _cache
    fingerprint = _compute_fingerprint([item])
    async with _cache_lock:
        cached = _cache.get(item.id)
        if cached and cached.fingerprint == fingerprint:
            # Verify catalog files still exist (could be deleted externally)
            if (os.path.exists(cached.db_path)
                    and os.path.exists(cached.vod_json_path)
                    and os.path.exists(cached.series_json_path)):
                return cached

        # Enforce cooldown after build failures to prevent tight rebuild loops
        last_fail = _build_failures.get(item.id, 0.0)
        if time.time() - last_fail < _BUILD_RETRY_COOLDOWN:
            logger.warning(
                f"Xtream cache build cooldown active for item {item.id} "
                f"({_BUILD_RETRY_COOLDOWN - (time.time() - last_fail):.0f}s remaining) — "
                f"returning {'stale cache' if cached else 'error'}"
            )
            if cached:
                return cached
            raise HTTPException(status_code=503, detail="Cache unavailable — build failed recently, try again shortly")

        try:
            # Only the values the build reads: a database row can't go to another process.
            plain = SimpleNamespace(id=item.id, name=item.name, xtream_includes=item.xtream_includes)
            new_cache = await asyncio.to_thread(apart.run, _build_cache, [plain], fingerprint)
        except Exception as exc:
            _build_failures[item.id] = time.time()
            logger.error(f"Xtream cache build failed for item {item.id}: {exc}", exc_info=True)
            if cached:
                logger.warning(f"Xtream cache: returning stale cache for item {item.id} after build failure")
                return cached
            raise HTTPException(status_code=503, detail=f"Cache build failed: {redact(exc)}")

        _build_failures.pop(item.id, None)
        _cache[item.id] = new_cache
        if new_cache.extra_channel_urls:
            register_extra_channels(new_cache.extra_channel_urls, new_cache.extra_channel_names)
        return new_cache


_preparing: dict[int, asyncio.Task] = {}


def catalog_ready(item_id: int) -> bool:
    """Whether the movies and series can be read. The first build after setup takes a while."""
    if item_id in _cache:
        return True
    path = os.path.join(M3U_DIR, f"catalog_{item_id}.db")
    if not os.path.exists(path):
        return False
    try:
        with closing(sqlite3.connect(f"file:{urllib.parse.quote(path)}?mode=ro", uri=True, timeout=2)) as conn:
            return conn.execute("SELECT 1 FROM streams LIMIT 1").fetchone() is not None
    except sqlite3.Error:
        return False


async def _prepare(item_id: int) -> None:
    # Without the provider's lists, a build would replace a good catalog with an empty one.
    if not os.path.exists(os.path.join(M3U_DIR, f"xtream_playlist_{item_id}.m3u")):
        return
    try:
        with SessionLocal() as db:
            item = db.query(Item).filter(Item.id == item_id).first()
            if item:
                await get_xtream_cache(db, item)
    except Exception as exc:  # noqa: BLE001 - the next page view tries again
        logger.warning(f"Movies and series are not ready for item {item_id}: {redact(exc)}")


def prepare_catalog(item_id: int) -> None:
    """Build the movies and series in the background, unless that is already happening."""
    running = _preparing.get(item_id)
    if not running or running.done():
        _preparing[item_id] = asyncio.create_task(_prepare(item_id))


# ---------------------------------------------------------------------------
# JSON serialization helpers
# ---------------------------------------------------------------------------

def _stream_to_json(entry: StreamEntry) -> dict:
    """Used for live streams only."""
    return {
        "num": entry.stream_id,
        "name": entry.name,
        "stream_type": "live",
        "stream_id": entry.stream_id,
        "stream_icon": entry.logo,
        "epg_channel_id": entry.tvg_id,
        "added": "0",
        "category_id": entry.category_id,
        "category_name": entry.category_name,
        "custom_sid": "",
        "tv_archive": 0,
        "direct_source": "",
    }


def _auth_response(base_url: str, item: Item) -> dict:
    try:
        from urllib.parse import urlparse
        parsed = urlparse(base_url)
        srv_host = parsed.hostname or "127.0.0.1"
        srv_port = str(parsed.port or 5005)
        srv_scheme = parsed.scheme or "http"
    except Exception:
        srv_host, srv_port, srv_scheme = "127.0.0.1", "5005", "http"

    return {
        "user_info": {
            "username": item.proxy_username or "iptv",
            "password": item.proxy_password or "iptv",
            "message": "",
            "auth": 1,
            "status": "Active",
            "exp_date": "9999999999",
            "is_trial": "0",
            "active_cons": "0",
            "created_at": "0",
            "max_connections": "10",
            "allowed_output_formats": ["ts", "m3u8", "rtmp"],
        },
        "server_info": {
            "url": srv_host,
            "port": srv_port,
            "https_port": "443",
            "server_protocol": srv_scheme,
            "rtmp_port": "1935",
            "timezone": "UTC",
            "timestamp_now": int(time.time()),
            "time_now": time.strftime("%Y-%m-%d %H:%M:%S"),
        },
    }


def _vod_info_response_from_row(row) -> dict:
    return {
        "info": {
            "name": row["name"],
            "o_name": row["name"],
            "cover_big": row["logo"],
            "movie_image": row["logo"],
            "release_date": "",
            "episode_run_time": "",
            "rating": "0",
            "description": "",
            "genre": "",
            "cast": "",
            "director": "",
            "youtube_trailer": "",
        },
        "movie_data": {
            "stream_id": row["stream_id"],
            "name": row["name"],
            "added": "0",
            "category_id": row["category_id"],
            "container_extension": "mp4",
            "custom_sid": "",
            "direct_source": "",
        },
    }


# ---------------------------------------------------------------------------
# Upstream fetch helpers (lazy VOD URL resolution + series info)
# ---------------------------------------------------------------------------

def _fetch_vod_info(tvg_id: str, item: Item) -> Optional[dict]:
    """The provider's own get_vod_info reply, or None when it can't be had."""
    asker = account_health.asker(item)
    base = asker.server_url.rstrip("/")
    try:
        resp = requests.get(
            f"{base}/player_api.php",
            params={
                "username": asker.username,
                "password": asker.user_pass,
                "action": "get_vod_info",
                "vod_id": tvg_id,
            },
            headers={**_UPSTREAM_HEADERS, "Referer": base},
            timeout=15,
        )
        resp.raise_for_status()
        return resp.json()
    except Exception as exc:
        logger.warning(f"Upstream get_vod_info failed for vod {tvg_id}: {exc}")
        return None


def _fetch_vod_url(stream_id: int, tvg_id: str, item_id: int, db: Session) -> Optional[str]:
    item = db.query(Item).filter(Item.id == item_id).first()
    if not item:
        return None
    data = _fetch_vod_info(tvg_id, item)
    if data is None:
        return None

    base = item.server_url.rstrip("/")
    ext = (data.get("movie_data") or {}).get("container_extension") or "mp4"
    url = f"{base}/movie/{item.username}/{item.user_pass}/{tvg_id}.{ext}"
    with _vod_url_cache_lock:
        if len(_vod_url_cache) >= _CACHE_MAX:
            for k in list(_vod_url_cache)[: _CACHE_MAX // 2]:
                del _vod_url_cache[k]
        _vod_url_cache[stream_id] = url
    return url


def _series_info_fallback_from_row(row) -> dict:
    return {
        "info": {
            "name": row["name"],
            "cover": row["logo"],
            "plot": "",
            "cast": "",
            "director": "",
            "genre": "",
            "release_date": "",
            "rating": "0",
            "backdrop_path": [],
            "youtube_trailer": "",
            "episode_run_time": "0",
            "category_id": row["category_id"],
        },
        "episodes": {},
    }


def _fetch_series_info_from_row(row, db: Session) -> dict:
    item = db.query(Item).filter(Item.id == row["item_id"]).first()
    if not item:
        return _series_info_fallback_from_row(row)

    try:
        # The addresses below keep the series' own account: the pool swaps it when a title plays.
        base = item.server_url.rstrip("/")
        asker = account_health.asker(item)
        asked = asker.server_url.rstrip("/")
        resp = requests.get(
            f"{asked}/player_api.php",
            params={
                "username": asker.username,
                "password": asker.user_pass,
                "action": "get_series_info",
                "series_id": row["tvg_id"],
            },
            headers={**_UPSTREAM_HEADERS, "Referer": asked},
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()
    except Exception as exc:
        logger.warning(f"Upstream get_series_info failed for series {row['tvg_id']}: {exc}")
        return _series_info_fallback_from_row(row)

    episodes_out = {}
    episodes_data = data.get("episodes", {})

    def _cache_episode(upstream_ep_id: int, ep_ext: str) -> int:
        local_id = _episode_id(row["item_id"], upstream_ep_id)
        upstream_url = f"{base}/series/{item.username}/{item.user_pass}/{upstream_ep_id}.{ep_ext}"
        with _episode_cache_lock:
            if len(_episode_cache) >= _CACHE_MAX:
                for k in list(_episode_cache)[: _CACHE_MAX // 2]:
                    del _episode_cache[k]
            _episode_cache[local_id] = upstream_url
        return local_id

    def _process_ep(ep: dict) -> dict | None:
        if not isinstance(ep, dict):
            return None
        try:
            upstream_ep_id = int(ep.get("id", 0))
        except (ValueError, TypeError):
            return None
        ep_ext = ep.get("container_extension", "mp4")
        local_id = _cache_episode(upstream_ep_id, ep_ext)
        ep_out = dict(ep)
        ep_out["id"] = str(local_id)
        ep_out["direct_source"] = ""
        return ep_out

    if isinstance(episodes_data, list):
        if episodes_data and isinstance(episodes_data[0], list):
            # List-of-seasons: [[ep, ep, ...], [ep, ep, ...], ...]
            for season_idx, season_episodes in enumerate(episodes_data):
                season_list = [r for ep in season_episodes
                               if (r := _process_ep(ep)) is not None]
                if season_list:
                    episodes_out[str(season_idx + 1)] = season_list
        else:
            # Flat list of episodes — all belong to season 1
            season_list = [r for ep in episodes_data
                           if (r := _process_ep(ep)) is not None]
            if season_list:
                episodes_out["1"] = season_list
    else:
        # Standard dict format: {"1": [ep, ...], "2": [ep, ...]}
        for season_num, episodes in episodes_data.items():
            season_list = [r for ep in episodes
                           if (r := _process_ep(ep)) is not None]
            if season_list:
                episodes_out[season_num] = season_list

    info = data.get("info", {})
    info.setdefault("name", row["name"])
    info.setdefault("cover", row["logo"])
    return {"info": info, "episodes": episodes_out}


# ---------------------------------------------------------------------------
# Xtream API endpoint
# ---------------------------------------------------------------------------

async def _handle_player_api(
    username: str,
    password: str,
    action: Optional[str],
    vod_id: Optional[str],
    series_id: Optional[str],
    db: Session,
    item: Item,
) -> Response:
    if not verify_credentials(username, password, item):
        return _unauthorized()

    base_url = _get_base_url()
    cache = await get_xtream_cache(db, item)

    if action is None:
        return JSONResponse(_auth_response(base_url, item))

    if action == "get_live_categories":
        return JSONResponse(cache.live_categories)
    if action == "get_vod_categories":
        return JSONResponse(cache.vod_categories)
    if action == "get_series_categories":
        return JSONResponse(cache.series_categories)

    if action == "get_live_streams":
        return JSONResponse([_stream_to_json(s) for s in cache.live_streams])

    # VOD and series lists are served directly from pre-built JSON files — zero RAM cost
    if action == "get_vod_streams":
        if not os.path.exists(cache.vod_json_path):
            return JSONResponse([])
        return FileResponse(cache.vod_json_path, media_type="application/json")
    if action == "get_series":
        if not os.path.exists(cache.series_json_path):
            return JSONResponse([])
        return FileResponse(cache.series_json_path, media_type="application/json")

    if action == "get_vod_info" and vod_id:
        try:
            sid = int(vod_id)
        except (ValueError, TypeError):
            return JSONResponse({"info": {}, "movie_data": {}})
        row = await asyncio.to_thread(_catalog_lookup, cache.db_path, sid)
        if not row or row["stream_type"] != "movie":
            return JSONResponse({"info": {}, "movie_data": {}})
        return JSONResponse(_vod_info_response_from_row(row))

    if action == "get_series_info" and series_id:
        try:
            sid = int(series_id)
        except (ValueError, TypeError):
            return JSONResponse({"info": {}, "episodes": {}})
        row = await asyncio.to_thread(_catalog_lookup, cache.db_path, sid)
        if not row or row["stream_type"] != "series":
            return JSONResponse({"info": {}, "episodes": {}})
        return JSONResponse(await asyncio.to_thread(_fetch_series_info_from_row, row, db))

    return JSONResponse({"error": "Unknown action"}, status_code=400)


@router.get("/{provider_slug}/player_api.php")
async def player_api_get(
    provider_slug: str,
    username: str = Query(...),
    password: str = Query(...),
    action: Optional[str] = Query(None),
    vod_id: Optional[str] = Query(None),
    series_id: Optional[str] = Query(None),
    db: Session = Depends(get_db),
    item: Item = Depends(get_item_for_slug),
):
    return await _handle_player_api(username, password, action, vod_id, series_id, db, item)


@router.post("/{provider_slug}/player_api.php")
async def player_api_post(
    provider_slug: str,
    username: str = Form(...),
    password: str = Form(...),
    action: Optional[str] = Form(None),
    vod_id: Optional[str] = Form(None),
    series_id: Optional[str] = Form(None),
    db: Session = Depends(get_db),
    item: Item = Depends(get_item_for_slug),
):
    return await _handle_player_api(username, password, action, vod_id, series_id, db, item)


# ---------------------------------------------------------------------------
# M3U playlist endpoints
# ---------------------------------------------------------------------------

async def _m3u_generator(cache: XtreamCache, base_url: str, username: str, password: str, slug: str):
    """Async generator — yields M3U lines without holding full catalog in RAM."""
    yield "#EXTM3U\n"
    for s in cache.live_streams:
        url = f"{base_url}/{slug}/live/{username}/{password}/{s.stream_id}.ts"
        yield (
            f'#EXTINF:-1 tvg-id="{s.tvg_id}" tvg-name="{s.name}" '
            f'tvg-logo="{s.logo}" group-title="{s.category_name}",{s.name}\n'
            f"{url}\n"
        )

    # Stream VOD/series from SQLite via thread (avoids blocking the event loop)
    def _fetch_rows(stream_type: str) -> list:
        with _catalog_conn(cache.db_path) as conn:
            conn.row_factory = None  # return plain tuples for speed
            return conn.execute(
                "SELECT stream_id, tvg_id, name, logo, category_name "
                "FROM streams WHERE item_id=? AND stream_type=?",
                (cache.item_id, stream_type),
            ).fetchall()

    for sid, tvg_id, name, logo, cat in await asyncio.to_thread(_fetch_rows, "movie"):
        url = f"{base_url}/{slug}/movie/{username}/{password}/{sid}.mp4"
        yield (
            f'#EXTINF:-1 tvg-id="{tvg_id}" tvg-name="{name}" '
            f'tvg-logo="{logo}" group-title="{cat}",{name}\n'
            f"{url}\n"
        )

    # Series: serve individual episode entries from raw upstream M3U (so M3U-mode apps can browse episodes).
    # The raw M3U has one entry per episode; our generated M3U has one per series (wrong for M3U mode).
    raw_path = os.path.join(M3U_DIR, f"raw_playlist_{cache.item_id}.m3u")

    def _read_raw_series_episodes() -> list:
        """Extract series episode entries from raw upstream M3U, rewriting stream URLs to our proxy."""
        rows = []
        proxy_series_base = f"{base_url}/{slug}/series/{username}/{password}/"
        for e in _stream_m3u_file(raw_path):
            url = e["url"]
            if "/series/" not in url:
                continue
            # Extract {episode_id}.{ext} — the part after /series/{user}/{pass}/
            try:
                after = url.split("/series/", 1)[1]   # "user/pass/12345.mkv"
                id_ext = after.split("/", 2)[2]        # "12345.mkv"
            except (IndexError, ValueError):
                continue
            proxy_url = proxy_series_base + id_ext
            name = (e["tvg_name"] or e["display_name"]).strip()
            rows.append((e["tvg_id"], name, e["logo"] or "", e["group_title"] or "Series", proxy_url))
        return rows

    raw_episodes = []
    if os.path.exists(raw_path) and os.path.getsize(raw_path) > 0:
        raw_episodes = await asyncio.to_thread(_read_raw_series_episodes)

    if raw_episodes:
        for tvg_id, name, logo, group_title, url in raw_episodes:
            yield (
                f'#EXTINF:-1 tvg-id="{tvg_id}" tvg-name="{name}" '
                f'tvg-logo="{logo}" group-title="{group_title}",{name}\n'
                f"{url}\n"
            )
    else:
        # Fallback: series-level entries from catalog (one per series, .m3u8 URL)
        for sid, tvg_id, name, logo, cat in await asyncio.to_thread(_fetch_rows, "series"):
            url = f"{base_url}/{slug}/series/{username}/{password}/{sid}.m3u8"
            yield (
                f'#EXTINF:-1 tvg-id="{tvg_id}" tvg-name="{name}" '
                f'tvg-logo="{logo}" group-title="{cat}",{name}\n'
                f"{url}\n"
            )


@router.get("/{provider_slug}/get.php")
async def get_m3u_xtream(
    provider_slug: str,
    username: str = Query(...),
    password: str = Query(...),
    type: str = Query("m3u_plus"),
    output: str = Query("ts"),
    db: Session = Depends(get_db),
    item: Item = Depends(get_item_for_slug),
):
    if not verify_credentials(username, password, item):
        return Response("Unauthorized", status_code=401)
    base_url = _get_base_url()
    cache = await get_xtream_cache(db, item)
    db.close()
    return StreamingResponse(
        _m3u_generator(cache, base_url, username, password, provider_slug),
        media_type="application/x-mpegurl",
        headers={"Content-Disposition": 'attachment; filename="playlist.m3u"'},
    )


@router.get("/{provider_slug}/iptv/playlist.m3u")
async def get_m3u_simple(
    provider_slug: str,
    username: Optional[str] = Query(None),
    password: Optional[str] = Query(None),
    db: Session = Depends(get_db),
    item: Item = Depends(get_item_for_slug),
):
    proxy_user = item.proxy_username or "iptv"
    proxy_pass = item.proxy_password or "iptv"
    if username and password and not verify_credentials(username, password, item):
        return Response("Unauthorized", status_code=401)
    u = username or proxy_user
    p = password or proxy_pass
    base_url = _get_base_url()
    cache = await get_xtream_cache(db, item)
    db.close()
    return StreamingResponse(
        _m3u_generator(cache, base_url, u, p, provider_slug),
        media_type="application/x-mpegurl",
        headers={"Content-Disposition": 'attachment; filename="playlist.m3u"'},
    )


# ---------------------------------------------------------------------------
# EPG endpoint
# ---------------------------------------------------------------------------

@router.get("/{provider_slug}/xmltv.php")
async def xmltv_endpoint(
    provider_slug: str,
    username: str = Query(...),
    password: str = Query(...),
    item: Item = Depends(get_item_for_slug),
):
    if not verify_credentials(username, password, item):
        return _unauthorized()
    epg_path = os.path.join(config.M3U_DIR, f"epg_{item.id}.xml")
    if not os.path.exists(epg_path):
        raise HTTPException(status_code=404, detail="EPG not yet available for this provider. Trigger an M3U refresh first.")
    return FileResponse(epg_path, media_type="application/xml",
                        headers={"Cache-Control": "max-age=3600", "Access-Control-Allow-Origin": "*"})


# ---------------------------------------------------------------------------
# Per-channel shared upstream producer (ChannelHub)
#
# Instead of one upstream TCP connection per HTTP session, each active channel
# keeps exactly one upstream connection shared by all consumers.  New consumers
# are seeded from a ring buffer so they get data immediately (no startup gap).
# This prevents Apple TV's rapid-reconnect / probe pattern from disrupting the
# main streaming session.
# ---------------------------------------------------------------------------

_channel_hubs: dict[tuple[int, int], "_ChannelHub"] = {}
_channel_hubs_lock = threading.Lock()

_PROXY_HEADERS = {
    "User-Agent": config.PROXY_USER_AGENT,
    "Accept": "*/*",
    "Connection": "keep-alive",
}

# Sentinel pushed to consumer queues at a clean segment boundary.
# Consumer generator closes its HTTP response so the player reconnects cleanly,
# matching the behavior of a direct provider connection (provider closes TCP at
# each segment boundary; player reconnects; no PTS discontinuity mid-stream).
# Distinct from None (hub stopped/killed permanently).
_SEGMENT_END = object()


class _ChannelHub:
    """Manages one upstream HTTP connection per channel.

    A single producer thread reads from the provider and fans each chunk out to:
      - a ring buffer (catch-up for new consumers)
      - every attached consumer's dedicated queue

    Consumers attach/detach without affecting the upstream connection.
    The hub stops after HUB_IDLE_SECS with no consumers.
    """

    def __init__(self, key: tuple[int, int], source_url: str, channel_name: str):
        self._key          = key
        self.source_url    = source_url
        self.channel_name  = channel_name
        self._lock         = threading.Lock()
        self._ring: collections.deque = collections.deque(maxlen=config.HUB_RING_CHUNKS)
        self._consumers: dict[str, _queue.Queue] = {}
        self._drop_counts: dict[str, int] = {}  # consumer_id -> total dropped chunks/sentinels
        self._stop_event   = threading.Event()
        self._grace_seq    = 0   # incremented on attach; lets grace threads self-cancel
        self._http         = requests.Session()
        self._thread       = threading.Thread(
            target=self._run, daemon=True, name=f"hub-{key[1]}"
        )
        self._thread.start()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def attach(self, consumer_id: str) -> _queue.Queue:
        """Register a consumer and return its queue, pre-seeded from the ring buffer."""
        q: _queue.Queue = _queue.Queue(maxsize=config.HUB_CONSUMER_Q)
        with self._lock:
            self._grace_seq += 1          # cancel any pending idle-stop
            seed = list(self._ring)[-config.HUB_SEED_CHUNKS:]
            for chunk in seed:  # seed only recent chunks to avoid jump-back
                try:
                    q.put_nowait(chunk)
                except _queue.Full:
                    break
            seed_kb = sum(len(c) for c in seed) // 1024
            self._consumers[consumer_id] = q
        logger.debug(
            f"Hub attach: consumer '{consumer_id[:8]}' on '{self.channel_name}' "
            f"seed={len(seed)}chunks/{seed_kb}KB (total={len(self._consumers)})"
        )
        return q

    def detach(self, consumer_id: str):
        """Unregister a consumer.  Schedules hub shutdown if no consumers remain."""
        with self._lock:
            self._consumers.pop(consumer_id, None)
            self._drop_counts.pop(consumer_id, None)
            remaining = len(self._consumers)
            grace_seq = self._grace_seq
        logger.debug(f"Hub detach: consumer '{consumer_id[:8]}' on '{self.channel_name}' "
                     f"(remaining={remaining})")
        if remaining == 0:
            threading.Thread(
                target=self._idle_stop, args=(grace_seq,),
                daemon=True, name=f"hub-grace-{self._key[1]}"
            ).start()

    def interrupt_consumer(self, consumer_id: str):
        """Wake a blocked consumer immediately by injecting the DONE sentinel."""
        with self._lock:
            q = self._consumers.get(consumer_id)
        if q is not None:
            try:
                q.put_nowait(None)
            except _queue.Full:
                pass

    def _log_drop(self, consumer_id: str, kind: str):
        """A consumer's queue was full and a chunk/sentinel got dropped instead of delivered.
        Log it (rate-limited — the first drop, then every 50th) so a struggling consumer is
        visible in the logs instead of silently falling behind with no diagnostic trail."""
        count = self._drop_counts.get(consumer_id, 0) + 1
        self._drop_counts[consumer_id] = count
        if count == 1 or count % 50 == 0:
            logger.warning(
                f"Hub '{self.channel_name}': dropped {kind} for slow consumer "
                f"'{consumer_id[:8]}' (queue full, {count} total drops)"
            )

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    def _idle_stop(self, grace_seq: int):
        time.sleep(config.HUB_IDLE_SECS)
        with self._lock:
            if self._grace_seq != grace_seq or self._consumers:
                return   # a new consumer arrived; don't stop
        self._stop_event.set()
        self._http.close()
        with _channel_hubs_lock:
            if _channel_hubs.get(self._key) is self:
                del _channel_hubs[self._key]
        logger.info(f"Hub stopped (idle): '{self.channel_name}'")

    def _run(self):
        chunk_size   = config.HUB_CHUNK_KB * 1024
        max_retries  = config.STREAM_MAX_RETRIES
        retry_delay  = config.STREAM_RETRY_DELAY
        read_timeout = config.STREAM_READ_TIMEOUT
        attempt      = 0
        first        = True
        chunk_count  = 0
        seg_bytes    = 0
        obs = (
            stream_metrics.acquire(self._key[0], self.source_url, self.channel_name, "xtream")
            if config.STREAM_OBSERVE else None
        )
        upstream_connects = 0
        try:
            while not self._stop_event.is_set() and attempt <= max_retries:
                if attempt > 0:
                    logger.warning(
                        f"Hub reconnect {attempt}/{max_retries} for '{self.channel_name}' "
                        f"— waiting {retry_delay}s"
                    )
                    time.sleep(retry_delay)
                elif not first:
                    # Only sleep on tiny/empty segments to prevent spin loops.
                    # Normal segment closes (>1 MB) reconnect immediately to minimize gap.
                    if seg_bytes < 1024 * 1024:
                        time.sleep(1.0)
                first = False
                try:
                    resp = self._http.get(
                        self.source_url, headers=_PROXY_HEADERS,
                        stream=True, timeout=(config.STREAM_CONNECT_TIMEOUT, read_timeout),
                    )
                    resp.raise_for_status()
                except Exception as exc:
                    logger.warning(f"Hub upstream error for '{self.channel_name}': {exc}")
                    if (
                        isinstance(exc, requests.exceptions.HTTPError)
                        and getattr(exc.response, "status_code", None) == 458
                    ):
                        # 458 = provider still holds old connection; reset session to force new TCP handshake
                        self._http.close()
                        self._http = requests.Session()
                    attempt += 1
                    continue
                seg_bytes = 0
                upstream_connects += 1
                if obs:
                    obs.new_session("initial" if upstream_connects == 1 else "reconnect")
                try:
                    for chunk in resp.iter_content(chunk_size=chunk_size):
                        if self._stop_event.is_set():
                            return
                        if not chunk:
                            continue
                        if obs:
                            obs.feed(chunk)
                        seg_bytes += len(chunk)
                        chunk_count += 1
                        if chunk_count == 1:
                            logger.debug(
                                f"Hub first chunk: '{self.channel_name}' "
                                f"actual={len(chunk)//1024}KB requested={config.HUB_CHUNK_KB}KB"
                            )
                        with self._lock:
                            self._ring.append(chunk)
                            for consumer_id, q in list(self._consumers.items()):
                                try:
                                    q.put_nowait(chunk)
                                except _queue.Full:
                                    # slow consumer; they catch up via ring on re-attach
                                    self._log_drop(consumer_id, "chunk")
                    if seg_bytes >= config.STREAM_HEALTHY_SEGMENT_BYTES:
                        attempt = 0
                        logger.info(
                            f"Upstream closed '{self.channel_name}' after {seg_bytes} bytes — reconnecting"
                        )
                        # Signal consumers to close their HTTP responses so the player
                        # reconnects at a clean segment boundary (no PTS discontinuity).
                        # Clear the ring so reconnecting consumers don't replay old-segment data.
                        with self._lock:
                            self._ring.clear()
                            for consumer_id, q in list(self._consumers.items()):
                                try:
                                    q.put_nowait(_SEGMENT_END)
                                except _queue.Full:
                                    self._log_drop(consumer_id, "segment-end sentinel")
                    else:
                        logger.warning(
                            f"Upstream closed '{self.channel_name}' after {seg_bytes} bytes — reconnecting"
                        )
                except Exception as exc:
                    logger.warning(f"Hub read error for '{self.channel_name}': {exc}")
                    attempt += 1
                finally:
                    resp.close()
        finally:
            # Signal all consumers that the hub has stopped
            with self._lock:
                for consumer_id, q in list(self._consumers.items()):
                    try:
                        q.put_nowait(None)
                    except _queue.Full:
                        self._log_drop(consumer_id, "hub-stopped sentinel")
            if obs:
                stream_metrics.release(obs)
            logger.info(f"Hub producer exited: '{self.channel_name}'")


def _get_or_create_hub(item_id: int, stream_id: int, source_url: str, channel_name: str) -> _ChannelHub:
    key = (item_id, stream_id)
    with _channel_hubs_lock:
        hub = _channel_hubs.get(key)
        if hub is not None and not hub._stop_event.is_set():
            return hub
        if config.HLS_MAX_BANDWIDTH_KBPS:
            resolved = resolve_hls_variant(source_url, requests.Session(), config.HLS_MAX_BANDWIDTH_KBPS)
            if resolved != source_url:
                logger.debug(f"HLS resolved for hub '{channel_name}': {source_url} → {resolved}")
            else:
                logger.debug(f"HLS resolution: no variant change for '{channel_name}'")
            source_url = resolved
        else:
            logger.debug(f"HLS resolution: disabled (HLS_MAX_BANDWIDTH_KBPS=0) for '{channel_name}'")
        hub = _ChannelHub(key, source_url, channel_name)
        _channel_hubs[key] = hub
        logger.info(f"Hub created: '{channel_name}' (item={item_id}, stream={stream_id})")
        return hub


# ---------------------------------------------------------------------------
# Stream proxy endpoints
# ---------------------------------------------------------------------------

def _register_session(session_id: str, channel_name: str, client_ip: str, user_agent: str, item_id,
                      title_open: bool = False):
    """Eagerly register a session in _active_streams before the generator starts.

    title_open is for a movie or episode, whose session lasts until its connection closes."""
    with _active_streams_lock:
        _active_streams[session_id] = {
            "session_id": session_id,
            "channel": channel_name,
            "channel_name": channel_name,
            "item_id": item_id,
            "client_ip": client_ip,
            "user_agent": user_agent,
            "started_at": time.time(),
            "last_chunk_at": time.time(),
            "bytes_sent": 0,
            "killed": False,
            "title_open": title_open,
        }


def _stream_live_direct(source_url: str, channel_name: str, client_ip: str,
                        user_agent: str, session_id: str, max_sessions: int,
                        item_id: int | None = None, stream_id: int | None = None):
    """Generator that proxies a live stream via the per-channel _ChannelHub.

    The hub maintains one upstream TCP connection per channel and fans chunks
    out to every attached consumer.  New consumers are seeded from the ring
    buffer so they receive data immediately without waiting for the next
    upstream chunk.  Session must be registered in _active_streams before
    this generator is iterated.
    """
    read_timeout = config.STREAM_READ_TIMEOUT
    prebuffer_bytes = config.XTREAM_PREBUFFER_KB * 1024
    hub = _get_or_create_hub(item_id or 0, stream_id or 0, source_url, channel_name)
    consumer_q = hub.attach(session_id)

    logger.debug(
        f"Live stream start: '{channel_name}' session={session_id[:8]} "
        f"prebuffer={config.XTREAM_PREBUFFER_KB}KB ring={config.HUB_RING_CHUNKS}chunks "
        f"consumer_q={config.HUB_CONSUMER_Q}chunks"
    )

    # Store the consumer queue so kill_stream / auto_replace can wake a
    # blocked consumer_q.get() immediately via interrupt_consumer().
    with _active_streams_lock:
        if session_id in _active_streams:
            _active_streams[session_id]["consumer_q"] = consumer_q

    bytes_sent = 0
    prebuf: list[bytes] = []
    prebuf_size = 0
    prebuffering = prebuffer_bytes > 0
    try:
        while True:
            try:
                chunk = consumer_q.get(timeout=read_timeout + 5)
            except _queue.Empty:
                logger.warning(f"Consumer timeout waiting for '{channel_name}'")
                break
            if chunk is None:   # hub stopped or interrupt_consumer() called
                break
            if chunk is _SEGMENT_END:  # clean segment boundary — close response, player reconnects
                logger.debug(f"Segment boundary: '{channel_name}' closing for player reconnect")
                if prebuf:
                    for c in prebuf:
                        yield c
                break
            s = _active_streams.get(session_id)
            if s and s.get("killed"):
                logger.info(f"Live stream {session_id} ('{channel_name}') killed by admin")
                break
            if prebuffering:
                prebuf.append(chunk)
                prebuf_size += len(chunk)
                if prebuf_size >= prebuffer_bytes:
                    logger.debug(
                        f"Xtream prebuffer filled ({prebuf_size // 1024}KB), "
                        f"starting delivery for '{channel_name}'"
                    )
                    for c in prebuf:
                        bytes_sent += len(c)
                        yield c
                    prebuf = []
                    prebuffering = False
            else:
                bytes_sent += len(chunk)
                if s:
                    s["bytes_sent"] = bytes_sent
                    s["last_chunk_at"] = time.time()
                yield chunk
    except GeneratorExit:
        if prebuf:
            for c in prebuf:
                yield c
    finally:
        hub.detach(session_id)
        logger.debug(f"Live stream ended: '{channel_name}', {bytes_sent} bytes sent")
        with _active_streams_lock:
            _active_streams.pop(session_id, None)


async def _engine_live_response(item: Item, entry, client_ip: str, request: Request, db: Session):
    pool = await provider_pool.accounts(db, item)
    db.close()
    return await provider_pool.play_live(
        pool, entry.url, client_ip,
        home_id=pool[0].id,
        home_limit=pool[0].limit,
        label=entry.name,
        user_agent=request.headers.get("user-agent", "unknown"),
        channel=entry.name,
        channel_name=entry.name,
        source="xtream",
        busy_status=429,
    )


# ---------------------------------------------------------------------------
# Root-level stream routes (no provider slug) — credential/stream-ID routing
# Must be defined BEFORE the slug routes so FastAPI doesn't swallow them as
# /{provider_slug}/live/... with provider_slug="live".
# ---------------------------------------------------------------------------

@router.get("/live/{username}/{password}/{stream_id_ext:path}")
async def proxy_live_root(
    username: str,
    password: str,
    stream_id_ext: str,
    request: Request,
    db: Session = Depends(get_db),
):
    stream_id_str = stream_id_ext.split(".")[0]
    try:
        stream_id = int(stream_id_str)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid stream ID")

    item = _get_item_by_stream_id(stream_id, db)
    if not item or not verify_credentials(username, password, item):
        raise HTTPException(status_code=401, detail="Unauthorized")

    client_ip = request.client.host if request.client else "unknown"
    if is_ip_blocked(client_ip):
        raise HTTPException(status_code=429, detail="Stream was terminated — reconnect blocked briefly")

    cache = await get_xtream_cache(db, item)
    entry = cache.live_stream_map.get(stream_id)
    if not entry:
        raise HTTPException(status_code=404, detail=f"Live stream {stream_id} not found")

    max_sessions = int(item.max_sessions) if item.max_sessions is not None else 1
    if config.STREAM_ENGINE == "engine" and not _is_hls_url(entry.url):
        return await _engine_live_response(item, entry, client_ip, request, db)

    session_id = str(uuid.uuid4())
    admitted, active_count = try_admit_session(client_ip, entry.name, item.id, max_sessions, session_id)
    if not admitted:
        raise HTTPException(status_code=429,
                            detail=f"Session limit reached ({active_count}/{max_sessions} active streams)")

    user_agent = request.headers.get("user-agent", "unknown")
    _register_session(session_id, entry.name, client_ip, user_agent, item.id)
    logger.debug(f"proxy_live_root [{item.name}]: '{entry.name}' → {entry.url}")
    db.close()
    return StreamingResponse(
        _stream_live_direct(entry.url, entry.name, client_ip,
                            user_agent, session_id, max_sessions,
                            item_id=item.id, stream_id=stream_id),
        media_type="video/mp2t",
        headers={"Cache-Control": "no-cache"},
    )


@router.get("/movie/{username}/{password}/{stream_id_ext:path}")
async def proxy_vod_root(
    username: str,
    password: str,
    stream_id_ext: str,
    request: Request,
    db: Session = Depends(get_db),
):
    stream_id_str = stream_id_ext.split(".")[0]
    try:
        stream_id = int(stream_id_str)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid stream ID")

    item = _get_item_by_stream_id(stream_id, db)
    if not item or not verify_credentials(username, password, item):
        raise HTTPException(status_code=401, detail="Unauthorized")

    client_ip = request.client.host if request.client else "unknown"
    if is_ip_blocked(client_ip):
        raise HTTPException(status_code=429,
                            detail="Stream was terminated — reconnect blocked briefly",
                            headers={"Retry-After": str(KILL_BLOCK_SECONDS)})

    return await play_movie(stream_id, request, db, item)


@router.get("/series/{username}/{password}/{stream_id_ext:path}")
async def proxy_series_root(
    username: str,
    password: str,
    stream_id_ext: str,
    request: Request,
    db: Session = Depends(get_db),
):
    parts = stream_id_ext.split(".")
    stream_id_str = parts[0]
    ext = parts[-1] if len(parts) > 1 else ""
    try:
        stream_id = int(stream_id_str)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid stream ID")

    item = _get_item_by_stream_id(stream_id, db)
    if not item or not verify_credentials(username, password, item):
        raise HTTPException(status_code=401, detail="Unauthorized")

    client_ip = request.client.host if request.client else "unknown"
    if is_ip_blocked(client_ip):
        raise HTTPException(status_code=429,
                            detail="Stream was terminated — reconnect blocked briefly",
                            headers={"Retry-After": str(KILL_BLOCK_SECONDS)})

    if ext == "m3u8":
        cache = await get_xtream_cache(db, item)
        row = await asyncio.to_thread(_catalog_lookup, cache.db_path, stream_id)
        if not row or row["stream_type"] != "series":
            return JSONResponse({"error": f"Series {stream_id} not found"}, status_code=404)
        series_info = await asyncio.to_thread(_fetch_series_info_from_row, row, db)
        base_url = _get_base_url()
        m3u_lines = ["#EXTM3U"]
        for season_num, episodes in series_info.get("episodes", {}).items():
            for ep in episodes:
                local_ep_id = ep["id"]
                ep_ext = ep.get("container_extension", "mp4")
                title = ep.get("title") or f"S{ep.get('season', season_num)}E{ep.get('episode_num', '')}"
                url = f"{base_url}/series/{username}/{password}/{local_ep_id}.{ep_ext}"
                m3u_lines.append(f'#EXTINF:-1 tvg-name="{title}",{title}')
                m3u_lines.append(url)
        return Response("\n".join(m3u_lines) + "\n", media_type="application/vnd.apple.mpegurl")

    return await play_episode(stream_id, _episode_address(stream_id, ext, item), request, db, item)


@router.get("/{provider_slug}/live/{username}/{password}/{stream_id_ext:path}")
async def proxy_live(
    provider_slug: str,
    username: str,
    password: str,
    stream_id_ext: str,
    request: Request,
    db: Session = Depends(get_db),
    item: Item = Depends(get_item_for_slug),
):
    if not verify_credentials(username, password, item):
        raise HTTPException(status_code=401, detail="Unauthorized")

    stream_id_str = stream_id_ext.split(".")[0]
    try:
        stream_id = int(stream_id_str)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid stream ID")

    cache = await get_xtream_cache(db, item)
    entry = cache.live_stream_map.get(stream_id)
    if not entry:
        logger.warning(f"proxy_live [{item.name}]: stream_id {stream_id} not in cache "
                       f"(cache has {len(cache.live_streams)} live streams)")
        raise HTTPException(status_code=404, detail=f"Live stream {stream_id} not found")

    client_ip = request.client.host if request.client else "unknown"
    if is_ip_blocked(client_ip):
        raise HTTPException(status_code=429, detail="Stream was terminated — reconnect blocked briefly")

    max_sessions = int(item.max_sessions) if item.max_sessions is not None else 1
    if config.STREAM_ENGINE == "engine" and not _is_hls_url(entry.url):
        return await _engine_live_response(item, entry, client_ip, request, db)

    session_id = str(uuid.uuid4())
    admitted, active_count = try_admit_session(client_ip, entry.name, item.id, max_sessions, session_id)
    if not admitted:
        raise HTTPException(status_code=429,
                            detail=f"Session limit reached ({active_count}/{max_sessions} active streams)")

    user_agent = request.headers.get("user-agent", "unknown")
    _register_session(session_id, entry.name, client_ip, user_agent, item.id)
    logger.debug(f"proxy_live [{item.name}]: '{entry.name}' → direct stream from {entry.url}")
    db.close()
    return StreamingResponse(
        _stream_live_direct(entry.url, entry.name, client_ip,
                            user_agent, session_id, max_sessions,
                            item_id=item.id, stream_id=stream_id),
        media_type="video/mp2t",
        headers={"Cache-Control": "no-cache"},
    )


class _FiniteResponse(StreamingResponse):
    """Frees the provider connection when the response ends, however it ends.

    Starlette never closes the body generator itself. A player that leaves with a full buffer,
    or before the first byte, would hold the connection until the garbage collector ran.
    """

    def __init__(self, chunks, release, **kwargs):
        super().__init__(chunks, **kwargs)
        self._chunks, self._release = chunks, release

    async def __call__(self, scope, receive, send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            # Starlette waits for the worker thread before it gets here, so the generator is idle.
            try:
                self._chunks.close()
            finally:
                self._release()


class _AccountRefused(JSONResponse):
    """The title didn't start because the provider refuses this account. Another one may play it."""


async def _proxy_finite_stream(source_url: str, request: Request, media_type: str, stream_label: str = "VOD",
                                item_id: int = 0, session_id: str | None = None):
    """Proxy a finite stream (VOD/series) with Range support for seeking, bounded retry
    on connect failure, and Range-based resume on a mid-transfer drop.

    `session_id` should be the id already reserved by `try_admit_session` at the caller's
    max_sessions check, so the placeholder slot it registered gets filled in (not
    double-counted) once the stream actually starts. Falls back to minting a fresh one for
    any caller that didn't go through that admission path."""
    if session_id is None:
        session_id = str(uuid.uuid4())
    chunk_size = config.STREAM_CHUNK_KB * 1024
    max_retries = config.STREAM_MAX_RETRIES
    retry_delay = config.STREAM_RETRY_DELAY
    session = get_provider_session(item_id)

    client_range = request.headers.get("range") or "bytes=0-"
    range_match = re.match(r"bytes=(\d+)-", client_range)
    range_start = int(range_match.group(1)) if range_match else 0

    def _connect(range_value: str):
        headers = {
            "User-Agent": config.PROXY_USER_AGENT,
            "Accept": "*/*",
            "Range": range_value,
        }
        resp = session.get(
            source_url, headers=headers, stream=True,
            timeout=(config.STREAM_CONNECT_TIMEOUT, config.STREAM_READ_TIMEOUT),
            allow_redirects=True,
        )
        resp.raise_for_status()
        return resp

    attempt = 0
    resp = None
    last_exc: Exception | None = None
    while resp is None and attempt <= max_retries:
        if attempt > 0:
            logger.warning(
                f"{stream_label}: connect attempt {attempt}/{max_retries} for {source_url} "
                f"failed ({last_exc}); retrying in {retry_delay}s"
            )
            await asyncio.sleep(retry_delay)
        try:
            resp = await asyncio.to_thread(_connect, client_range)
        except Exception as exc:
            last_exc = exc
            attempt += 1
            status = getattr(getattr(exc, "response", None), "status_code", None) or 0
            if 400 <= status < 500 and await asyncio.to_thread(account_health.stream_refused, item_id, source_url):
                with _active_streams_lock:
                    _active_streams.pop(session_id, None)
                return _AccountRefused({"error": account_health.explain(item_id)}, status_code=502)

    if resp is None:
        # Connect never succeeded — release the slot try_admit_session reserved for this
        # session_id immediately rather than leaving a phantom entry for other clients'
        # max_sessions checks to wait out until the stale-session purge catches it.
        with _active_streams_lock:
            _active_streams.pop(session_id, None)
        if isinstance(last_exc, requests.exceptions.HTTPError):
            upstream_status = last_exc.response.status_code if last_exc.response is not None else 0
            reason = last_exc.response.reason if last_exc.response is not None else "unknown"
            body_preview = ""
            if last_exc.response is not None:
                try:
                    body_preview = last_exc.response.text[:200]
                except Exception:
                    pass
            logger.warning(
                f"Upstream {upstream_status} for {source_url} after {max_retries} retries: "
                f"{reason} | body: {body_preview!r}"
            )
            return JSONResponse(
                {"error": f"Upstream error {upstream_status}: {reason}"},
                status_code=502,
            )
        logger.warning(f"Upstream connection failed for {source_url} after {max_retries} retries: {last_exc}")
        return JSONResponse({"error": f"Upstream connection failed: {redact(last_exc)}"}, status_code=502)

    forward_headers = {
        "Cache-Control": "no-cache",
        "Accept-Ranges": "bytes",
    }
    for hdr in ("Content-Range", "Content-Type"):
        val = resp.headers.get(hdr)
        if val:
            forward_headers[hdr] = val

    client_ip = request.client.host if request.client else "unknown"
    user_agent = request.headers.get("user-agent", "unknown")
    _register_session(session_id, stream_label, client_ip, user_agent, item_id, title_open=True)
    provider_pool.title_opened(session_id, item_id, client_ip, stream_label)
    status_code = resp.status_code
    first_resp = resp

    def generate():
        bytes_sent = 0
        attempt = 0
        current_resp = first_resp
        try:
            while True:
                try:
                    for chunk in current_resp.iter_content(chunk_size=chunk_size):
                        if not chunk:
                            continue
                        if _active_streams.get(session_id, {}).get("killed"):
                            logger.info(f"Stream {session_id} ({stream_label}) terminated by admin")
                            return
                        bytes_sent += len(chunk)
                        s = _active_streams.get(session_id)
                        if s:
                            s["bytes_sent"] = bytes_sent
                            s["last_chunk_at"] = time.time()
                        yield chunk
                    return  # upstream finished cleanly
                except GeneratorExit:
                    raise
                except Exception as exc:
                    attempt += 1
                    logger.error(
                        f"Stream error mid-transfer for {source_url} after {bytes_sent} bytes "
                        f"(attempt {attempt}/{max_retries}): {exc}"
                    )
                    current_resp.close()
                    if attempt > max_retries:
                        return
                    time.sleep(retry_delay)
                    try:
                        current_resp = _connect(f"bytes={range_start + bytes_sent}-")
                    except Exception as reconnect_exc:
                        logger.error(
                            f"Reconnect failed for {stream_label} after {bytes_sent} bytes: {reconnect_exc}"
                        )
                        return
        finally:
            with _active_streams_lock:
                _active_streams.pop(session_id, None)
            current_resp.close()
            provider_pool.title_closed(session_id)

    def release():
        # Covers a generator that never started, which has no cleanup of its own to run.
        with _active_streams_lock:
            _active_streams.pop(session_id, None)
        first_resp.close()
        provider_pool.title_closed(session_id)

    return _FiniteResponse(
        generate(),
        release,
        status_code=status_code,
        media_type=media_type,
        headers=forward_headers,
    )


async def _play_title(title: str, url: str, request: Request, db: Session, home: Item, one_screen: bool):
    """Play a movie or episode on the first free account that has it."""
    client_ip = request.client.host if request.client else "unknown"
    pool = await provider_pool.accounts(db, home)
    db.close()
    tried = set()
    refusal = None
    while True:
        session_id = str(uuid.uuid4())
        # Nothing may await from here until the session is admitted, or two viewers could get one connection.
        try:
            choice = provider_pool.choose(pool, url, client_ip, title=title, one_screen=one_screen)
        except provider_pool.AllBusy:
            choice, admitted = None, False
        else:
            account = choice.account if choice else pool[0]
            if account.id in tried:
                return refusal
            # An address the pool doesn't know still counts against its own provider. The TV app makes
            # room there too, as it always has.
            engine_limit = choice.engine_limit if choice else account.limit
            room = registry.make_room(account.id, client_ip, engine_limit) if choice or one_screen else True
            admitted = room and try_admit_session(client_ip, title, account.id, account.limit, session_id)[0]
        if not admitted:
            raise HTTPException(
                status_code=429, detail="All provider connections in use", headers={"Retry-After": "30"},
            )
        tried.add(account.id)
        await asyncio.to_thread(registry.wait_released, account.id)
        result = await _proxy_finite_stream(
            choice.url if choice else url, request, "video/mp4",
            stream_label=title, item_id=account.id, session_id=session_id,
        )
        if not isinstance(result, _AccountRefused):
            return result
        refusal = result


async def play_movie(stream_id: int, request: Request, db: Session, item: Item, one_screen: bool = False):
    """Stream one catalog movie. Shared by both Xtream addresses and the TV app, which is one screen."""
    cache = await get_xtream_cache(db, item)
    row = await asyncio.to_thread(_catalog_lookup, cache.db_path, stream_id)
    if not row or row["stream_type"] != "movie":
        raise HTTPException(status_code=404, detail=f"VOD stream {stream_id} not found")

    home = db.query(Item).filter(Item.id == row["item_id"]).first() or item

    with _vod_url_cache_lock:
        resolved_url = _vod_url_cache.get(stream_id)

    if resolved_url is None:
        resolved_url = await asyncio.to_thread(
            _fetch_vod_url, stream_id, row["tvg_id"], row["item_id"], db
        ) or row["url"]

    result = await _play_title(f"VOD:{stream_id}", resolved_url, request, db, home, one_screen)

    if isinstance(result, JSONResponse) and result.status_code == 502:
        with _vod_url_cache_lock:
            _vod_url_cache.pop(stream_id, None)

    return result


def episode_url(stream_id: str) -> Optional[str]:
    """The provider's address for an episode, once _fetch_series_info_from_row has seen its series."""
    with _episode_cache_lock:
        return _episode_cache.get(int(stream_id))


async def play_episode(stream_id: int, upstream_url: str, request: Request, db: Session, item: Item,
                       one_screen: bool = False):
    """Stream one episode. Shared by both Xtream addresses and the TV app, which is one screen."""
    return await _play_title(f"Series:{stream_id}", upstream_url, request, db, item, one_screen)


def _episode_address(stream_id: int, ext: str, item: Item) -> str:
    """The provider's address for an episode, worked out from its number when it isn't known yet."""
    with _episode_cache_lock:
        known = _episode_cache.get(stream_id)
    if known:
        return known
    # _episode_id(item_id, upstream_ep_id) = item_id * 1_000_000_000 + upstream_ep_id. Any other
    # number is the provider's own, from an entry in its playlist.
    if stream_id // 1_000_000_000 == item.id and stream_id % 1_000_000_000 > 0:
        number = stream_id % 1_000_000_000
    else:
        number = stream_id
    url = f"{item.server_url.rstrip('/')}/series/{item.username}/{item.user_pass}/{number}.{ext or 'mp4'}"
    logger.info(f"Series episode {stream_id}: address worked out from its number")
    with _episode_cache_lock:
        _episode_cache[stream_id] = url
    return url


@router.get("/{provider_slug}/movie/{username}/{password}/{stream_id_ext:path}")
async def proxy_vod(
    provider_slug: str,
    username: str,
    password: str,
    stream_id_ext: str,
    request: Request,
    db: Session = Depends(get_db),
    item: Item = Depends(get_item_for_slug),
):
    if not verify_credentials(username, password, item):
        raise HTTPException(status_code=401, detail="Unauthorized")

    stream_id_str = stream_id_ext.split(".")[0]
    try:
        stream_id = int(stream_id_str)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid stream ID")

    client_ip = request.client.host if request.client else "unknown"
    if is_ip_blocked(client_ip):
        raise HTTPException(
            status_code=429,
            detail="Stream was terminated — reconnect blocked briefly",
            headers={"Retry-After": str(KILL_BLOCK_SECONDS)},
        )

    return await play_movie(stream_id, request, db, item)


@router.get("/{provider_slug}/series/{username}/{password}/{stream_id_ext:path}")
async def proxy_series(
    provider_slug: str,
    username: str,
    password: str,
    stream_id_ext: str,
    request: Request,
    db: Session = Depends(get_db),
    item: Item = Depends(get_item_for_slug),
):
    if not verify_credentials(username, password, item):
        raise HTTPException(status_code=401, detail="Unauthorized")

    parts = stream_id_ext.split(".")
    stream_id_str = parts[0]
    ext = parts[-1] if len(parts) > 1 else ""
    try:
        stream_id = int(stream_id_str)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid stream ID")

    client_ip = request.client.host if request.client else "unknown"
    if is_ip_blocked(client_ip):
        raise HTTPException(
            status_code=429,
            detail="Stream was terminated — reconnect blocked briefly",
            headers={"Retry-After": str(KILL_BLOCK_SECONDS)},
        )

    if ext == "m3u8":
        # M3U-mode app requesting series playlist — generate episode M3U and populate cache
        cache = await get_xtream_cache(db, item)
        row = await asyncio.to_thread(_catalog_lookup, cache.db_path, stream_id)
        if not row or row["stream_type"] != "series":
            return JSONResponse({"error": f"Series {stream_id} not found"}, status_code=404)

        series_info = await asyncio.to_thread(_fetch_series_info_from_row, row, db)
        base_url = _get_base_url()
        m3u_lines = ["#EXTM3U"]
        for season_num, episodes in series_info.get("episodes", {}).items():
            for ep in episodes:
                local_ep_id = ep["id"]  # str(local_id) — _episode_cache already populated
                ep_ext = ep.get("container_extension", "mp4")
                title = ep.get("title") or f"S{ep.get('season', season_num)}E{ep.get('episode_num', '')}"
                url = f"{base_url}/{provider_slug}/series/{username}/{password}/{local_ep_id}.{ep_ext}"
                m3u_lines.append(f'#EXTINF:-1 tvg-name="{title}",{title}')
                m3u_lines.append(url)
        return Response("\n".join(m3u_lines) + "\n", media_type="application/vnd.apple.mpegurl")

    # Episode playback
    return await play_episode(stream_id, _episode_address(stream_id, ext, item), request, db, item)


# ---------------------------------------------------------------------------
# Root-level API routes — credential-based provider lookup (no slug needed)
# Apps that strip the slug from the server URL hit these.
# ---------------------------------------------------------------------------

def _resolve_item_for_api(username: str, password: str, vod_id, series_id, db: Session):
    """
    For player_api.php actions that include a stream ID, route by stream ID namespace.
    This handles providers that share proxy credentials — the namespaced ID encodes item_id.
    Fall back to credential lookup for list actions (no stream ID).
    """
    for sid_str in (series_id, vod_id):
        if sid_str:
            try:
                item = _get_item_by_stream_id(int(sid_str), db)
                if item and verify_credentials(username, password, item):
                    return item
            except (ValueError, TypeError):
                pass
    return _get_item_by_credentials(username, password, db)


@router.get("/player_api.php")
async def player_api_root(
    username: str = Query(...),
    password: str = Query(...),
    action: Optional[str] = Query(None),
    vod_id: Optional[str] = Query(None),
    series_id: Optional[str] = Query(None),
    db: Session = Depends(get_db),
):
    item = _resolve_item_for_api(username, password, vod_id, series_id, db)
    if not item:
        return _unauthorized()
    return await _handle_player_api(username, password, action, vod_id, series_id, db, item)


@router.post("/player_api.php")
async def player_api_root_post(
    username: str = Form(...),
    password: str = Form(...),
    action: Optional[str] = Form(None),
    vod_id: Optional[str] = Form(None),
    series_id: Optional[str] = Form(None),
    db: Session = Depends(get_db),
):
    item = _resolve_item_for_api(username, password, vod_id, series_id, db)
    if not item:
        return _unauthorized()
    return await _handle_player_api(username, password, action, vod_id, series_id, db, item)


@router.get("/get.php")
async def get_m3u_root(
    username: str = Query(...),
    password: str = Query(...),
    type: str = Query("m3u_plus"),
    output: str = Query("ts"),
    db: Session = Depends(get_db),
):
    item = _get_item_by_credentials(username, password, db)
    if not item:
        return Response("Unauthorized", status_code=401)
    base_url = _get_base_url()
    cache = await get_xtream_cache(db, item)
    slug = item.slug or str(item.id)
    db.close()
    return StreamingResponse(
        _m3u_generator(cache, base_url, username, password, slug),
        media_type="application/x-mpegurl",
        headers={"Content-Disposition": 'attachment; filename="playlist.m3u"'},
    )


@router.get("/xmltv.php")
async def xmltv_root(
    username: str = Query(...),
    password: str = Query(...),
    db: Session = Depends(get_db),
):
    item = _get_item_by_credentials(username, password, db)
    if not item:
        return Response("Unauthorized", status_code=401)
    epg_path = os.path.join(config.M3U_DIR, f"epg_{item.id}.xml")
    if not os.path.exists(epg_path):
        return Response("EPG not available", status_code=404)
    return FileResponse(epg_path, media_type="application/xml")


@router.get("/iptv/playlist.m3u")
async def playlist_root(
    username: Optional[str] = Query(None),
    password: Optional[str] = Query(None),
    db: Session = Depends(get_db),
):
    if not username or not password:
        items = db.query(Item).all()
        if len(items) == 1:
            item = items[0]
        else:
            return JSONResponse({"error": "Username and password required for multi-provider setup"}, status_code=401)
    else:
        item = _get_item_by_credentials(username, password, db)
        if not item:
            return Response("Unauthorized", status_code=401)
    proxy_user = item.proxy_username or "iptv"
    proxy_pass = item.proxy_password or "iptv"
    base_url = _get_base_url()
    cache = await get_xtream_cache(db, item)
    slug = item.slug or str(item.id)
    db.close()
    return StreamingResponse(
        _m3u_generator(cache, base_url, proxy_user, proxy_pass, slug),
        media_type="application/x-mpegurl",
        headers={"Content-Disposition": 'attachment; filename="playlist.m3u"'},
    )
