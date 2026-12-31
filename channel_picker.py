"""Pick a first set of channels by kind, instead of looking up every name. For the United States.

Providers write the same channel in many ways, so each one below is a list of names, usual name first:
"FS1|Fox Sports 1". An exact name is needed, which keeps "CNN" from finding "CNN Brasil".
"""
import asyncio
import re
import threading

import tvapp_channels
from m3u_service import _parse_includes, _raw_normalize, rebuild_hdhr_playlist
from models import SessionLocal, get_app_config, set_app_config

# (key, label, first number, channels). Each kind has room for its channels before the next one starts.
KINDS = (
    ("news", "News", 100, (
        "CNN", "Fox News|Fox News Channel", "MS NOW|MSNBC", "CNBC", "Fox Business|Fox Business Network",
        "BBC News|BBC World News", "NewsNation|News Nation", "C-SPAN|CSPAN|C-SPAN 1",
        "The Weather Channel|Weather Channel")),
    ("sports", "Sports", 120, (
        "ESPN", "ESPN2", "ESPNU|ESPN U", "SEC Network", "Big Ten Network|BTN", "ACC Network", "FS1|Fox Sports 1",
        "FS2|Fox Sports 2", "NFL Network", "NFL RedZone|NFL Red Zone|RedZone", "MLB Network", "NBA TV", "NHL Network",
        "Golf Channel|Golf", "CBS Sports Network")),
    ("shows", "Shows", 150, (
        "TNT", "TBS", "USA Network|USA", "FX", "FXX", "AMC", "A&E", "Bravo", "Syfy", "Comedy Central",
        "Paramount Network", "Lifetime", "Hallmark Channel|Hallmark", "TV Land", "E!|E! Entertainment", "Freeform",
        "ION|ION Television", "WE tv", "BET", "OWN|Oprah Winfrey Network")),
    ("movies", "Movie channels", 180, (
        "TCM|Turner Classic Movies", "FXM|FX Movie Channel", "HBO", "Showtime", "Starz", "Cinemax", "MGM+")),
    ("learning", "Nature, science and history", 200, (
        "Discovery|Discovery Channel", "History|History Channel", "National Geographic|Nat Geo|National Geographic Channel",
        "Nat Geo Wild|National Geographic Wild", "Animal Planet", "Science Channel|Science|Discovery Science",
        "Smithsonian Channel|Smithsonian", "Investigation Discovery|ID", "TLC", "Travel Channel|Travel")),
    ("home", "Home and food", 220, (
        "HGTV", "Food Network", "Cooking Channel", "Magnolia Network|Magnolia")),
    ("kids", "Kids", 230, (
        "Disney Channel|Disney", "Disney Junior|Disney Jr", "Disney XD", "Nickelodeon|Nick", "Nick Jr.|Nick Junior",
        "Nicktoons", "Cartoon Network", "Boomerang", "PBS Kids")),
    ("music", "Music", 245, ("MTV", "VH1", "CMT")),
)
LOCAL = "local"
_ABROAD = {"BBC News": ("UK",)}     # made for viewers here, though its tag is another country's

_STATION = re.compile(
    r"(abc|cbs|nbc|fox|pbs|cw|the cw|ion|my ?network ?tv|my ?tv|telemundo|univision)\b"
    r"(?! (news|sports?|business|weather|now|deportes|soul|kids|movies|nation|plus|television)\b)")
_CALL_LETTERS = re.compile(r"\b[KW][A-Z]{2,3}\b")
# "NCAAF 03" is one game's feed, not the channel it borrows
_GAME = re.compile(r"\d$")

_saving = threading.Lock()


def _offered(db_path: str, stamp: tuple | None, abroad: tuple = ()) -> list[tuple[int, dict]]:
    """Channels for US viewers with how near each is: its own country, then its language, then a package."""
    near = {0: 0, 1: 1, len(tvapp_channels.COUNTRIES["en"]): 2}
    found = []
    for channel in tvapp_channels._channels(db_path, stamp):
        if "," in channel["name"] or _GAME.search(channel["tag"]):
            continue        # a comma would end the entry in the saved list
        place = tvapp_channels._place(channel["tag"], "en")
        rank = 3 if tvapp_channels._SAME.get(channel["tag"], channel["tag"]) in abroad else near.get(place)
        if rank is not None:
            found.append((rank, channel))
    return found


def _order(rank: int, channel: dict, spelling: int = 0) -> tuple:
    # 4K stops too often on many home connections, so it is the last resort
    return channel["sharpness"] >= 6, rank, spelling, channel["sharpness"], int(channel["id"])


