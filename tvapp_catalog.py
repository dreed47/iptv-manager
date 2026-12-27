"""Finds titles from outside lists, such as "popular on Netflix", in the provider's catalog.

Catalog names carry a tag for where a copy comes from: "NF - Klaus (2019)", "4K-A+ - Severance (2022) (US)",
"EN-TOP - 10. Heat (1995)". Copies tagged with a streaming service are the English ones. One tag is adult films,
so nothing outside these lists is ever offered to the TV app.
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
