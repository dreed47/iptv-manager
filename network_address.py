"""The address that players use to reach this app.

HDHR_ADVERTISE_HOST in .env always wins. Without it, the app takes the home network address from the
first page someone opens in a browser, and keeps it. A container can't see that address by itself.
"""
import ipaddress
import logging
import re
import urllib.parse

import config
from models import Item, SessionLocal, get_app_config, set_app_config

logger = logging.getLogger(__name__)

SETTING = "advertise_host"
_HOME_NETWORKS = [ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")]
_HOST_NAME = re.compile(r"(?=.{1,253}$)[a-z0-9]([a-z0-9-]{0,62})(\.[a-z0-9]([a-z0-9-]{0,62}))*", re.IGNORECASE)


def is_automatic() -> bool:
    return not config.HDHR_ADVERTISE_HOST_SET


def is_known() -> bool:
    """A person or an earlier visit settled the address."""
    if not is_automatic() or config.HDHR_ADVERTISE_HOST != config.FALLBACK_HOST:
        return True
    with SessionLocal() as db:
        return get_app_config(db, SETTING) is not None


def home_address(host_header: str | None) -> str | None:
    """The home network address in a Host header, or None.

    Names are refused: a web page on the internet can send its own name here.
    """
    try:
        host = urllib.parse.urlsplit(f"//{host_header or ''}").hostname
        address = ipaddress.IPv4Address(host or "")
    except ValueError:
        return None
    return str(address) if any(address in network for network in _HOME_NETWORKS) else None


def clean(text: str) -> str | None:
    """The host in what a person typed, such as 192.168.1.50 or http://192.168.1.50:5005/."""
    text = text.strip()
    try:
        host = urllib.parse.urlsplit(text if "://" in text else f"//{text}").hostname or ""
    except ValueError:
        return None
    if re.fullmatch(r"[0-9.]+", host):
        try:
            address = ipaddress.IPv4Address(host)
        except ValueError:
            return None
        return None if address.is_unspecified or address.is_multicast else str(address)
    return host if _HOST_NAME.fullmatch(host) else None


def load() -> None:
    """Use the kept address. Called once at start."""
    if not is_automatic():
        return
    with SessionLocal() as db:
        kept = get_app_config(db, SETTING)
        if kept is None and db.query(Item).first():
            # Set up before this feature. Players know the old address, so it stays until a person changes it.
            kept = config.FALLBACK_HOST
            set_app_config(db, SETTING, kept)
    if kept:
        config.set_advertised_host(kept)


def save(host: str) -> None:
    with SessionLocal() as db:
        set_app_config(db, SETTING, host)
    config.set_advertised_host(host)
    logger.info("Players now use the address %s", config.ADVERTISED_BASE_URL)


def learn(host_header: str | None) -> None:
    """Keep the address of the first page opened from the home network."""
    if is_known():
        return
    address = home_address(host_header)
    if not address:
        return
    save(address)


def question(host_header: str | None) -> dict | None:
    """What the dashboard asks about the address, or None when all is well."""
    if not is_automatic():
        return None
    opened = home_address(host_header)
    known = is_known()
    if known and (opened is None or home_address(config.HDHR_ADVERTISE_HOST) in (None, opened)):
        return None  # a kept name or 127.0.0.1 was somebody's choice
    return {"known": known, "current": config.HDHR_ADVERTISE_HOST, "suggested": opened or ""}
