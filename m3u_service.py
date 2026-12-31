"""
m3u_service.py — M3U fetch, filter, and scheduler logic.
Contains no HTTP route handlers; imported by routes.py and main.py.
"""
import json
import logging
import os
import re
import fnmatch
import threading
import time
import unicodedata
import urllib.parse
import hashlib

import requests

import apart
import config
from models import Item, SessionLocal, get_app_config
from redact import redact
from services import write_count_to_cache

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# ID generation helpers (copied from xtream_server_routes.py)
# ---------------------------------------------------------------------------

def _make_id(item_id: int, tvg_id_str: str, type_offset: int) -> int:
    base = item_id * 100_000_000 + type_offset
    try:
        return base + int(tvg_id_str)
    except (ValueError, TypeError):
        return base + (int(hashlib.md5(tvg_id_str.encode()).hexdigest(), 16) % 9_000_000)


def _vod_id(item_id: int, tvg_id: str) -> int:
    return _make_id(item_id, tvg_id, 10_000_000)


# ---------------------------------------------------------------------------
# M3U fetch
# ---------------------------------------------------------------------------

_EMPTY_TRIES = 3
_EMPTY_PAUSE = 5        # seconds
_KIND = re.compile(r"^https?://[^/]+/(movie|series)/")


def _get_list(url: str, headers: dict) -> list:
    """One of the provider's lists. Providers sometimes answer with an empty list or an error
    message in place of a full list, so ask again before believing it."""
    for attempt in range(_EMPTY_TRIES):
        if attempt:
            time.sleep(_EMPTY_PAUSE)
        found = requests.get(url, headers=headers, timeout=120).json()
        if isinstance(found, list) and found:
            return found
    return []


def _by_kind(lines) -> dict[str, list[str]]:
    """The entries of a playlist: live, movie and series."""
    kinds, entry = {"live": [], "movie": [], "series": []}, []
    for line in lines:
        line = line.rstrip("\r\n")
        if line.startswith("#EXTINF"):
            entry = [line]
        elif entry and line.startswith("#"):
            entry.append(line)
        elif entry and line:
            match = _KIND.match(line)
            kinds[match.group(1) if match else "live"].append("\n".join([*entry, line, ""]))
            entry = []
    return kinds


def _keep_missing(content: str, saved_path: str, name: str) -> str:
    """The new playlist, plus the saved channels, movies or series when the new one has none.
    One bad answer from the provider must not wipe a list that Plex, Jellyfin and the TVs use."""
    try:
        with open(saved_path, encoding="utf-8", errors="replace") as f:
            saved = _by_kind(f)
    except FileNotFoundError:
        return content
    fresh = _by_kind(content.splitlines())
    for kind, entries in saved.items():
        if entries and not fresh[kind]:
            logger.warning(f"M3U fetch [{name}]: the provider sent no {kind} list, keeping {len(entries)} saved entries")
            content = content.rstrip("\n") + "\n" + "".join(entries)
    return content


