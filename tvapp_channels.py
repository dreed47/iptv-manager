"""Finding a provider's live channel by name for the iptv-me TV app.

A provider lists the same channel many times, as "US: CNN HD", "PRIME: CNN ᴿᴬᵂ" and "FR: CNN ◉ 4K". Here
those become one entry per country, with the copy that plays best in front. Channels for people who speak
another language, headings and adult channels are left out.
"""
import re
import sqlite3
import unicodedata

from streaming import alternates
from tvapp_catalog import _fitting, plain

# The tags of each language, nearest first. The same languages as TAGS in tvapp_catalog.
COUNTRIES = {
    "en": ("US", "EN", "CA", "UK", "IE", "AU", "NZ"),
    "es": ("ES", "MX", "LA", "ARG", "CO", "CL", "PE"),
    "fr": ("FR", "BE/FR", "CA FR", "BE", "CH", "LU"),
    "de": ("DE", "AT", "CH"),
    "it": ("IT", "CH"),
    "pt": ("PT", "BR"),
    "nl": ("NL", "BE"),
    "pl": ("PL",),
    "tr": ("TR",),
}
_SAME = {"USA": "US", "ENGLISH": "EN", "CA EN": "CA", "GB": "UK"}
# Two letters are nearly always a country. These are not.
_NOT_COUNTRIES = frozenset(("TV", "GO", "RK"))
_OTHER_LANGUAGES = frozenset((
    "ARG", "AFR", "HINDI", "TAMIL", "PUNJABI", "TELUGU", "MALAYALAM", "KANNADA", "GUJARATI", "BENGALI",
    "MARATHI", "URDU", "BAN", "PAK", "SRI", "NIG", "GHA", "ETH", "SOM", "UGA", "ARM", "EXYU", "EX-YU", "CABEL", "LATINO",
    "ARABIC", "KURDISH", "OSN", "STC", "MEO", "JOYN",
))
_ADULT_TAG = re.compile(r"\b(XXX|ADULTS?|18\+)", re.IGNORECASE)
_ADULT_NAME = re.compile(r"\b(XXX|EROTIC\w*|PORN\w*|PLAYBOY|HUSTLER|BRAZZERS|PENTHOUSE|DORCEL|REDLIGHT|FOR ADULTS)\b", re.IGNORECASE)
_TAG = re.compile(r"\s*([^:|]{1,12}?)\s*[:|]\s*(?=\S)")
# One show or game on one day. A finished one says so, and the others are gone before anyone could keep them.
_ONE_DAY = re.compile(r"\s*end(ed)?\s*\||.*(\(20\d\d-\d\d-\d\d|@ [a-z]{3} \d|\d\d/\d\d \d\d:\d\d)", re.IGNORECASE)
_SHARPNESS = {"HD": 0, "FHD": 0, "1080P": 0, "720P": 0, "": 1, "HEVC": 2, "H265": 2, "RAW": 3, "SD": 4, "LQ": 5,
              "4K": 6, "UHD": 6, "2160P": 6, "3840P": 6, "8K": 7}

# Reading every name takes a second or two, so each provider's last list is kept: {db_path: (stamp, channels)}
_read: dict[str, tuple] = {}


def split_name(name: str) -> dict | None:
    """"US: CNN ᴿᴬᵂ" is the channel "CNN" with the tag "US" and the sharpness RAW. None for a heading or something shown once."""
    name = (name or "").split('" ')[0]
    if "##" in name or name.lstrip().startswith("#") or _ONE_DAY.match(name):
        return None
    tag = ""
    if match := _TAG.match(name):
        tag, name = match.group(1).upper(), name[match.end():]
    words, marks = [], []
    for word in name.split():
        if any(unicodedata.category(c) == "Lm" or unicodedata.decomposition(c).startswith("<super>") for c in word):
            marks.append(unicodedata.normalize("NFKC", word).upper())
        elif word != "◉":
            words.append(word)
    # A raised "ᴿᴬᵂ" is a mark, but the last word of "WWE RAW" is not
    while len(words) > 1 and (last := words[-1].upper().strip("()")) in _SHARPNESS and last != "RAW":
        marks.append(words.pop().upper().strip("()"))
    known = [_SHARPNESS[mark] for mark in marks if mark in _SHARPNESS]
    title = " ".join(words)
    return {"tag": tag, "title": title, "sharpness": max(known, default=1)} if plain(title) else None


