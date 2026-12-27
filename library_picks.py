"""Selected movies and series, and the stream files written for Jellyfin.

The live tuner is not involved. A pick is saved here. Refresh is the only step
that writes stream files.
"""

import difflib
import os
import re
import sqlite3
import unicodedata
from datetime import datetime, timezone

import tvapp_catalog

_LANG = re.compile(r"^[A-Za-z0-9-]{2,12}\s+-\s*")
_LANG_PREFIX = re.compile(r"^([A-Za-z0-9-]{2,12})\s+-\s*")
_YEAR = re.compile(r"\((19|20)\d{2}\)")
_BAD = re.compile(r"[\\/:*?\"<>|]+")
_KINDS = ("movie", "series")
_ADULT = "XXX"                  # never found or offered, whatever the language
LANGUAGE_NAMES = {
    "EN": "English", "ES": "Spanish", "FR": "French", "DE": "German", "IT": "Italian", "PT": "Portuguese",
    "NL": "Dutch", "PL": "Polish", "TR": "Turkish", "GR": "Greek", "RO": "Romanian", "BG": "Bulgarian",
    "AL": "Albanian", "DK": "Danish", "SE": "Swedish", "NO": "Norwegian", "RU": "Russian",
}


def clean_title(name: str) -> str:
    text = _LANG.sub("", (name or "").strip())
    text = _BAD.sub(" ", text)
    text = " ".join(text.split()).strip(" .")
    return text or "Untitled"


def year_of(name: str):
    match = _YEAR.search(name or "")
    return match.group(0)[1:-1] if match else None


def movie_folder(name: str) -> str:
    title = clean_title(name)
    year = year_of(name)
    if year and f"({year})" not in title:
        return f"{title} ({year})"
    return title


def series_folder(name: str) -> str:
    return movie_folder(name)


def short_show(name: str) -> str:
    title = clean_title(name)
    title = _YEAR.sub("", title)
    title = " ".join(title.split()).strip(" .")
    return title or "Show"


def movie_relpath(name: str) -> str:
    folder = movie_folder(name)
    return f"Movies/{folder}/{folder}.strm"


def episode_relpath(name: str, season, episode) -> str:
    folder = series_folder(name)
    show = short_show(name)
    season_n = int(season)
    episode_n = int(episode)
    return f"TV/{folder}/Season {season_n:02d}/{show} S{season_n:02d}E{episode_n:02d}.strm"


def movie_stream_url(base, slug, user, password, stream_id, ext) -> str:
    return (
        f"{base.rstrip('/')}/{slug}/movie/{user}/{password}/{int(stream_id)}.{ext}"
    )


def episode_stream_url(base, slug, user, password, episode_id, ext) -> str:
    return (
        f"{base.rstrip('/')}/{slug}/series/{user}/{password}/{int(episode_id)}.{ext}"
    )


def local_episode_id(item_id: int, upstream_episode_id: int) -> int:
    return int(item_id) * 1_000_000_000 + int(upstream_episode_id)


def safe_ext(ext: str) -> str:
    text = (ext or "mp4").lower().split("?")[0].strip(".")
    if not text.isalnum() or len(text) > 4:
        return "mp4"
    return text


def connect(path: str) -> sqlite3.Connection:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    con = sqlite3.connect(path)
    con.execute(
        """CREATE TABLE IF NOT EXISTS picks (
            provider_id INTEGER NOT NULL,
            stream_id INTEGER NOT NULL,
            stream_type TEXT NOT NULL,
            name TEXT NOT NULL,
            added_at TEXT NOT NULL,
            PRIMARY KEY (provider_id, stream_id)
        )"""
    )
    con.execute(
        "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
    )
    con.commit()
    return con


def list_picks(con, provider_id: int, stream_type: str):
    return con.execute(
        """SELECT stream_id, name FROM picks
           WHERE provider_id = ? AND stream_type = ?
           ORDER BY name COLLATE NOCASE""",
        (int(provider_id), stream_type),
    ).fetchall()


def other_provider_dirs(con, provider_id: int) -> list:
    """Folders of titles picked from other providers. All providers share one library."""
    rows = con.execute(
        "SELECT stream_type, name FROM picks WHERE provider_id != ?", (int(provider_id),)
    ).fetchall()
    return [
        os.path.dirname(movie_relpath(name)) if kind == "movie" else f"TV/{series_folder(name)}"
        for kind, name in rows
    ]


def add_pick(con, provider_id: int, stream_id: int, stream_type: str, name: str) -> None:
    if stream_type not in _KINDS:
        raise ValueError("bad type")
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    con.execute(
        """INSERT INTO picks (provider_id, stream_id, stream_type, name, added_at)
           VALUES (?, ?, ?, ?, ?)
           ON CONFLICT(provider_id, stream_id) DO UPDATE SET
             name = excluded.name,
             stream_type = excluded.stream_type""",
        (int(provider_id), int(stream_id), stream_type, name, now),
    )
    con.commit()


