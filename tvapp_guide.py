"""TV listings for channels that a person found and kept in the iptv-me TV app.

These channels are not in the lists that Plex and Jellyfin read, so they are not in /epg.xml either. The
listings come from the same places, EPG_XML_SOURCES and the provider's own guide, but they are kept in small
databases of their own here. Nothing in this file reads or writes generated_epg.xml.

A channel is matched by its name only. The channel ids a provider gives are often missing and sometimes
belong to another channel. No listings is better than listings for the wrong channel, so a doubtful match
is no match.
"""
import calendar
import hashlib
import logging
import multiprocessing
import os
import re
import sqlite3
import tempfile
import threading
import time
from contextlib import closing
from xml.etree import ElementTree as ET

import requests

import config
from tvapp_channels import COUNTRIES, _SAME, _key, split_name

logger = logging.getLogger(__name__)

KEEP_SECONDS = 3 * 86400            # listings further ahead than this are not kept
ANSWER_SECONDS = 48 * 3600
READ_SECONDS = 900                  # to download and store one source
RETRY_SECONDS = 600                 # after a download that failed
MAX_SOURCE_BYTES = 1024 * 1024 * 1024
ABOUT_LENGTH = 300

# Other names of the same channel. Left is a plain name without its last "channel", "network" or "tv".
_ALSO = {
    "home and garden": "hgtv",
    "mtv music": "mtv",
    "oprah winfrey": "own",
    "e entertainment": "e",
    "fox sports 1": "fs 1",
    "fs 1 fox sports 1": "fs 1",
    "fox sports 2": "fs 2",
    "fs 2 fox sports 2": "fs 2",
    "nat geo": "national geographic",
    "natgeo": "national geographic",
    "national geographic wild": "nat geo wild",
    "natgeo wild": "nat geo wild",
    "turner classic movies": "tcm",
    "turner classic movies tcm": "tcm",
    "tcm turner classic movies": "tcm",
    "sundance": "sundancetv",
    "ms now": "msnbc",
    "msnow": "msnbc",
    "paramount with showtime": "showtime",
    "paramount plus with showtime": "showtime",
    "showtime paramount": "showtime",
    "showtime paramount plus": "showtime",
    "hsn home shopping": "hsn",
    "home shopping": "hsn",
    "hallmark movies and mysteries": "hallmark mystery",
    "hallmark mysteries": "hallmark mystery",
    "black entertainment": "bet",
    "the cw": "cw",
    "investigation discovery id": "investigation discovery",
    "bbc news north america": "bbc news",
    "newsnation": "news nation",
    "weathernation": "weather nation",
    "accu weather": "accuweather",
    "tv land": "tvland",
    "tru": "trutv",
    "c span": "cspan",
    "c span 1": "cspan",
    "cspan 1": "cspan",
    "c span 2": "cspan 2",
    "c span 3": "cspan 3",
    "espnu": "espn u",
    "espn news": "espnews",
    "fxm": "fx movie",
}
_KIND_WORDS = ("channel", "network", "tv", "television")
_PICTURE_WORDS = frozenset(("hd", "fhd", "uhd", "sd", "4k", "hevc"))
# A package says no country. These are made of channels from the country the listings are for, which nobody can
# tell of any other: one named "GO" or "M+" has a "Mega" of its own.
_HOME_PACKAGES = frozenset(("", "PRIME", "AT&T", "DIRECTV", "AMP", "TUBI", "RK", "ROKU", "PLUTO", "XUMO", "PEACOCK", "TV",
                            "NFL", "NBA", "MLB", "NHL", "EN"))
_STATION_NAME = re.compile(r"^([KW][A-Z]{2,3})(?:-(?:DT|TV|HD))?(?: HD)?$")
_STATION = re.compile(r"\(([KW][A-Z]{2,3})(?:-(?:DT|TV|HD))?\)|\b([KW][A-Z]{2,3})\b")
_SECOND_CHANNEL = re.compile(r"\b[KW][A-Z]{2,3}[ -]?(?:D|DT|LD|TV)[2-9]\b|\b[KW][A-Z]{2,3}[ -]?\d*\.[2-9]\b")
_LATER = re.compile(r"\+\s?\d+\b")     # "+1" shows everything an hour later
_NOT_STATIONS = frozenset(("KIDS", "KID", "WEST", "WWE", "WILD", "WAR", "WIN", "WEB", "WAY", "WNBA", "KING"))
_BIG_NETWORKS = re.compile(r"\b(ABC|NBC|CBS|FOX|CW|PBS|MYTV|MY NETWORK|UNIVISION|TELEMUNDO)\b")
_TIME = re.compile(r"\s*(\d{14})\s*(?:([+-])(\d\d):?(\d\d))?")
_COUNTRY_IN_URL = re.compile(r"epg_([A-Za-z]{2})\.xml", re.IGNORECASE)

