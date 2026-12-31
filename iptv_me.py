"""Sets up IPTV Me when both apps were installed together: where this app is, who watches, the first
favorites, the key for the streaming rows and the teams.

IPTV_ME_URL is set by one-install/compose.yml. Without it, nothing here does anything.
"""
import logging
from urllib.parse import quote

import requests

import config
import network_address
from models import SessionLocal, get_app_config, set_app_config

logger = logging.getLogger(__name__)
NEW_PROFILE = "Me"
GIVEN = "iptv_me_given_address"     # the address this app gave, so a later change can follow it
FILLED = "iptv_me_first_favorites"  # set once, so a favorite somebody removes never comes back
FIRST_FAVORITES = 12


def tv_address() -> str:
    """What a person types on the TV to reach IPTV Me. The TV app adds the usual port itself."""
    host = config.HDHR_ADVERTISE_HOST
    return host if config.IPTV_ME_PORT == "5110" else f"{host}:{config.IPTV_ME_PORT}"


def page_address() -> str:
    return f"http://{config.HDHR_ADVERTISE_HOST}:{config.IPTV_ME_PORT}"


def has_page() -> bool:
    """Whether IPTV Me's page is at its address. An app that was installed separately has to answer there first."""
    if config.IPTV_ME_URL:
        return True
    try:
        reply = requests.get(f"{page_address()}/api/people", timeout=2, allow_redirects=False)
        return reply.status_code == 200 and isinstance(reply.json()["people"], list)
    except (requests.RequestException, ValueError, KeyError, TypeError):
        return False


def _people(timeout: int = 10) -> list[dict]:
    reply = requests.get(f"{config.IPTV_ME_URL}/api/people", timeout=timeout)
    reply.raise_for_status()
    return [{"id": p["id"], "name": p["name"], "kids": bool(p["kids"])} for p in reply.json()["people"]]


def _only_me(people: list[dict]) -> bool:
    """A new IPTV Me has one profile, which it made itself."""
    return len(people) == 1 and people[0]["name"] == NEW_PROFILE


def overview() -> dict | None:
    """What IPTV Me already knows, for the setup pages. None when it isn't here or doesn't answer."""
    if not config.IPTV_ME_URL:
        return None
    try:
        people = _people(timeout=4)
        answers = {}
        for name in ("tmdb", "settings"):
            reply = requests.get(f"{config.IPTV_ME_URL}/api/{name}", timeout=4)
            reply.raise_for_status()
            answers[name] = reply.json()
        teams = {sport: list(codes) for sport, codes in answers["settings"]["teams"].items()}
        return {"people": people, "only_me": _only_me(people), "key": bool(answers["tmdb"]["set"]),
                "chosen": teams, "teams": sum(len(codes) for codes in teams.values())}
    except (requests.RequestException, ValueError, KeyError, TypeError, AttributeError) as exc:
        logger.warning("IPTV Me did not say what is set up: %s", exc)
        return None


def add_people(wanted: list[dict]) -> str:
    """Make a profile for each {"name", "kids"}. The first adult takes over the profile IPTV Me made.

    Returns what went wrong, in words for the page. Sending the same people again is safe.
    """
    api = f"{config.IPTV_ME_URL}/api/people"
    try:
        there = _people()
        spare = there[0]["id"] if _only_me(there) else None
        have = {p["name"].casefold(): p["kids"] for p in there}
        for person in wanted:
            name, kids = " ".join(person["name"].split()), person["kids"]
            if have.get(name.casefold()) == kids:
                spare = None if name.casefold() == NEW_PROFILE.casefold() else spare
                continue
            if spare is not None and not kids:
                reply = requests.put(f"{api}/{spare}", json={"name": name}, timeout=10)
                spare = None
            else:
                reply = requests.post(api, json={"name": name, "kids": kids}, timeout=10)
            if reply.status_code == 422:
                detail = reply.json().get("detail")
                return f"{detail}." if isinstance(detail, str) else f"IPTV Me can't use the name {name}."
            reply.raise_for_status()
            have[name.casefold()] = kids
    except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
        logger.warning("IPTV Me did not take the profiles: %s", exc)
        return "IPTV Me doesn't answer. Try again in a minute, or choose Skip and add people later."
    return ""