def remove_pick(con, provider_id: int, stream_id: int) -> None:
    con.execute(
        "DELETE FROM picks WHERE provider_id = ? AND stream_id = ?",
        (int(provider_id), int(stream_id)),
    )
    con.commit()


def _like(query: str) -> str:
    escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _norm(text: str) -> str:
    text = _LANG.sub("", (text or "").strip())
    text = unicodedata.normalize("NFKD", text)
    text = "".join(c for c in text if not unicodedata.combining(c))
    text = re.sub(r"[^a-zA-Z0-9]+", " ", text).lower()
    return " ".join(text.split())


def _compact(text: str) -> str:
    return "".join(ch for ch in _norm(text) if ch != " ")


def _trigrams(text: str) -> set[str]:
    if len(text) < 3:
        return {text} if text else set()
    return {text[i:i + 3] for i in range(len(text) - 2)}


def _name_language(name: str) -> str:
    offered = tvapp_catalog.language_of(name)       # also knows that "NF - Klaus" is English
    if offered:
        return offered.upper()
    text = (name or "").strip()
    match = _LANG_PREFIX.match(text)
    prefix = ""
    if match:
        prefix = match.group(1).upper()
    else:
        first = text.split(None, 1)[0].upper() if text else ""
        if re.fullmatch(r"[A-Z0-9-]{2,12}", first):
            prefix = first
    if not prefix:
        return ""

    known = {"EN", "ES", "FR", "DE", "PT", "NL", "IT", "TR", "PL", "GR", "RO", "BG", "IR", "SC", "AL", "DK", "IL"}
    if prefix in known:
        return prefix
    if _ADULT in prefix.split("-"):
        return _ADULT
    if "-" in prefix:
        parts = [part for part in prefix.split("-") if part]
        # Prefer explicit EN tag when compound prefixes are used (EN-TOP, IN-EN, etc.).
        if "EN" in parts:
            return "EN"
        # Otherwise pick the first known language code present.
        for part in parts:
            if part in known:
                return part
        # Last fallback: accept a 2-4 letter trailing token if it looks like a code.
        tail = parts[-1] if parts else ""
        if re.fullmatch(r"[A-Z]{2,4}", tail):
            return tail
    return ""


def language_of(name: str) -> str:
    return _name_language(name or "") or "—"


def _matches_language(name: str, language: str) -> bool:
    lang = (language or "ALL").strip().upper()
    detected = _name_language(name)
    if detected == _ADULT:
        return False
    if lang in ("", "ALL"):
        return True
    if lang == "NONE":
        return detected == ""
    if not re.fullmatch(r"[A-Z]{2,4}", lang):
        return True
    return detected == lang


def list_languages(catalog_path: str, stream_type: str, limit: int = 20):
    """The languages to choose from for one type: English, the others by name, any, then titles without a code."""
    if stream_type not in _KINDS:
        return []
    con = sqlite3.connect(catalog_path)
    try:
        rows = con.execute(
            "SELECT name FROM streams WHERE stream_type = ?",
            (stream_type,),
        ).fetchall()
    finally:
        con.close()
    counts = {}
    for (name,) in rows:
        code = _name_language(name)
        if not code or code == _ADULT:
            continue
        counts[code] = counts.get(code, 0) + 1
    ordered = sorted(counts.items(), key=lambda item: (-item[1], item[0]))[: int(limit)]
    out = [
        {"value": lang, "label": LANGUAGE_NAMES.get(lang, lang), "count": int(total)}
        for lang, total in {"EN": 0, **dict(ordered)}.items()
    ]
    out.sort(key=lambda entry: (entry["value"] != "EN", entry["value"] not in LANGUAGE_NAMES, entry["label"]))
    out.append({"value": "ALL", "label": "Any language", "count": None})
    out.append({"value": "NONE", "label": "No language code", "count": None})
    return out


def _score(query_norm: str, query_trigrams: set[str], tokens: list[str], name: str) -> float:
    name_norm = _norm(name)
    name_compact = "".join(ch for ch in name_norm if ch != " ")
    if not name_norm:
        return 0.0
    if query_norm and query_norm in name_norm:
        return 1.0
    ratio = difflib.SequenceMatcher(None, query_norm, name_norm).ratio()
    token_hits = 0.0
    if tokens:
        token_hits = sum(1 for token in tokens if token in name_norm) / len(tokens)
    gram_hits = 0.0
    if query_trigrams:
        name_trigrams = _trigrams(name_compact)
        if name_trigrams:
            gram_hits = len(query_trigrams & name_trigrams) / len(query_trigrams)
    return (0.55 * ratio) + (0.30 * gram_hits) + (0.15 * token_hits)