_building = threading.Lock()
_failed: dict[str, float] = {}      # {database: when its download last failed}
_names_read: dict[str, tuple] = {}  # {database: (stamp, _Names)}


# --- Reading a source into its own database ---

def _when(value: str | None) -> int | None:
    match = _TIME.match(value or "")
    if not match:
        return None
    digits, sign, hours, minutes = match.groups()
    try:
        at = calendar.timegm(time.strptime(digits, "%Y%m%d%H%M%S"))
    except ValueError:
        return None
    away = (int(hours) * 3600 + int(minutes) * 60) if sign else 0
    return at + away if sign == "-" else at - away


def _said(element, name: str) -> str:
    for child in element.findall(name):
        if words := " ".join((child.text or "").split()):
            return words
    return ""


def _shorten(words: str) -> str:
    return words if len(words) <= ABOUT_LENGTH else words[:ABOUT_LENGTH].rsplit(" ", 1)[0].rstrip(" ,;.") + "…"


def store(xml_path: str, db_path: str, stamp: str = "", now: float | None = None) -> int:
    """Put the names and coming shows of an XMLTV file in `db_path`, replacing it when done. Returns the number of shows."""
    now = time.time() if now is None else now
    handle, building = tempfile.mkstemp(dir=os.path.dirname(db_path), prefix=".tvapp_guide_", suffix=".tmp")
    os.close(handle)
    try:
        numbers: dict[str, int] = {}
        names, shows, count = [], [], 0

        def number(channel: str) -> int:
            return numbers.setdefault(channel, len(numbers) + 1)

        with closing(sqlite3.connect(building)) as con:
            con.executescript(
                "PRAGMA journal_mode=OFF; PRAGMA synchronous=OFF;"
                "CREATE TABLE names (channel INTEGER, name TEXT);"
                "CREATE TABLE shows (channel INTEGER, start INTEGER, end INTEGER, title TEXT, episode TEXT, about TEXT);"
                "CREATE TABLE source (stamp TEXT);")
            root = None
            for event, element in ET.iterparse(xml_path, events=("start", "end")):
                if root is None:
                    root = element
                if event == "start":
                    continue
                if element.tag == "channel":
                    for name in element.findall("display-name"):
                        if words := " ".join((name.text or "").split()):
                            names.append((number(element.get("id") or ""), words))
                elif element.tag == "programme":
                    start, end, title = _when(element.get("start")), _when(element.get("stop")), _said(element, "title")
                    if title and start and end and start < end and end > now - 86400 and start < now + KEEP_SECONDS:
                        shows.append((number(element.get("channel") or ""), start, end, title,
                                      _said(element, "sub-title"), _shorten(_said(element, "desc"))))
                        count += 1
                        if len(shows) >= 5000:
                            con.executemany("INSERT INTO shows VALUES (?,?,?,?,?,?)", shows)
                            shows.clear()
                else:
                    continue
                root.clear()        # what was read is stored, so memory stays small however long the file is
            con.executemany("INSERT INTO names VALUES (?,?)", names)
            con.executemany("INSERT INTO shows VALUES (?,?,?,?,?,?)", shows)
            con.execute("INSERT INTO source VALUES (?)", (stamp,))
            con.execute("CREATE INDEX of_channel ON shows (channel, start)")
            con.commit()
        if not count:
            raise ValueError("no coming shows")
        os.replace(building, db_path)
        return count
    finally:
        if os.path.exists(building):
            os.unlink(building)


def download(url: str, db_path: str) -> None:
    handle, xml_path = tempfile.mkstemp(suffix=".xml")
    try:
        size = 0
        with os.fdopen(handle, "wb") as out, requests.get(
                url, timeout=90, stream=True, headers={"Accept-Encoding": "gzip, deflate"}) as reply:
            reply.raise_for_status()
            for chunk in reply.iter_content(chunk_size=65536):
                size += len(chunk)
                if size > MAX_SOURCE_BYTES:
                    raise ValueError("the file is too large")
                out.write(chunk)
        store(xml_path, db_path)
    finally:
        os.unlink(xml_path)


def _quietly(work, *args) -> None:
    try:
        work(*args)
    except Exception as error:
        # Not the error's own words: they can hold an address with a login in it
        logger.warning("TV app guide: a source could not be read (%s)", type(error).__name__)
        raise SystemExit(1)