def do_fetch_m3u(item_id: int, db, on_step=lambda step, **counts: None) -> tuple:
    """Fetch and save the full M3U for item_id. Returns (success, message, total_lines).
    on_step hears which part starts, and how many entries the finished parts have."""
    item = db.query(Item).filter(Item.id == item_id).first()
    if not item:
        return False, f"Item {item_id} not found", 0

    # If another provider points to the same server URL and has a recent M3U,
    # reuse that data (substituting this item's credentials in stream URLs) to
    # avoid re-fetching tens of thousands of records from the same source.
    refresh_secs = (item.m3u_refresh_hours or 24) * 3600
    peers = db.query(Item).filter(Item.server_url == item.server_url, Item.id != item_id).all()
    for peer in peers:
        peer_m3u = os.path.join(config.M3U_DIR, f"xtream_playlist_{peer.id}.m3u")
        if not os.path.exists(peer_m3u):
            continue
        age = time.time() - os.path.getmtime(peer_m3u)
        if age >= refresh_secs:
            continue
        # Reuse: swap credentials in stream URLs, copy EPG
        with open(peer_m3u, 'r', encoding='utf-8') as f:
            content = f.read()
        old_seg = f'/{peer.username}/{peer.user_pass}/'
        new_seg = f'/{item.username}/{item.user_pass}/'
        content = content.replace(old_seg, new_seg)
        m3u_path = os.path.join(config.M3U_DIR, f"xtream_playlist_{item_id}.m3u")
        content = _keep_missing(content, m3u_path, item.name)
        tmp = m3u_path + ".tmp"
        with open(tmp, 'w', encoding='utf-8') as f:
            f.write(content)
        os.replace(tmp, m3u_path)
        num_records = content.count('#EXTINF')
        write_count_to_cache(config.M3U_DIR, str(item_id), "m3u_count", num_records, m3u_path)
        # Reuse peer's raw M3U (episode-level) for M3U-mode clients
        peer_raw = os.path.join(config.M3U_DIR, f"raw_playlist_{peer.id}.m3u")
        raw_path = os.path.join(config.M3U_DIR, f"raw_playlist_{item_id}.m3u")
        if os.path.exists(peer_raw):
            with open(peer_raw, 'r', encoding='utf-8') as rf:
                raw_content = rf.read()
            raw_content = raw_content.replace(old_seg, new_seg)
            raw_tmp = raw_path + ".tmp"
            with open(raw_tmp, 'w', encoding='utf-8') as rf:
                rf.write(raw_content)
            os.replace(raw_tmp, raw_path)
        peer_epg = os.path.join(config.M3U_DIR, f"epg_{peer.id}.xml")
        dest_epg = os.path.join(config.M3U_DIR, f"epg_{item_id}.xml")
        if os.path.exists(peer_epg):
            import shutil
            shutil.copy2(peer_epg, dest_epg)
            peer_cache_path = os.path.join(config.M3U_DIR, f"counts_{peer.id}.json")
            try:
                import json as _json
                with open(peer_cache_path) as _f:
                    peer_cache = _json.load(_f)
                write_count_to_cache(config.M3U_DIR, str(item_id), "epg_count", peer_cache.get("epg_count", 0), dest_epg)
            except Exception:
                pass
        total_lines = len(content.splitlines())
        logger.warning(f"M3U fetch [{item.name}]: reused data from '{peer.name}' (age {age/3600:.1f}h, {num_records} records)")
        return True, f"Reused recent data from '{peer.name}' ({age/3600:.1f}h old)", total_lines

    headers = {
        "User-Agent": config.PROXY_USER_AGENT,
        "Accept": "application/json, text/plain, */*",
        "Referer": item.server_url.rstrip('/'),
        "Accept-Encoding": "gzip, deflate",
        "Connection": "keep-alive",
    }

    base_url = f"{item.server_url.rstrip('/')}/player_api.php"
    auth_url = f"{base_url}?username={urllib.parse.quote(item.username)}&password={urllib.parse.quote(item.user_pass)}"
    logger.warning(f"M3U fetch starting for '{item.name}' ({item.server_url})")

    m3u_content = None
    source = "Xtream API"
    try:
        response = requests.get(auth_url, headers=headers, timeout=30)
        response.raise_for_status()
        user_data = response.json()
        logger.debug(f"Xtream API auth response: {json.dumps(user_data, indent=2)[:500]}")

        if str(user_data.get('user_info', {}).get('auth', 0)) != "1":
            logger.warning(f"Invalid Xtream Codes credentials for item {item_id}")
            raise ValueError("Invalid credentials")

        logger.warning(f"M3U fetch [{item.name}]: auth OK, fetching live streams…")
        on_step("live")
        live_streams = _get_list(f"{auth_url}&action=get_live_streams", headers)
        logger.warning(f"M3U fetch [{item.name}]: {len(live_streams)} live — fetching VOD…")
        on_step("movie", live=len(live_streams))
        vod_streams  = _get_list(f"{auth_url}&action=get_vod_streams", headers)
        logger.warning(f"M3U fetch [{item.name}]: {len(vod_streams)} VOD — fetching series…")
        on_step("series", movie=len(vod_streams))
        series       = _get_list(f"{auth_url}&action=get_series", headers)
        logger.warning(f"M3U fetch [{item.name}]: {len(series)} series — building M3U…")
        on_step("saving", series=len(series))

        base = item.server_url.rstrip('/')
        m3u_content = "#EXTM3U\n"
        for stream in live_streams:
            sid  = stream.get('stream_id')
            name = stream.get('name', 'Unknown')
            url  = f"{base}/live/{item.username}/{item.user_pass}/{sid}.ts"
            m3u_content += (
                f'#EXTINF:-1 tvg-id="{sid}" tvg-name="{name}" '
                f'tvg-logo="{stream.get("stream_icon","")}" '
                f'group-title="{stream.get("category_name","Live")}", {name}\n{url}\n'
            )
        for stream in vod_streams:
            sid  = stream.get('stream_id')
            name = stream.get('name', 'Unknown')
            url  = f"{base}/movie/{item.username}/{item.user_pass}/{sid}.mp4"
            m3u_content += (
                f'#EXTINF:-1 tvg-id="{sid}" tvg-name="{name}" '
                f'tvg-logo="{stream.get("stream_icon","")}" '
                f'group-title="{stream.get("category_name","VOD")}", {name}\n{url}\n'
            )
        for serie in series:
            sid  = serie.get('series_id')
            name = serie.get('name', 'Unknown')
            url  = f"{base}/series/{item.username}/{item.user_pass}/{sid}.m3u8"
            m3u_content += (
                f'#EXTINF:-1 tvg-id="{sid}" tvg-name="{name}" '
                f'tvg-logo="{serie.get("cover","")}" '
                f'group-title="Series", {name}\n{url}\n'
            )
        del live_streams, vod_streams, series

    except (requests.exceptions.RequestException, ValueError, json.JSONDecodeError) as e:
        logger.warning(f"Xtream API failed for item {item_id}: {e}, falling back to M3U URL")
        source  = "M3U URL"
        m3u_url = (
            f"{item.server_url.rstrip('/')}/get.php"
            f"?username={urllib.parse.quote(item.username)}"
            f"&password={urllib.parse.quote(item.user_pass)}"
            f"&type=m3u_plus&output=ts"
        )
        for attempt in range(3):
            try:
                response = requests.get(m3u_url, headers=headers, timeout=30)
                response.raise_for_status()
                m3u_content = response.text
                break
            except requests.exceptions.RequestException as e2:
                if attempt == 2:
                    return False, f"Failed to fetch M3U: {redact(e2)}", 0
        if not m3u_content or not m3u_content.startswith("#EXTM3U"):
            return False, "Invalid M3U content from provider", 0

    os.makedirs(config.M3U_DIR, exist_ok=True)
    m3u_path = os.path.join(config.M3U_DIR, f"xtream_playlist_{item_id}.m3u")
    m3u_content = _keep_missing(m3u_content, m3u_path, item.name)
    num_records = len(re.findall(r'^#EXTINF', m3u_content, re.MULTILINE))
    tmp_m3u  = m3u_path + ".tmp"
    with open(tmp_m3u, "w", encoding="utf-8") as f:
        f.write(m3u_content)
    os.replace(tmp_m3u, m3u_path)
    write_count_to_cache(config.M3U_DIR, str(item_id), "m3u_count", num_records, m3u_path)

    total_lines = m3u_content.count('\n') + 1
    logger.warning(f"M3U fetch [{item.name}]: saved {num_records} records ({total_lines} lines) via {source}")

    # Fetch and cache the raw get.php M3U (has individual episode entries for M3U-mode apps)
    raw_m3u_url = (
        f"{item.server_url.rstrip('/')}/get.php"
        f"?username={urllib.parse.quote(item.username)}"
        f"&password={urllib.parse.quote(item.user_pass)}"
        f"&type=m3u_plus&output=ts"
    )
    raw_path = os.path.join(config.M3U_DIR, f"raw_playlist_{item_id}.m3u")
    try:
        raw_tmp = raw_path + ".tmp"
        bytes_written = 0
        with requests.get(raw_m3u_url, headers=headers, timeout=120, stream=True) as raw_resp:
            raw_resp.raise_for_status()
            with open(raw_tmp, "w", encoding="utf-8") as rf:
                first_chunk = True
                for chunk in raw_resp.iter_content(chunk_size=65536):
                    decoded = chunk.decode("utf-8", errors="replace")
                    if first_chunk:
                        if not decoded.lstrip().startswith("#EXTM3U"):
                            raise ValueError(f"Invalid M3U content (status {raw_resp.status_code})")
                        first_chunk = False
                    rf.write(decoded)
                    bytes_written += len(chunk)
        if first_chunk:
            raise ValueError("Empty response body")
        os.replace(raw_tmp, raw_path)
        logger.info(f"Raw M3U saved for item {item_id} ({bytes_written} bytes)")
    except Exception as exc:
        logger.warning(f"Raw M3U unavailable for item {item_id}: {exc}")

    # Fetch provider EPG
    on_step("guide")
    epg_url = (
        f"{item.server_url.rstrip('/')}/xmltv.php"
        f"?username={urllib.parse.quote(item.username)}"
        f"&password={urllib.parse.quote(item.user_pass)}"
    )
    try:
        epg_resp = requests.get(epg_url, headers=headers, timeout=30, stream=True)
        epg_resp.raise_for_status()
        epg_path = os.path.join(config.M3U_DIR, f"epg_{item_id}.xml")
        tmp_epg  = epg_path + ".tmp"
        _epg_needle = b"<channel "
        _epg_nlen = len(_epg_needle)
        _epg_count = 0
        _epg_buf = b""
        with open(tmp_epg, "wb") as f:
            for chunk in epg_resp.iter_content(chunk_size=65536):
                if chunk:
                    f.write(chunk)
                    combined = _epg_buf + chunk
                    _epg_count += combined.count(_epg_needle)
                    _epg_buf = combined[-(_epg_nlen - 1):]
        os.replace(tmp_epg, epg_path)
        write_count_to_cache(config.M3U_DIR, str(item_id), "epg_count", _epg_count, epg_path)
        logger.debug(f"Saved EPG for item {item_id} ({_epg_count} channels)")
    except requests.exceptions.RequestException as e:
        logger.warning(f"EPG fetch failed for item {item_id}: {e}")

    return True, f"Saved {num_records} records ({total_lines} lines) from {source}", total_lines