def _place(tag: str, language: str) -> int | None:
    """How near a tag is to a language, 0 for the nearest. None when it is for people who speak another one."""
    near, tag = COUNTRIES[language], _SAME.get(tag, tag)
    if tag == "EN" and language != "en":
        return None
    if tag in near:
        return near.index(tag)
    first = re.split(r"[\s/-]", tag)[0]
    if first in near:
        return near.index(first)
    if first in _OTHER_LANGUAGES or (len(first) == 2 and first.isalpha() and first not in _NOT_COUNTRIES):
        return None
    return len(near)        # a package, such as "PRIME", or no tag at all


def _key(title: str) -> str:
    """The plain title to compare. "ESPN2" is the same as "ESPN 2"."""
    return re.sub(r"(?<=[a-z])(?=\d)|(?<=\d)(?=[a-z])", " ", plain(title))


def _channels(db_path: str, stamp: tuple | None) -> list[dict]:
    """Every live channel that may be offered. `stamp` names the state of the index; without one nothing is kept."""
    kept = _read.get(db_path)
    if stamp and kept and kept[0] == stamp:
        return kept[1]
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        rows = con.execute("SELECT name, group_title, url, logo FROM channels").fetchall()
    finally:
        con.close()
    channels = []
    for name, group, url, logo in rows:
        match = alternates._URL.match(url or "")
        parts = split_name(name) if match else None
        if not parts or _ADULT_TAG.search(f"{parts['tag']} {group}") or _ADULT_NAME.search(name):
            continue
        channels.append({"id": match.group(2), "name": name, "key": _key(parts["title"]), "logo": logo, **parts})
    if stamp:
        _read[db_path] = (stamp, channels)
    return channels


def _shown(channel: dict) -> dict:
    return {"id": channel["id"], "name": channel["name"], "title": channel["title"],
            "tag": _SAME.get(channel["tag"], channel["tag"]), "logo": channel["logo"]}


def search(db_path: str, text: str, language: str = "en", limit: int = 40, stamp: tuple | None = None) -> list[dict]:
    """Channels with a word starting with each word typed, best match first. As forgiving as the search for titles."""
    typed = _key(text)
    if not typed:
        return []
    offered = [(place, channel) for channel in _channels(db_path, stamp)
               if (place := _place(channel["tag"], language)) is not None]
    fits = _fitting(typed, {channel["key"] for _, channel in offered})
    copies: dict[str, list[tuple[int, dict]]] = {}
    for place, channel in offered:
        if channel["key"] in fits:
            copies.setdefault(channel["key"], []).append((place, channel))
    package = len(COUNTRIES[language])
    found = []
    for key, same in copies.items():
        # A package doesn't say which country it is for, so its copy goes with the nearest country that has one
        nearest = min(place for place, _ in same)
        countries: dict[int, list[dict]] = {}
        for place, channel in same:
            countries.setdefault(nearest if place == package else place, []).append((place, channel))
        for place, group in countries.items():
            _, best = min(group, key=lambda copy: (copy[0], copy[1]["sharpness"], int(copy[1]["id"])))
            found.append(((fits[key], key != typed, place == package, not key.startswith(typed), place, key), best))
    found.sort(key=lambda entry: entry[0])
    return [_shown(best) for _, best in found[:limit]]


def current(db_path: str, wanted: list[dict], stamp: tuple | None = None) -> list[dict | None]:
    """Where channels kept by {"id", "name"} are today. A provider can give a channel another number.

    The same number with the same channel name comes first, then the same full name, then another copy with
    the same tag. None when the provider no longer has the channel.
    """
    channels = _channels(db_path, stamp)
    numbers: dict[str, dict] = {}
    names: dict[str, dict] = {}
    copies: dict[tuple[str, str], list[dict]] = {}
    for channel in channels:
        numbers.setdefault(channel["id"], channel)
        names.setdefault(channel["name"], channel)
        copies.setdefault((channel["tag"], channel["key"]), []).append(channel)
    found = []
    for want in wanted:
        parts = split_name(want["name"])
        place = (parts["tag"], _key(parts["title"])) if parts else None
        there = numbers.get(want["id"])
        if there and (there["name"] == want["name"] or (there["tag"], there["key"]) == place):
            found.append(_shown(there))
            continue
        other = names.get(want["name"]) or min(
            copies.get(place, []), key=lambda c: (c["sharpness"], int(c["id"])), default=None)
        found.append(_shown(other) if other else None)
    return found