def _in_process(work, *args) -> bool:
    """Reading a large guide takes seconds of computing, which would make streams in this process stutter."""
    # A fresh process: a copy of this one could wait forever for a lock that another thread held.
    process = multiprocessing.get_context("spawn").Process(target=_quietly, args=(work, *args), daemon=True)
    process.start()
    process.join(READ_SECONDS)
    if process.is_alive():
        logger.warning("TV app guide: a source took too long")
        process.kill()
        process.join()
    return process.exitcode == 0


# --- Which sources there are, and keeping them fresh ---

def sources(provider_id: int) -> list[dict]:
    """{"db", "country", "url" or "file"} for each source. The country of a web source is None when its address doesn't say."""
    found = []
    for url in config.EPG_XML_SOURCES:
        country = _COUNTRY_IN_URL.search(url)
        country = country.group(1).upper() if country else None
        found.append({"url": url, "country": _SAME.get(country, country), "db": os.path.join(
            config.M3U_DIR, f"tvapp_guide_{hashlib.sha256(url.encode()).hexdigest()[:12]}.db")})
    if config.EPG_USE_PROVIDER_DATA:
        found.append({"file": os.path.join(config.M3U_DIR, f"epg_{provider_id}.xml"), "country": None,
                      "db": os.path.join(config.M3U_DIR, f"tvapp_guide_provider_{provider_id}.db")})
    return found


def _stored_stamp(db_path: str) -> str | None:
    try:
        with closing(sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)) as con:
            return con.execute("SELECT stamp FROM source").fetchone()[0]
    except (sqlite3.Error, TypeError):
        return None


def refresh(source: dict) -> None:
    """Read a source again when it is due. One that can't be read keeps the listings it had."""
    db_path = source["db"]
    if time.time() - _failed.get(db_path, 0) < RETRY_SECONDS:
        return
    if "file" in source:
        try:
            state = os.stat(source["file"])
        except OSError:
            return
        stamp = f"{state.st_mtime_ns}-{state.st_size}"
        if _stored_stamp(db_path) == stamp:
            return
        work = (store, source["file"], db_path, stamp)
    else:
        try:
            if time.time() - os.path.getmtime(db_path) < config.EPG_CACHE_MAX_AGE:
                return
        except OSError:
            pass
        work = (download, source["url"], db_path)
    if _in_process(*work):
        _failed.pop(db_path, None)
    else:
        _failed[db_path] = time.time()


# --- Matching a channel by its name ---

def _words(title: str) -> str | None:
    """The plain name without picture words. The east coast feed is the plain one, the other is "... west"."""
    if _LATER.search(title) or re.search(r"\(alt\w*\b", title, re.IGNORECASE):
        return None
    title = re.sub(r"(?<=\w)\+", " plus ", title)      # "AMC+" isn't "AMC"
    title = re.sub(r"\((US|USA|[A-Z])\)\s*$", "", title, flags=re.IGNORECASE)
    words = [word for word in _key(title).split() if word not in _PICTURE_WORDS]
    if words and words[-1] == "feed":
        words.pop()
    if len(words) > 1 and words[-1] in ("east", "eastern"):
        words.pop()
    if len(words) > 1 and words[-1] in ("pacific", "western", "west"):
        words[-1] = "west"
    return " ".join(words) or None


def _core(words: str) -> tuple[str, str]:
    """The name without words such as "channel", and which of those it had: ("history", "channel")."""
    west = words.endswith(" west")
    left = words.removesuffix(" west").split()
    kind = ""
    if len(left) > 1 and left[0] == "the":
        left.pop(0)
    while len(left) > 1 and left[-1] in _KIND_WORDS:
        kind = left.pop()
    core = " ".join(left)
    core = _ALSO.get(core, core)
    return core + (" west" if west else ""), kind if kind in ("channel", "network") else ""


def _station(title: str) -> str | None:
    """The call sign in "NBC (WXYZ) SOMEWHERE". Without the brackets it counts only next to a network's name."""
    if _SECOND_CHANNEL.search(title.upper()):
        return None
    for match in _STATION.finditer(title.upper()):
        call = match.group(1) or match.group(2)
        if match.group(1) or (call not in _NOT_STATIONS and _BIG_NETWORKS.search(title.upper())):
            return call
    return None