def _fetch_by_id(item_id: int, on_step=lambda step, **counts: None) -> tuple:
    with SessionLocal() as db:
        return do_fetch_m3u(item_id, db, on_step=on_step)


def fetch_m3u(item_id: int, on_step=lambda step, **counts: None) -> tuple:
    """do_fetch_m3u in its own process. The lists are large, and streams must not wait for them."""
    return apart.run(_fetch_by_id, item_id, on_step=on_step)


# ---------------------------------------------------------------------------
# M3U auto-refresh scheduler
# ---------------------------------------------------------------------------
_scheduler_started = False
_defer_counts: dict[int, int] = {}
_MAX_DEFER_TIMES = 3  # force refresh after this many deferrals (~90 min at 30-min cycle)


def start_m3u_scheduler():
    global _scheduler_started
    if _scheduler_started:
        return
    _scheduler_started = True

    def _run():
        while True:
            time.sleep(1800)  # check every 30 minutes
            try:
                # Collect work items quickly, then release the DB session before heavy I/O
                work = []
                with SessionLocal() as db:
                    for item in db.query(Item).all():
                        if not item.enabled:
                            continue
                        interval_h = item.m3u_refresh_hours or 0
                        if interval_h <= 0:
                            continue
                        playlist_path = os.path.join(config.M3U_DIR, f"xtream_playlist_{item.id}.m3u")
                        try:
                            age_h = (time.time() - os.path.getmtime(playlist_path)) / 3600
                        except FileNotFoundError:
                            continue
                        if age_h >= interval_h:
                            work.append(item.id)

                for item_id in work:
                    try:
                        from hdhomerun_routes import get_active_stream_count
                        active = get_active_stream_count()
                    except ImportError:
                        active = 0

                    if active > 0:
                        defers = _defer_counts.get(item_id, 0)
                        if defers < _MAX_DEFER_TIMES:
                            _defer_counts[item_id] = defers + 1
                            logger.info(
                                f"Scheduler: deferring M3U refresh for item {item_id} "
                                f"({active} active stream(s), defer {defers + 1}/{_MAX_DEFER_TIMES})"
                            )
                            continue
                        logger.warning(
                            f"Scheduler: forcing M3U refresh for item {item_id} "
                            f"after {defers} deferrals despite {active} active stream(s)"
                        )

                    _defer_counts.pop(item_id, None)
                    try:
                        logger.debug(f"Scheduler: refreshing M3U for item {item_id}")
                        ok, msg, _ = fetch_m3u(item_id)
                        logger.info(f"Scheduler: item {item_id} fetch {'ok' if ok else 'failed'}: {msg}")
                        if ok:
                            apart.run(run_filtered_refresh, item_id)
                            from epg_manager import run_epg_build
                            from models import get_epg_channel_map
                            with SessionLocal() as epg_db:
                                hdhr_id = get_app_config(epg_db, "hdhr_provider_id")
                                epg_item_ids = [int(hdhr_id)] if hdhr_id else None
                                channel_map = get_epg_channel_map(epg_db)
                                raw_offset = get_app_config(epg_db, "epg_time_offset_hours")
                                time_offset = int(raw_offset) if raw_offset is not None else None
                            apart.run(run_epg_build, True, epg_item_ids, channel_map, time_offset)
                    except Exception as e:
                        logger.error(f"Scheduler: item {item_id} error: {e}")
            except Exception as e:
                logger.error(f"M3U scheduler error: {e}")

    t = threading.Thread(target=_run, name="m3u-scheduler", daemon=True)
    t.start()
    logger.info("M3U auto-refresh scheduler started (checks every 30 min)")


