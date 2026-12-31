"""Sets up IPTV Me when both apps were installed together: where this app is, and who watches.

IPTV_ME_URL is set by one-install/compose.yml. Without it, nothing here does anything.
"""
import logging

import requests

import config
import network_address
from models import SessionLocal, get_app_config, set_app_config

logger = logging.getLogger(__name__)
NEW_PROFILE = "Me"
GIVEN = "iptv_me_given_address"     # the address this app gave, so a later change can follow it


def tv_address() -> str:
    """What a person types on the TV to reach IPTV Me. The TV app adds the usual port itself."""
    host = config.HDHR_ADVERTISE_HOST
    return host if config.IPTV_ME_PORT == "5110" else f"{host}:{config.IPTV_ME_PORT}"


def page_address() -> str:
    return f"http://{config.HDHR_ADVERTISE_HOST}:{config.IPTV_ME_PORT}"


def _people() -> list[dict]:
    reply = requests.get(f"{config.IPTV_ME_URL}/api/people", timeout=10)
    reply.raise_for_status()
    return [{"id": p["id"], "name": p["name"], "kids": bool(p["kids"])} for p in reply.json()["people"]]


def _only_me(people: list[dict]) -> bool:
    """A new IPTV Me has one profile, which it made itself."""
    return len(people) == 1 and people[0]["name"] == NEW_PROFILE


def needs_people() -> bool:
    """True when IPTV Me is here and nobody has said yet who watches."""
    if not config.IPTV_ME_URL:
        return False
    try:
        return _only_me(_people())
    except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
        logger.warning("IPTV Me did not say who watches: %s", exc)
        return False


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
