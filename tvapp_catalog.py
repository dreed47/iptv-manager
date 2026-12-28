"""Finds titles in the provider's catalog: ones from outside lists, such as "popular on Netflix", or by a few words.

Catalog names carry a tag for where a copy comes from: "NF - Klaus (2019)", "4K-A+ - Severance (2022) (US)",
"EN-TOP - 10. Heat (1995)". Copies tagged with a streaming service are the English ones. One tag is adult films,
so nothing outside the tags below is ever offered to the TV app.
"""
import re
import sqlite3
import unicodedata

SERVICE_TAGS = {"netflix": "NF", "prime": "AMZ", "apple": "A+", "disney": "D+", "hulu": "", "max": "MAX"}
_HD = ("NF", "AMZ", "A+", "D+", "MAX", "P+", "PCOK", "EN", "EN-TOP", "TOP")
_4K = ("4K-NF", "4K-AMZ", "4K-A+", "4K-D+", "4K-MAX", "4K-EN", "4K-TOP")
# IPTV Me's language setting offers the same ones (LANGUAGES in its store.py)
OTHER_LANGUAGES = ("es", "fr", "de", "it", "pt", "nl", "pl", "tr")
TAGS = {"en": frozenset(_HD + _4K)} | {
    code: frozenset(shape.format(code.upper()) for shape in ("{}", "{}-TOP", "4K-{}", "{}-4K")) for code in OTHER_LANGUAGES
}
_LANGUAGE_OF = {tag: code for code, tags in TAGS.items() for tag in tags}

# Words people leave out or add without noticing. The "s" is from "Mandy s", typed without the apostrophe.
_SMALL_WORDS = frozenset(("a", "an", "and", "of", "s", "the"))
_TOGETHER = 5                           # letters, before words typed as one count as the same

_TAG = re.compile(r"\s*([A-Z0-9+-]{1,12})\s+-\s*")
_RANK = re.compile(r"^\d{1,3}\.\s+(?=\S)")
_COUNTRY = re.compile(r"\s*\(([A-Z]{2})\)\s*$")
_YEAR = re.compile(r"\s*\(((?:19|20)\d\d)\)\s*$")


def language_of(name: str) -> str | None:
    """The language a catalog name's tag stands for, such as "en", or None when it isn't one offered here."""
    match = _TAG.match(name or "")
    return _LANGUAGE_OF.get(match[1]) if match else None


def split_name(name: str) -> dict | None:
    """The tag, title, year and country in a catalog name, or None when the tag isn't a language offered here."""
    if not language_of(name):
        return None
    match = _TAG.match(name)
    tag, title = match[1], name[match.end():].strip()
    if tag.endswith("TOP"):
        title = _RANK.sub("", title)
    found = {"country": None, "year": None}
    for _ in range(2):                  # usually "(2022) (US)", now and then the other way around
        for key, pattern in (("country", _COUNTRY), ("year", _YEAR)):
            end = pattern.search(title)
            if end and found[key] is None and end.start() > 0:
                found[key], title = end[1], title[:end.start()]
    return {"tag": tag, "is_4k": tag.startswith("4K-") or tag.endswith("-4K"), "title": " ".join(title.split()), **found}


def plain(title: str) -> str:
    """"Pokémon: Let's Go!" and "Pokemon - Lets Go" are the same title."""
    text = unicodedata.normalize("NFKD", (title or "").replace("&", " and "))
    text = "".join(c for c in text if not unicodedata.combining(c) and c not in "'’‘`")
    # \w keeps other alphabets, so a title in one of them never becomes empty and matches everything
    return " ".join(re.sub(r"[\W_]+", " ", text.lower()).split())