# ---------------------------------------------------------------------------
# Filter helpers
# ---------------------------------------------------------------------------

_PREFIX_RE = re.compile(r"^[A-Za-z]{2,6}\s*:\s*")
_RATIO_PREFIX_RE = re.compile(r"^\d+\s*/\s*\d+\s*:\s*")
_SUPERSCRIPT_RE = re.compile(r"[\u00B2\u00B3\u00B9\u2070-\u2079]+")


def normalize_channel(s: str) -> str:
    s = (s or "").strip()
    s = unicodedata.normalize("NFKD", s)
    s = "".join(c for c in s if not unicodedata.combining(c))

    # Strip common provider prefixes before lowercasing (e.g. "US: ", "1/2: ").
    s = _RATIO_PREFIX_RE.sub("", s).strip()
    s = _PREFIX_RE.sub("", s).strip()
    s = _SUPERSCRIPT_RE.sub(" ", s).strip()

    s = s.lower()
    return " ".join(s.split())


def strict_normalize(s: str) -> str:
    return re.sub(r'[^a-z0-9]+', '', normalize_channel(s))


def _raw_normalize(s: str) -> str:
    """Like strict_normalize but preserves provider prefixes (e.g. 'GO: TLC' → 'gotlc')."""
    s = (s or "").strip()
    s = unicodedata.normalize("NFKD", s)
    s = "".join(c for c in s if not unicodedata.combining(c))
    return re.sub(r'[^a-z0-9]+', '', s.lower())


