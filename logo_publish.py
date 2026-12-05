"""Publish a saved logo into the cached guide and onto Jellyfin.

Saving a file does not rebuild the guide. Jellyfin reads that guide, and it
does not replace a picture already on a channel. This does both at save time.
"""
import base64
import json
import logging
import os
import re
import urllib.request

import logos

logger = logging.getLogger(__name__)


def xml_attr(url: str) -> str:
    return url.replace("&", "&amp;").replace('"', "&quot;")


def patch_epg_icon(number: str, icon_url: str, epg_path: str) -> bool:
    if not logos.valid_number(number) or not icon_url or not os.path.isfile(epg_path):
        return False
    text = open(epg_path, encoding="utf-8").read()
    pattern = rf'(<lcn>{re.escape(number)}</lcn>\s*<icon src=")[^"]*(")'
    new, count = re.subn(pattern, rf"\1{xml_attr(icon_url)}\2", text, count=1)
    if count != 1:
        return False
    tmp = epg_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        handle.write(new)
    os.replace(tmp, epg_path)
    return True


def content_type(path: str) -> str:
    ext = os.path.splitext(path)[1].lower()
    return {
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".png": "image/png",
        ".webp": "image/webp",
    }.get(ext, "image/jpeg")


def playlist_logo(number: str, m3u_path: str) -> str:
    if not logos.valid_number(number) or not os.path.isfile(m3u_path):
        return ""
    lines = open(m3u_path, encoding="utf-8", errors="replace").read().splitlines()
    for line in lines:
        if not line.startswith("#EXTINF"):
            continue
        chno = re.search(r'tvg-chno="([^"]*)"', line)
        if not chno or chno.group(1) != str(number):
            continue
        logo = re.search(r'tvg-logo="([^"]*)"', line)
        return logo.group(1) if logo else ""
    return ""


def push_jellyfin(number: str, data: bytes, ctype: str) -> str:
    base = os.environ.get("JELLYFIN_URL", "").rstrip("/")
    token = os.environ.get("JELLYFIN_TOKEN", "")
    if not base or not token or not data:
        return "skipped"
    auth = (
        'MediaBrowser Client="zed", Device="zed", DeviceId="zed-livetv", '
        f'Version="12.4.0", Token="{token}"'
    )
    try:
        req = urllib.request.Request(
            base + "/LiveTv/Channels?Limit=300",
            headers={"Authorization": auth},
        )
        channels = json.load(urllib.request.urlopen(req, timeout=20))["Items"]
        item = next((ch for ch in channels if str(ch.get("Number")) == str(number)), None)
        if not item:
            return "no channel"
        post = urllib.request.Request(
            base + "/Items/" + item["Id"] + "/Images/Primary",
            data=base64.b64encode(data),
            headers={"Authorization": auth, "Content-Type": ctype},
            method="POST",
        )
        return "pushed " + str(urllib.request.urlopen(post, timeout=30).status)
    except Exception as exc:
        logger.warning("Jellyfin logo push failed for %s: %s", number, type(exc).__name__)
        return "failed"


def publish(number: str, icon_url: str, image: bytes | None, ctype: str, epg_path: str) -> None:
    patched = patch_epg_icon(number, icon_url, epg_path) if icon_url else False
    pushed = push_jellyfin(number, image or b"", ctype) if image else "no image"
    logger.info("logo %s epg=%s jellyfin=%s", number, patched, pushed)


def sync_number(number: str, base_url: str, epg_path: str, m3u_path: str) -> None:
    path = logos.find_override(number)
    if path:
        url = logos.override_url(number, base_url) or ""
        publish(number, url, open(path, "rb").read(), content_type(path), epg_path)
        return
    url = playlist_logo(number, m3u_path)
    image = b""
    if url:
        try:
            image = urllib.request.urlopen(url, timeout=20).read()
        except Exception:
            image = b""
    publish(number, url, image or None, content_type(url), epg_path)
