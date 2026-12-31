"""Looks for a newer release on GitHub, so the page can say so. It never installs anything."""

import json
import logging
import os
import re
import threading
import time
import urllib.request
from functools import partial

logger = logging.getLogger(__name__)
HERE = os.path.dirname(os.path.abspath(__file__))
FEED = "https://api.github.com/repos/dreed47/iptv-manager/releases/latest"      # never a pre-release
BETA_FEED = "https://api.github.com/repos/dreed47/iptv-manager/releases?per_page=10"
FRESH_SECONDS = 6 * 3600
RETRY_SECONDS = 900
MAX_BYTES = 1_000_000
MAX_NOTES = 5000


def installed():
    with open(os.path.join(HERE, "VERSION"), encoding="utf-8") as f:
        return f.read().strip()


def numbers(version):
    """"v0.18" as (0, 18). None for anything that isn't a plain version, so it never counts as newer."""
    found = re.fullmatch(r"v?(\d{1,6}(?:\.\d{1,6}){0,3})", version.strip(), re.ASCII) if isinstance(version, str) else None
    if not found:
        return None
    parts = [int(n) for n in found[1].split(".")]
    while len(parts) > 1 and parts[-1] == 0:
        parts.pop()
    return tuple(parts)


def newest(releases):
    return max((r for r in releases if not r.get("draft") and numbers(r.get("tag_name"))), key=lambda r: numbers(r["tag_name"]))


def fetch_release(beta=False):
    """GitHub's newest release, or with beta the newest one of any kind.
    The request says nothing about this household or its version."""
    request = urllib.request.Request(BETA_FEED if beta else FEED, headers={"User-Agent": "update-check", "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(request, timeout=8) as reply:
        body = reply.read(MAX_BYTES + 1)
    if len(body) > MAX_BYTES:
        raise ValueError("release answer is too large")
    answer = json.loads(body)
    return newest(answer) if beta else answer


class Updates:
    def __init__(self, fetch=None, on=True, version=None, clock=time.monotonic, beta=False):
        self.version = version or installed()
        self.beta = beta        # a home that tries new versions before everybody else
        self._fetch, self._on, self._clock = fetch or partial(fetch_release, beta), on, clock
        self._lock = threading.Lock()
        self._next = None
        self._latest, self._notes = None, ""

    def _refresh(self):
        with self._lock:
            now = self._clock()
            if not self._on or (self._next is not None and now < self._next):
                return
            try:
                release = self._fetch()
                tag = release["tag_name"]
                if numbers(tag) is None:
                    raise ValueError("release has no plain version number")
                self._latest = tag.strip().removeprefix("v")
                self._notes = str(release.get("body") or "").replace("\r\n", "\n").strip()[:MAX_NOTES]
                self._next = now + FRESH_SECONDS
            except Exception as e:      # no internet, no release yet, or an answer that makes no sense
                logger.info("update check failed: %s", type(e).__name__)
                self._next = now + RETRY_SECONDS

    def state(self):
        self._refresh()
        latest, mine = numbers(self._latest), numbers(self.version)
        return {
            "version": self.version,
            "latest": self._latest,
            "available": bool(latest and mine and latest > mine),
            # The notes belong to the newest release, so they fit this copy only when it is that one or older.
            "notes": self._notes if latest and mine and latest >= mine else "",
        }