def _has_prefix(name: str) -> bool:
    """True if name starts with a provider prefix that normalize_channel would strip."""
    name = name.strip()
    return bool(_PREFIX_RE.match(name) or _RATIO_PREFIX_RE.match(name))


def _parse_includes(raw_str: str) -> tuple[dict, dict, list]:
    """Parse an includes string into (includes_strict, includes_raw, raw_includes).

    includes_strict: prefix-less filter names keyed by strict_normalize — matched via
                     prefix-stripped normalization so "TLC" catches "US: TLC", "TLC HD", etc.
    includes_raw:    prefix-having filter names keyed by _raw_normalize — matched only via
                     raw normalization so "GO: TLC" matches only "Go: TLC", not "US: TLC".
    raw_includes:    original (num, name) pairs for display/logging.
    """
    includes_strict: dict[str, str | None] = {}
    includes_raw: dict[str, str | None] = {}
    raw_includes: list[tuple] = []
    for inc in (raw_str or "").split(","):
        inc = inc.strip()
        if not inc:
            continue
        if '|' in inc:
            num, name = inc.split('|', 1)
            num = num.strip()
            raw_includes.append((num, name.strip()))
            if _has_prefix(name):
                includes_raw[_raw_normalize(name)] = num
            else:
                includes_strict[strict_normalize(name)] = num
        else:
            raw_includes.append((None, inc))
            if _has_prefix(inc):
                includes_raw[_raw_normalize(inc)] = None
            else:
                includes_strict[strict_normalize(inc)] = None
    return includes_strict, includes_raw, raw_includes


def build_filter_config(item) -> tuple:
    """Parse item filter fields into typed structures used by apply_m3u_filter."""
    languages = [l.strip().lower() for l in (item.languages or "").split(",") if l.strip()]
    includes_strict, includes_raw, raw_includes = _parse_includes(item.includes)
    excludes = [ex.strip().lower() for ex in (item.excludes or "").split(",") if ex.strip()]
    has_wildcard_exclude = "*" in excludes
    return languages, includes_strict, includes_raw, raw_includes, excludes, has_wildcard_exclude