def first_favorites(numbers: list[str]) -> None:
    """Once: the first channels picked in setup become the first adult's favorites, so Home on the TV isn't empty."""
    if not numbers:
        return
    api = config.IPTV_ME_URL
    try:
        with SessionLocal() as db:
            if get_app_config(db, FILLED):
                return
        person = next((p["id"] for p in _people() if not p["kids"]), None)
        if person is None:
            return
        reply = requests.get(f"{api}/api/favorites", params={"person": person}, timeout=10)
        reply.raise_for_status()
        if not reply.json()["channels"]:
            for number in numbers[:FIRST_FAVORITES]:
                requests.put(f"{api}/api/channels/{quote(number, safe='')}", params={"person": person},
                             json={"favorite": True}, timeout=10).raise_for_status()
    except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
        logger.warning("IPTV Me did not take the first favorites: %s", exc)
        return
    with SessionLocal() as db:
        set_app_config(db, FILLED, "1")


def save_key(key: str) -> str:
    """Give IPTV Me the TMDB key, which tests it first. Returns what went wrong, in words for the page. Never log the key."""
    try:
        reply = requests.put(f"{config.IPTV_ME_URL}/api/tmdb", json={"key": key}, timeout=30)
        if reply.status_code in (409, 422):
            detail = reply.json().get("detail")
            return detail if isinstance(detail, str) else "That doesn't look like an API key."
        reply.raise_for_status()
    except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
        logger.warning("IPTV Me did not take the TMDB key: %s", type(exc).__name__)
        return "IPTV Me doesn't answer. Try again in a minute, or choose Skip and add the key later."
    return ""


def sports() -> list[dict]:
    """The teams to choose from, by sport. Empty when IPTV Me isn't here or doesn't answer."""
    if not config.IPTV_ME_URL:
        return []
    try:
        reply = requests.get(f"{config.IPTV_ME_URL}/api/sports", timeout=10)
        reply.raise_for_status()
        return [{"key": key, "name": sport["name"], "teams": sorted(sport["teams"].items(), key=lambda team: team[1])}
                for key, sport in reply.json().items()]
    except (requests.RequestException, ValueError, KeyError, TypeError, AttributeError) as exc:
        logger.warning("IPTV Me did not send its teams: %s", exc)
        return []


def add_teams(wanted: list[dict]) -> str:
    """Add each {"sport", "team"} to the favorite teams. Returns what went wrong, in words for the page. Safe to repeat."""
    try:
        for team in wanted:
            path = f"{quote(team['sport'], safe='')}/{quote(team['team'], safe='')}"
            requests.put(f"{config.IPTV_ME_URL}/api/teams/{path}", timeout=10).raise_for_status()
    except requests.RequestException as exc:
        logger.warning("IPTV Me did not take the teams: %s", exc)
        return "IPTV Me didn't save the teams. Try again in a minute, or choose Skip and pick them later on the TV."
    return ""


def connect() -> bool:
    """Give IPTV Me this app's address. An address that a person entered there always stays.

    True when IPTV Me has an address, whoever entered it.
    """
    if not config.IPTV_ME_URL or not network_address.is_known():
        return False
    source, address = f"{config.IPTV_ME_URL}/api/source/manager", config.ADVERTISED_BASE_URL
    try:
        reply = requests.get(source, timeout=10)
        reply.raise_for_status()
        saved = reply.json()["address"]
        with SessionLocal() as db:
            given = get_app_config(db, GIVEN)
        if saved == address or (saved and saved != given):
            return True
        requests.put(source, json={"address": address, "inside": config.IPTV_ME_INSIDE_URL}, timeout=30).raise_for_status()
    except (requests.RequestException, ValueError, KeyError) as exc:
        logger.warning("IPTV Me did not take this app's address: %s", exc)
        return False
    with SessionLocal() as db:
        set_app_config(db, GIVEN, address)
    logger.info("IPTV Me now uses %s", address)
    return True
