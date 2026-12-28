"""
provider_login.py — keep saved stream addresses working after a provider login changes.

Every address an Xtream provider hands out holds the login (`{server}/live/{user}/{password}/{id}.ts`),
and the playlists on disk are full of them. When a login or server address is edited, those addresses
must follow, or every channel fails until the lists are fetched and built again. Swapping the text in
place needs no fetch and can't add, drop or renumber a channel, so Plex and Jellyfin notice nothing.
"""
import logging
import os
import threading
from typing import NamedTuple

import config
from m3u_service import HDHR_PLAYLIST_FILENAME

logger = logging.getLogger(__name__)

_LOCK = threading.Lock()  # one swap at a time, so two quick saves can't mix


class Login(NamedTuple):
    server_url: str
    username: str
    password: str

    @classmethod
    def of(cls, item) -> "Login":
        return cls((item.server_url or "").rstrip("/"), item.username or "", item.user_pass or "")

    @property
    def segment(self) -> str:
        return f"/{self.username}/{self.password}/"


def swap_url(url: str, old: Login, new: Login) -> str:
    """The same address with the new login. Addresses that don't hold the old login come back unchanged."""
    if old.segment not in url:
        return url
    url = url.replace(old.segment, new.segment, 1)
    if old.server_url and url.startswith(old.server_url + "/"):
        url = new.server_url + url[len(old.server_url):]
    return url


def _swap_file(path: str, old: Login, new: Login, item_id: int) -> int:
    """Rewrite one playlist. Returns how many addresses changed."""
    try:
        before = os.stat(path)
    except FileNotFoundError:
        return 0
    tmp = path + ".login.tmp"
    changed = 0
    owner = f'x-item-id="{item_id}"'
    skip = False  # the shared list also holds other providers' channels
    try:
        # surrogateescape and newline="" keep every other byte exactly as it was
        with open(path, encoding="utf-8", errors="surrogateescape", newline="") as src, \
                open(tmp, "w", encoding="utf-8", errors="surrogateescape", newline="") as dst:
            for line in src:
                if line.startswith("#"):
                    if line.startswith("#EXTINF"):
                        skip = 'x-item-id="' in line and owner not in line
                elif not skip:
                    swapped = swap_url(line, old, new)
                    changed += swapped != line
                    line = swapped
                dst.write(line)
        if changed:
            # Keep the age, which decides when the next fetch is due. The extra second tells the
            # caches that watch this file that it changed, even when its size is the same.
            os.utime(tmp, ns=(before.st_atime_ns, before.st_mtime_ns + 1_000_000_000))
            os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    return changed


def apply_change(item_id: int, old: Login, new: Login) -> bool:
    """Move the saved lists and the addresses held in memory to the new login. False if a list failed."""
    if old == new or not old.username or not old.password:
        return True
    from hdhomerun_routes import swap_channel_urls
    from xtream_server_routes import swap_cached_urls

    # The live list first: it is small, and it is the one a viewer notices.
    names = [HDHR_PLAYLIST_FILENAME] + [f"{kind}_playlist_{item_id}.m3u" for kind in ("filtered", "xtream", "raw")]
    ok = True
    total = 0
    with _LOCK:
        for name in names:
            try:
                total += _swap_file(os.path.join(config.M3U_DIR, name), old, new, item_id)
            except OSError as exc:
                logger.error("Login change: could not update %s: %s", name, exc)
                ok = False
        swap_channel_urls(item_id, lambda url: swap_url(url, old, new))
        swap_cached_urls(item_id, lambda url: swap_url(url, old, new))
    logger.info("Login change for provider %d: updated %d saved addresses", item_id, total)
    return ok