def apply_m3u_filter(
    lines: list[str],
    languages: list[str],
    includes_strict: dict,
    includes_raw: dict,
    excludes: list[str],
    has_wildcard_exclude: bool,
    seen_chnos: set | None = None,
) -> tuple[str, int, int]:
    """Walk M3U lines and apply language/include/exclude rules.

    includes_strict: matched via strict_normalize (prefix-stripped) — catches all variants.
    includes_raw:    matched via _raw_normalize (prefix-preserved) — exact prefix match only.
    seen_chnos: channel numbers already assigned to a kept row. A single include line can
    fan out to more than one raw M3U entry when a provider lists the same channel twice
    under cosmetically different names that normalize identically (e.g. "NFL NETWORK HD"
    vs "NFL NETWORK ᴴᴰ" — Unicode NFKD normalization collapses both to the same match key,
    so name-based matching alone can't tell them apart). Once a channel number has been
    used, later fan-out matches for that same number are dropped instead of producing a
    second row with a duplicate tvg-chno. Pass a shared set across multiple calls (e.g. one
    per provider) to also catch fan-out across providers; omit it for a single, independent
    call. Returns (filtered_content, kept_count, total_count).
    """
    if seen_chnos is None:
        seen_chnos = set()
    input_record_count = sum(1 for ln in lines if ln.startswith("#EXTINF"))
    parts = ["#EXTM3U\n"]
    num_records = 0
    i = 1 if (lines and lines[0].strip() == "#EXTM3U") else 0

    while i < len(lines):
        if not (lines[i].startswith("#EXTINF") and i + 1 < len(lines) and not lines[i + 1].startswith("#")):
            i += 1
            continue

        extinf, url = lines[i], lines[i + 1]

        attributes: dict[str, str] = {}
        channel_name = ""
        if " " in extinf and "," in extinf:
            attr_part, channel_name = extinf.split(",", 1)
            for key, value in re.findall(r'(\S+?)="([^"]*)"', attr_part):
                attributes[key.lower()] = value.lower()
        else:
            channel_name = extinf.split(",", 1)[1] if "," in extinf else ""
        tvg_name = attributes.get('tvg-name', '')

        group_title = attributes.get("group-title", "").strip().lower()
        if group_title in ("vod", "series"):
            i += 2
            continue

        # 1. Language filter
        if languages:
            channel_language = ""
            if " - " in tvg_name:
                channel_language = tvg_name.split(" - ")[0].strip().lower()
            else:
                tvg_lower = tvg_name.lower()
                for lang in languages:
                    if tvg_lower.startswith(lang + ":") or tvg_lower.startswith(lang + " "):
                        channel_language = lang
                        break
            if channel_language and channel_language not in languages:
                i += 2
                continue

        # 2. Exclude logic
        search_text = normalize_channel(f"{tvg_name} {channel_name}")
        excluded = has_wildcard_exclude or any(
            ex and normalize_channel(ex) in search_text for ex in excludes
        )

        # 3. Include logic
        included = False
        chno_to_apply = None
        has_includes = bool(includes_strict or includes_raw)
        if has_includes:
            # Raw-keyed entries: only match via _raw_normalize (prefix preserved on both sides).
            # "GO: TLC" key "gotlc" must only match M3U channels also normalized as "gotlc".
            for cand in (_raw_normalize(channel_name), _raw_normalize(tvg_name)):
                if cand in includes_raw:
                    included, chno_to_apply = True, includes_raw[cand]
                    break

            # Strict-keyed entries: match via strict_normalize (prefix stripped from M3U side).
            # "TLC" key "tlc" catches "US: TLC", "EN: TLC", "TLC HD", etc.
            if not included:
                for cand in (strict_normalize(channel_name), strict_normalize(tvg_name)):
                    if cand in includes_strict:
                        included, chno_to_apply = True, includes_strict[cand]
                        break
                    for inc_key, num in includes_strict.items():
                        if cand in (inc_key + sfx for sfx in ("hd", "4k", "fhd", "uhd")):
                            included, chno_to_apply = True, num
                            break
                    if included:
                        break

        # 4. Emit or skip
        if has_includes:
            if included and chno_to_apply and chno_to_apply in seen_chnos:
                # A second raw entry fan-out-matched a channel number already claimed —
                # drop it rather than emit a duplicate tvg-chno.
                included = False
            if included:
                if chno_to_apply:
                    seen_chnos.add(chno_to_apply)
                    extinf = re.sub(r'\s*tvg-chno="[^"]*"', '', extinf)
                    idx = extinf.find(',')
                    insert = f' tvg-chno="{chno_to_apply}"'
                    extinf = (extinf[:idx] + insert + extinf[idx:]) if idx != -1 else (extinf + insert)
                parts.append(f"{extinf}\n{url}\n")
                num_records += 1
        elif not excluded:
            parts.append(f"{extinf}\n{url}\n")
            num_records += 1

        i += 2

    return "".join(parts), num_records, input_record_count