def _choose(copies: list[dict], want: dict, tag: str, picked: set[int]) -> dict | None:
    """The best copy: one already in the library, then this service's own, then any other. Regular HD beats 4K."""
    year, countries = want.get("year"), want.get("countries") or []
    dated = [c for c in copies if c["year"]]
    fits = []
    for copy in copies:
        own = bool(tag) and copy["tag"] in (tag, "4K-" + tag)
        if copy["year"]:
            if year and abs(int(copy["year"]) - year) > 1:
                continue
        elif copy["country"] and countries and copy["country"] not in countries:
            continue                    # "Ghosts (GB)" is not the American one
        elif dated and not own:
            continue                    # there are several titles by this name, and nothing says which one this is
        exact = bool(copy["year"]) and int(copy["year"]) == year
        fits.append((copy["id"] not in picked, copy["is_4k"], not exact, not own, copy["tag"].endswith("TOP"), copy["id"], copy))
    if not fits:
        return None
    fits.sort(key=lambda fit: fit[:-1])
    best = fits[0][-1]
    sharp = next((fit[-1]["id"] for fit in sorted(fits, key=lambda f: (f[2], f[3], f[5])) if fit[-1]["is_4k"]), None)
    return {
        "id": str(best["id"]),
        "is_4k": best["is_4k"],
        "id_4k": str(sharp) if sharp and not best["is_4k"] else None,
        "picked": best["id"] in picked,
    }


def find(db_path: str, wanted: list[dict], picked: dict[str, set[int]], language: str = "en") -> list[dict | None]:
    """One answer per wanted {kind, title, year, service, countries}, in the same order. Reads the catalog once."""
    names = {(want["kind"], plain(want["title"])) for want in wanted}
    copies: dict[tuple, list[dict]] = {}
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        for number, name, kind in con.execute("SELECT stream_id, name, stream_type FROM streams"):
            parts = split_name(name) if language_of(name) == language else None
            if parts:
                key = (kind, plain(parts["title"]))
                if key in names:
                    copies.setdefault(key, []).append({"id": number, **parts})
    finally:
        con.close()
    return [
        _choose(copies.get((want["kind"], plain(want["title"])), []), want,
                SERVICE_TAGS.get(want.get("service") or "", ""), picked.get(want["kind"], set()))
        for want in wanted
    ]


def _groups(copies: list[dict]) -> list[list[dict]]:
    """Copies of one title, split by year. A copy without a year goes with the others when they agree on one."""
    years: dict[str, list[dict]] = {}
    undated: dict[str | None, list[dict]] = {}
    for copy in copies:
        if copy["year"]:
            years.setdefault(copy["year"], []).append(copy)
        else:
            undated.setdefault(copy["country"], []).append(copy)
    if len(years) == 1 and len(undated) <= 1:
        return [next(iter(years.values())) + [c for group in undated.values() for c in group]]
    if not years and None in undated and len(undated) == 2:
        return [[c for group in undated.values() for c in group]]
    return [*years.values(), *undated.values()]


# Reading every name takes a second or two, so the last list is kept: {(db_path, kind, language): (stamp, titles)}
_read: dict[tuple, tuple] = {}


def _titles(db_path: str, kind: str, language: str, stamp: tuple | None) -> list[tuple[str, dict]]:
    """Every (plain title, copy) in a language. `stamp` names the state of the catalog; without one nothing is kept."""
    place = (db_path, kind, language)
    kept = _read.get(place)
    if stamp and kept and kept[0] == stamp:
        return kept[1]
    titles = []
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        for number, name, logo in con.execute("SELECT stream_id, name, logo FROM streams WHERE stream_type = ?", (kind,)):
            parts = split_name(name) if language_of(name) == language else None
            if parts:
                titles.append((plain(parts["title"]), {"id": number, "logo": logo, **parts}))
    finally:
        con.close()
    if stamp:
        for old in [other for other in list(_read) if other[1] == kind]:
            _read.pop(old, None)
        _read[place] = (stamp, titles)
    return titles