class _Names:
    """The channel names of one source, ready to look up."""

    def __init__(self, rows):
        self.exact: dict[tuple, list] = {}
        self.core: dict[tuple, list] = {}
        self.stations: dict[str, list] = {}
        for channel, name, shows in rows:
            parts = split_name(name)
            words = _words(parts["title"]) if parts else None
            if not words:
                continue
            tag = _SAME.get(parts["tag"], parts["tag"])
            entry = (shows, -channel, words)
            self.exact.setdefault((tag, words), []).append(entry)
            core, kind = _core(words)
            self.core.setdefault((tag, core), []).append((*entry, kind))
            if call := _STATION_NAME.match(parts["title"].upper()):
                self.stations.setdefault(call.group(1), []).append(entry)

    def find(self, tag: str, title: str) -> int | None:
        words = _words(title)
        if not words:
            return None
        if same := self.exact.get((tag, words)):
            return -max(same)[1]
        core, kind = _core(words)
        near = [entry for entry in self.core.get((tag, core), []) if not (kind and entry[3] and kind != entry[3])]
        if near and len({entry[3] for entry in near if entry[3]}) <= 1:
            return -max(near)[1]
        if (call := _station(title)) and call in self.stations:
            return -max(self.stations[call])[1]
        return None


def _names(con: sqlite3.Connection, db_path: str) -> _Names:
    state = os.stat(db_path)
    stamp = (state.st_mtime_ns, state.st_size, state.st_ino)
    kept = _names_read.get(db_path)
    if not kept or kept[0] != stamp:
        rows = con.execute("SELECT channel, name, (SELECT count(*) FROM shows WHERE shows.channel = names.channel) "
                           "FROM names").fetchall()
        kept = _names_read[db_path] = (stamp, _Names(row for row in rows if row[2]))
    return kept[1]


def _country(tag: str, home: str) -> str | None:
    """The country whose listings fit a channel with this tag. None when that can't be told."""
    tag = _SAME.get(tag, tag)
    if tag in _HOME_PACKAGES:
        return home
    return tag if any(tag in tags for tags in COUNTRIES.values()) else None


def _ways(source: dict, tag: str, home: str) -> tuple[int, list[str]] | None:
    """How soon to try a source for a channel with this tag, and the tags to look for there. None to skip it."""
    if not (country := _country(tag, home)):
        return None
    if "file" in source:
        return 1, [country, ""] if country == home else [country]
    if source["country"] is None:
        return 2, ["", country]
    return (0, ["", country]) if source["country"] == country else None


def _shows(con: sqlite3.Connection, channel: int, name: str, now: float, offset: int) -> list[dict]:
    rows = con.execute("SELECT start, end, title, episode, about FROM shows WHERE channel = ? AND end > ? AND start < ? "
                       "ORDER BY start, end", (channel, now - offset, now - offset + ANSWER_SECONDS)).fetchall()
    shows, until = [], 0
    for start, end, title, episode, about in rows:
        said = split_name(title)
        if start < until or (said and _words(said["title"]) == name):
            continue                # the same time twice, or only the channel's name where a show should be
        until = end
        shows.append({"start": start + offset, "end": end + offset, "title": title, "episode": episode, "about": about})
    return shows


def listings(provider_id: int, channels: list[str], offset_hours: int = 0, now: float | None = None) -> list[list[dict]]:
    """The coming shows of each channel, by its full name at the provider. An empty list when there are no listings."""
    now = time.time() if now is None else now
    everything = sources(provider_id)
    if channels:
        with _building:
            for source in everything:
                refresh(source)
    home = next((source["country"] for source in everything if source["country"]), "US")
    found: list[list[dict]] = [[] for _ in channels]
    wanted = [split_name(channel) for channel in channels]
    tried = []
    for source in everything:
        if not os.path.exists(source["db"]):
            continue
        for place, parts in enumerate(wanted):
            if parts and (way := _ways(source, parts["tag"], home)):
                tried.append((way[0], place, source["db"], way[1]))
    tried.sort(key=lambda entry: (entry[0], entry[2]))
    opened: dict[str, sqlite3.Connection] = {}
    try:
        for _, place, db_path, tags in tried:
            if found[place]:
                continue
            try:
                con = opened.get(db_path) or opened.setdefault(
                    db_path, sqlite3.connect(f"file:{db_path}?mode=ro", uri=True))
                names, title = _names(con, db_path), wanted[place]["title"]
                channel = next((number for tag in tags if (number := names.find(tag, title))), None)
                if channel:
                    found[place] = _shows(con, channel, _words(title), now, offset_hours * 3600)
            except (sqlite3.Error, OSError) as error:
                logger.warning("TV app guide: listings could not be read (%s)", type(error).__name__)
    finally:
        for con in opened.values():
            con.close()
    return found