def _xi_display_norm(s: str) -> str:
    s = normalize_channel(s)
    s = re.sub(r"[^a-z0-9]+", " ", s).strip()
    return " ".join(s.split())


def _compile_xtream_includes(raw: str):
    patterns = [p.strip() for p in (raw or "").split(",") if p.strip()]
    if not patterns:
        return None

    compiled = []
    for p in patterns:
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

    if not compiled:
        return None

    def _matches(display: str) -> bool:
        norm_d = _xi_display_norm(display)
        for kind, matcher in compiled:
            if kind == "word":
                if matcher.search(norm_d):
                    return True
            else:
                if fnmatch.fnmatch(re.sub(r"\s+", "", norm_d), matcher):
                    return True
        return False

    return _matches


def apply_xtream_includes_filter(lines: list[str], raw_xtream_includes: str) -> tuple[str, int, int]:
    """Include-only filter for IPTV-app (Xtream) live-channel patterns."""
    matcher = _compile_xtream_includes(raw_xtream_includes)
    input_record_count = sum(1 for ln in lines if ln.startswith("#EXTINF"))
    if not matcher:
        return "#EXTM3U\n", 0, input_record_count

    parts = ["#EXTM3U\n"]
    num_records = 0
    i = 1 if (lines and lines[0].strip() == "#EXTM3U") else 0

    while i < len(lines):
        if not (lines[i].startswith("#EXTINF") and i + 1 < len(lines) and not lines[i + 1].startswith("#")):
            i += 1
            continue

        extinf, url = lines[i], lines[i + 1]

        attributes: dict[str, str] = {}
        channel_name = ""
        if " " in extinf and "," in extinf:
            attr_part, channel_name = extinf.split(",", 1)
            for key, value in re.findall(r'(\S+?)="([^"]*)"', attr_part):
                attributes[key.lower()] = value
        else:
            channel_name = extinf.split(",", 1)[1] if "," in extinf else ""

        group_title = (attributes.get("group-title") or "").strip().lower()
        if group_title in ("vod", "series"):
            i += 2
            continue

        tvg_name = (attributes.get("tvg-name") or "").strip()
        if matcher(f"{tvg_name} {channel_name}"):
            parts.append(f"{extinf}\n{url}\n")
            num_records += 1

        i += 2

    return "".join(parts), num_records, input_record_count


def refresh_filtered_playlist(item) -> tuple[int, int]:
    """Re-apply the current filter config to the full M3U and rewrite filtered_playlist.
    Returns (kept, total). Skips rewrite if the filter produces 0 channels."""
    m3u_path = os.path.join(config.M3U_DIR, f"xtream_playlist_{item.id}.m3u")
    if not os.path.exists(m3u_path):
        return 0, 0
    with open(m3u_path, 'r', encoding='utf-8') as f:
        lines = f.read().splitlines()

    languages, includes_strict, includes_raw, _, excludes, has_wildcard = build_filter_config(item)

    if not includes_strict and not includes_raw:
        total = sum(1 for ln in lines if ln.startswith("#EXTINF"))
        logger.warning(f"No HDHR includes for item {item.id} — skipping filtered playlist rewrite")
        return 0, total

    filtered_content, kept, total = apply_m3u_filter(lines, languages, includes_strict, includes_raw, excludes, has_wildcard)

    if kept == 0:
        logger.warning(f"Filter produced 0 channels for item {item.id} — not overwriting filtered playlist")
        return 0, total
    filtered_path = os.path.join(config.M3U_DIR, f"filtered_playlist_{item.id}.m3u")
    tmp_path = filtered_path + ".tmp"
    with open(tmp_path, 'w', encoding='utf-8') as f:
        f.write(filtered_content)
    os.replace(tmp_path, filtered_path)
    write_count_to_cache(config.M3U_DIR, str(item.id), "filtered_count", kept, filtered_path)
    logger.info(f"Refreshed filtered playlist for item {item.id}: {kept}/{total} channels")
    return kept, total


def run_filtered_refresh(item_id: int) -> None:
    """Entry point for rebuilding filtered playlists in a separate process."""
    try:
        from models import SessionLocal, Item
        with SessionLocal() as db:
            item = db.query(Item).filter(Item.id == item_id).first()
            if not item:
                return
            refresh_filtered_playlist(item)
    except Exception as exc:
        logger.warning(f"Filtered playlist refresh failed for item {item_id}: {exc}", exc_info=True)