def _title_key(name: str) -> str:
    parts = tvapp_channels.split_name(name)
    return tvapp_channels._key(parts["title"]) if parts else ""


def _found(channel: dict, title: str, number: int, there: bool) -> dict:
    return {"name": channel["name"], "title": title, "number": number, "logo": channel["logo"], "there": there}


def _saved() -> list[tuple[str | None, str]]:
    with SessionLocal() as db:
        return _parse_includes(get_app_config(db, "hdhr_includes") or "")[2]


def _free(wanted: int, taken: set[str]) -> int:
    while str(wanted) in taken:
        wanted += 1
    taken.add(str(wanted))
    return wanted


def find(db_path: str, kinds: list[str], local: str = "", stamp: tuple | None = None) -> list[dict]:
    """The provider's best copy of each channel in the chosen kinds, with a free number for each."""
    saved = _saved()
    taken = {number for number, _ in saved if number}
    have = {_title_key(name) for _, name in saved} - {""}
    groups = []
    if local.strip():
        groups.append({"key": LOCAL, "label": "Local", "channels": _stations(db_path, local, stamp, taken, have)})
    copies: dict[str, list[tuple[int, dict]]] = {}
    abroad = {country for countries in _ABROAD.values() for country in countries}
    for rank, channel in _offered(db_path, stamp, tuple(abroad)):
        copies.setdefault(channel["key"], []).append((rank, channel))
    for key, label, first, wanted in KINDS:
        if key not in kinds:
            continue
        channels = []
        for place, spellings in enumerate(wanted):
            names = spellings.split("|")
            keys = [tvapp_channels._key(name) for name in names]
            options = [_order(rank, channel, spelling) + (channel,)
                       for spelling, name in enumerate(keys) for ending in ("", " east")
                       for rank, channel in copies.get(name + ending, [])
                       if rank < 3 or names[0] in _ABROAD]
            if not options:
                continue
            best = min(options, key=lambda option: option[:-1])[-1]
            there = any(name in have for name in keys)
            channels.append(_found(best, names[0], 0 if there else _free(first + place, taken), there))
        groups.append({"key": key, "label": label, "channels": channels})
    return groups


def _stations(db_path: str, text: str, stamp: tuple | None, taken: set[str], have: set[str]) -> list[dict]:
    """Local stations for "Springfield" or "WXYZ, KXYZ"."""
    places = [words for part in text.split(",") if (words := tvapp_channels._key(part).split())]
    best: dict[tuple, tuple] = {}
    for rank, channel in _offered(db_path, stamp):
        words = set(channel["key"].split())
        if not any(words.issuperset(place) for place in places):
            continue
        network = _STATION.match(channel["key"])
        letters = _CALL_LETTERS.search(channel["title"])
        if not network and not (letters and any(letters.group().lower() in place for place in places)):
            continue
        number = re.match(r"\D*?\b(\d{1,2})\b", channel["title"])
        number = int(number.group(1)) if number and int(number.group(1)) >= 2 else 0
        same = (network.group(1), number) if network and number else (channel["key"],)
        order = _order(rank, channel)
        if same not in best or order < best[same][0]:
            best[same] = (order, number, channel)
    # Stations that tell their number get it before the others fill the gaps
    found = sorted(best.values(), key=lambda one: (not one[1], one[1], one[2]["key"]))[:30]
    return [_found(channel, channel["title"], 0 if channel["key"] in have else _free(number or 2, taken),
                   channel["key"] in have) for _, number, channel in found]


def save(db_path: str, chosen: list[dict], stamp: tuple | None = None) -> int:
    """Add {"name", "number"} entries behind the ones already saved, and return how many were new."""
    known = {channel["name"] for channel in tvapp_channels._channels(db_path, stamp)}
    with _saving, SessionLocal() as db:
        before = get_app_config(db, "hdhr_includes") or ""
        saved = _parse_includes(before)[2]
        taken = {number for number, _ in saved if number}
        have = {_raw_normalize(name) for _, name in saved}
        new = []
        for channel in chosen:
            name = channel["name"]
            if name not in known or "," in name or _raw_normalize(name) in have:
                continue
            have.add(_raw_normalize(name))
            new.append(f"{_free(channel['number'], taken)}|{name}")
        if new:
            set_app_config(db, "hdhr_includes", ",".join(filter(None, [before.strip().strip(","), *new])))
    return len(new)


async def add(db_path: str, chosen: list[dict], stamp: tuple | None = None) -> int:
    """Save the choice and put it in the channel list that players read."""
    added = await asyncio.to_thread(save, db_path, chosen, stamp)
    if added:
        await asyncio.to_thread(rebuild_hdhr_playlist)
    return added