def _slips(typed: str, word: str) -> int | None:
    """How many letters are wrong in a typed word, or None when it is another word. Short words and numbers must be right."""
    most = 0 if len(typed) < 5 or not typed.isalpha() else 1 if len(typed) < 8 else 2
    if word.startswith(typed):
        return 0
    if not most or word[0] != typed[0] or abs(len(word) - len(typed)) > most:
        return None
    before, row = [], list(range(len(word) + 1))
    for i, letter in enumerate(typed, 1):
        older, before, row = before, row, [i]
        for j, other in enumerate(word, 1):
            cost = min(before[j] + 1, row[j - 1] + 1, before[j - 1] + (letter != other))
            if i > 1 and j > 1 and letter == word[j - 2] and typed[i - 2] == other:
                cost = min(cost, older[j - 2] + 1)      # two letters that changed places
            row.append(cost)
    return row[-1] if row[-1] <= most else None


def _nearly(typed: list[str], keys: set[str]) -> dict[str, int]:
    """Plain titles that fit when a few letters are wrong: {title: how many}.

    When none does, and at least three words were typed, one of the words may be another one altogether.
    """
    every = {word for key in keys for word in key.split()}
    fits: dict[str, tuple[int, int]] = dict.fromkeys(keys, (0, 0))      # words that don't fit, wrong letters
    spare = int(len(typed) >= 3)
    for wanted in typed:
        near = {word: slips for word in every if (slips := _slips(wanted, word)) is not None}
        left = {}
        for key, (missed, so_far) in fits.items():
            slips = [near[word] for word in key.split() if word in near]
            if slips:
                left[key] = (missed, so_far + min(slips))
            elif missed < spare:
                left[key] = (missed + 1, so_far)
        fits = left
    fewest = min((missed for missed, _ in fits.values()), default=0)
    return {key: slips for key, (missed, slips) in fits.items() if missed == fewest}


def _fitting(typed: str, keys: set[str]) -> dict[str, int]:
    """Plain titles for the words typed, and how wrong each one is. Each try is more forgiving, and only follows when the last found nothing."""
    words = typed.split()
    if fits := {key: 0 for key in keys if all(" " + word in " " + key for word in words)}:
        return fits
    telling = [word for word in words if word not in _SMALL_WORDS] or words
    together = typed.replace(" ", "")
    if fits := {
        key: 0 for key in keys
        if all(" " + word in " " + key for word in telling)
        or len(together) >= _TOGETHER and key.replace(" ", "").startswith(together)     # "spiderman" is "Spider-Man"
    }:
        return fits
    return _nearly(telling, keys)


def search(db_path: str, text: str, kind: str, picked: set[int], language: str = "en", limit: int = 60,
           stamp: tuple | None = None) -> list[dict]:
    """Titles with a word starting with each word typed, best match first. Copies of one title become one entry.

    When nothing fits, the small words no longer count, and after that a few letters may be wrong.
    """
    typed = plain(text)
    if not typed:
        return []
    every = _titles(db_path, kind, language, stamp)
    fits = _fitting(typed, {key for key, _ in every})
    titles: dict[str, list[dict]] = {}
    for key, copy in every:
        if key in fits:
            titles.setdefault(key, []).append(copy)
    found = []
    for key, copies in titles.items():
        for group in _groups(copies):
            best = min(group, key=lambda c: (c["id"] not in picked, c["is_4k"], not c["year"], c["tag"].endswith("TOP"), c["id"]))
            sharp = next((c["id"] for c in sorted(group, key=lambda c: c["id"]) if c["is_4k"]), None)
            year = best["year"] or next((c["year"] for c in group if c["year"]), None)
            found.append(((fits[key], key != typed, not key.startswith(typed), best["id"] not in picked, -int(year or 0), key, best["id"]), {
                "id": str(best["id"]),
                "title": best["title"],
                "year": year,
                "country": best["country"],
                "is_4k": best["is_4k"],
                "id_4k": str(sharp) if sharp and not best["is_4k"] else None,
                "picked": best["id"] in picked,
                "logo": best["logo"] or next((c["logo"] for c in group if c["logo"]), None),
            }))
    found.sort(key=lambda entry: entry[0])
    return [entry for _, entry in found[:limit]]