HDHR_PLAYLIST_FILENAME = "hdhr_filtered_playlist.m3u"


def build_hdhr_playlist() -> tuple[int, int]:
    """Rebuild the global HDHR playlist from AppConfig hdhr_includes + hdhr_provider_id.

    Reads hdhr_includes (global channel filter) and hdhr_provider_id from AppConfig.
    Filters the selected provider's raw M3U (or merges all providers if no selection).
    Writes hdhr_filtered_playlist.m3u. Returns (kept, total).
    """
    from models import SessionLocal, Item, get_app_config

    with SessionLocal() as db:
        hdhr_includes_str = get_app_config(db, "hdhr_includes") or ""
        hdhr_provider_id = get_app_config(db, "hdhr_provider_id")

        if hdhr_provider_id:
            try:
                item = db.query(Item).filter(Item.id == int(hdhr_provider_id)).first()
                items = [item] if item else list(db.query(Item).all())
            except (ValueError, TypeError):
                items = list(db.query(Item).all())
        else:
            items = list(db.query(Item).all())

    hdhr_path = os.path.join(config.M3U_DIR, HDHR_PLAYLIST_FILENAME)
    os.makedirs(config.M3U_DIR, exist_ok=True)

    # Parse hdhr_includes into strict/raw dicts (same format as item.includes: "100|ESPN,200|FOX")
    includes_strict, includes_raw, _ = _parse_includes(hdhr_includes_str)

    if (not includes_strict and not includes_raw) or not items:
        tmp_path = hdhr_path + ".tmp"
        with open(tmp_path, 'w', encoding='utf-8') as f:
            f.write("#EXTM3U\n")
        os.replace(tmp_path, hdhr_path)
        logger.info("HDHR includes empty — wrote empty hdhr_filtered_playlist.m3u")
        return 0, 0

    # Filter each provider's M3U separately so we can tag channels with x-item-id.
    # This allows stream routing to track which provider each channel belongs to.
    all_parts = ["#EXTM3U\n"]
    kept_total = 0
    raw_total = 0
    seen_chnos: set = set()  # shared across providers so a fan-out match can't duplicate a channel number twice
    for item in items:
        m3u_path = os.path.join(config.M3U_DIR, f"xtream_playlist_{item.id}.m3u")
        if not os.path.exists(m3u_path):
            logger.warning(f"Raw M3U not found for item {item.id} — skipping in HDHR build")
            continue
        with open(m3u_path, 'r', encoding='utf-8') as f:
            raw_lines = f.read().splitlines()
        raw_total += sum(1 for ln in raw_lines if ln.startswith("#EXTINF"))
        item_content, kept, _ = apply_m3u_filter(raw_lines, [], includes_strict, includes_raw, [], False, seen_chnos)
        if kept == 0:
            continue
        # Tag each EXTINF line with x-item-id so load_channel_lineup can track routing
        tagged_lines = []
        for ln in item_content.splitlines():
            if ln.startswith("#EXTINF") and "," in ln:
                idx = ln.rfind(",")
                ln = ln[:idx] + f' x-item-id="{item.id}"' + ln[idx:]
            tagged_lines.append(ln + "\n")
        # Skip the #EXTM3U header from each item's filtered output
        start = 1 if (tagged_lines and tagged_lines[0].strip() == "#EXTM3U") else 0
        all_parts.extend(tagged_lines[start:])
        kept_total += kept

    filtered_content = "".join(all_parts)
    tmp_path = hdhr_path + ".tmp"
    with open(tmp_path, 'w', encoding='utf-8') as f:
        f.write(filtered_content)
    os.replace(tmp_path, hdhr_path)
    write_count_to_cache(config.M3U_DIR, "hdhr", "filtered_count", kept_total, hdhr_path)
    logger.info(f"Rebuilt hdhr_filtered_playlist.m3u: {kept_total}/{raw_total} channels")
    return kept_total, raw_total


def rebuild_hdhr_playlist() -> tuple[int, int]:
    """build_hdhr_playlist in its own process. Streams must not wait while it reads the full lists."""
    return apart.run(build_hdhr_playlist)


def run_hdhr_playlist_build() -> None:
    """Rebuild the HDHR playlist from a background thread."""
    try:
        rebuild_hdhr_playlist()
    except Exception as exc:
        logger.warning(f"HDHR playlist build failed: {exc}", exc_info=True)