def search_catalog(
    catalog_path: str,
    stream_type: str,
    query: str,
    exclude_ids,
    limit: int = 25,
    language: str = "ALL",
):
    """Search with tolerant matching and optional language filter."""
    text = " ".join((query or "").split())
    if stream_type not in _KINDS or len(text) < 2:
        return []
    exclude = {int(item) for item in exclude_ids}
    q_norm = _norm(text)
    q_compact = _compact(text)
    q_grams = _trigrams(q_compact)
    tokens = [token for token in q_norm.split() if len(token) >= 2]
    search_tokens = [token for token in tokens if len(token) >= 4][:4]

    wanted_lang = (language or "ALL").strip().upper()
    con = sqlite3.connect(catalog_path)
    # In the query, not after it, so titles in other languages don't use up its limit.
    con.create_function("in_language", 1, lambda name: _matches_language(name, wanted_lang), deterministic=True)
    try:
        rows = []

        params = [_like(text)]
        if search_tokens:
            token_clause = " AND ".join("lower(name) LIKE ?" for _ in search_tokens)
            token_params = [_like(token) for token in search_tokens]
            sql = (
                "SELECT stream_id, name FROM streams "
                "WHERE stream_type = ? AND (name LIKE ? OR (" + token_clause + ")) "
                "AND in_language(name) ORDER BY name COLLATE NOCASE LIMIT ?"
            )
            first = con.execute(sql, [stream_type, *params, *token_params, max(limit * 30, 2000)]).fetchall()
        else:
            sql = (
                "SELECT stream_id, name FROM streams "
                "WHERE stream_type = ? AND name LIKE ? "
                "AND in_language(name) ORDER BY name COLLATE NOCASE LIMIT ?"
            )
            first = con.execute(sql, [stream_type, *params, max(limit * 30, 2000)]).fetchall()
        rows.extend(first)

        if len(rows) < limit:
            grams = sorted(q_grams)
            if grams:
                sample = grams[:6]
                fuzzy_clause = " OR ".join("lower(name) LIKE ?" for _ in sample)
                fuzzy_params = [f"%{g}%" for g in sample]
            else:
                prefix = q_compact[:2]
                fuzzy_clause = "lower(name) LIKE ?"
                fuzzy_params = [f"%{prefix}%"]
            sql = (
                "SELECT stream_id, name FROM streams "
                "WHERE stream_type = ? AND (" + fuzzy_clause + ") "
                "AND in_language(name) LIMIT ?"
            )
            second = con.execute(sql, [stream_type, *fuzzy_params, 5000]).fetchall()
            rows.extend(second)
    finally:
        con.close()

    scored = {}
    for stream_id, name in rows:
        sid = int(stream_id)
        if sid in exclude:
            continue
        score = _score(q_norm, q_grams, tokens, name)
        if score < 0.38:
            continue
        old = scored.get(sid)
        if not old or score > old[0]:
            scored[sid] = (score, name)

    ranked = sorted(scored.items(), key=lambda item: (-item[1][0], item[1][1].lower()))
    return [(sid, data[1]) for sid, data in ranked[:limit]]


def _safe_rel(rel: str) -> str:
    parts = (rel or "").split("/")
    if not parts or any(part in ("", ".", "..") for part in parts):
        raise ValueError("bad path")
    if parts[0] not in ("Movies", "TV"):
        raise ValueError("bad path")
    return "/".join(parts)


def write_tree(dest: str, files: dict, keep_prefixes=()) -> dict:
    """Write stream files and delete managed files that are no longer selected.

    keep_prefixes are relative directories left in place when a title could not
    be rebuilt. Bodies are written as given. This function does not log them.
    """
    os.makedirs(dest, exist_ok=True)
    planned = set()
    for rel, body in files.items():
        safe = _safe_rel(rel)
        planned.add(safe)
        path = os.path.join(dest, safe)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        text = body if str(body).endswith("\n") else str(body) + "\n"
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text)
    kept = tuple(_safe_rel(prefix).rstrip("/") for prefix in keep_prefixes)
    removed = 0
    for kind in ("Movies", "TV"):
        root = os.path.join(dest, kind)
        if not os.path.isdir(root):
            continue
        for dirpath, _dirnames, filenames in os.walk(root):
            for filename in filenames:
                if not filename.endswith(".strm"):
                    continue
                full = os.path.join(dirpath, filename)
                rel = os.path.relpath(full, dest).replace(os.sep, "/")
                if rel in planned:
                    continue
                if any(rel == prefix or rel.startswith(prefix + "/") for prefix in kept):
                    continue
                os.remove(full)
                removed += 1
        for dirpath, dirnames, filenames in os.walk(root, topdown=False):
            if dirpath == root:
                continue
            if not dirnames and not filenames:
                os.rmdir(dirpath)
    stamp = os.path.join(dest, ".refresh")
    with open(stamp, "w", encoding="utf-8") as handle:
        handle.write(datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ\n"))
    return {"written": len(planned), "removed": removed}
