"""Keyframe-indexed ring of MPEG-TS data shared by every consumer of one channel.

The producer (a thread) appends packet-aligned chunks; a chunk that begins a GOP (a video
keyframe) carries the PAT+PMT that preceded it. Consumers (asyncio tasks) hold a cursor:
they join at the most recent GOP start (or, on request, an older one still held, so
the player starts with a cushion), and one that falls behind the oldest retained data
is moved forward to the latest GOP start rather than being handed a gap mid-GOP. Either
way the consumer is given that GOP's header to send first.

The ring also follows the stream's own clock (PCR), so a consumer can ask how many seconds of
video are held, and read no further than a given point in the program.
"""
from __future__ import annotations

import asyncio
import threading
import time
from collections import deque

EOS = "eos"
SKIPPED = "skipped"
OK = "ok"

_FULL = 0.75                # of the ring: a consumer this far behind may soon lose its place
_TS_PACKET = 188
_PCR_WRAP = 1 << 33
_PCR_HZ = 90000
_MAX_PCR_STEP = 10.0        # a larger step between two chunks is a broken clock, not video


def _first_pcr(data: bytes) -> int | None:
    """The first clock reference in packet-aligned MPEG-TS data, in 90 kHz ticks."""
    for p in range(0, len(data) - _TS_PACKET + 1, _TS_PACKET):
        if data[p + 3] & 0x20 and data[p + 4] >= 7 and data[p + 5] & 0x10:
            b = data[p + 6:p + 11]
            return b[0] << 25 | b[1] << 17 | b[2] << 9 | b[3] << 1 | b[4] >> 7
    return None


class RingBuffer:
    def __init__(self, max_bytes: int, max_read_bytes: int = 1024 * 1024,
                 clock=time.monotonic):
        self._lock = threading.Lock()
        self._entries: deque[tuple[int, bytes, float]] = deque()       # (number, data, media seconds)
        self._next_seq = 0
        self._bytes = 0
        self._max_bytes = max_bytes
        self._max_read = max_read_bytes
        self._last_gop: tuple[int, bytes] | None = None
        # retained GOP starts, oldest first: (number, header, arrival time, media seconds)
        self._gops: deque[tuple[int, bytes, float, float]] = deque()
        self._media = 0.0                    # seconds of program appended so far
        self._pcr: int | None = None
        self._clock = clock
        self._eos = False
        self._waiters: list[tuple[asyncio.AbstractEventLoop, asyncio.Future]] = []

    # ---- producer side (thread) ---------------------------------------------

    def append(self, data: bytes, header: bytes | None) -> None:
        """header is None for a continuation chunk, else the PAT+PMT for a GOP-start chunk."""
        pcr = _first_pcr(data)
        with self._lock:
            if pcr is not None:
                if self._pcr is not None:
                    step = ((pcr - self._pcr) % _PCR_WRAP) / _PCR_HZ
                    if step < _MAX_PCR_STEP:
                        self._media += step
                self._pcr = pcr
            seq = self._next_seq
            self._next_seq += 1
            self._entries.append((seq, data, self._media))
            self._bytes += len(data)
            if header is not None:
                self._last_gop = (seq, header)
                self._gops.append((seq, header, self._clock(), self._media))
            while self._bytes > self._max_bytes and len(self._entries) > 1:
                _, old, _ = self._entries.popleft()
                self._bytes -= len(old)
            while self._gops and self._gops[0][0] < self._entries[0][0]:
                self._gops.popleft()
            self._wake()

    def close(self) -> None:
        with self._lock:
            self._eos = True
            self._wake()

    def _wake(self) -> None:
        for loop, fut in self._waiters:
            loop.call_soon_threadsafe(_resolve, fut)
        self._waiters.clear()

    # ---- consumer side (asyncio) ----------------------------------------------

    @property
    def joinable(self) -> bool:
        return self._last_gop is not None

    def join(self, cushion: float = 0) -> tuple[int, bytes] | None:
        """(cursor, header) for a new consumer, or None if there is no GOP yet.

        By default that is the most recent GOP start. With a cushion it is the newest GOP that
        arrived at least that many seconds ago, or the oldest one held if none is that old.
        """
        with self._lock:
            if cushion <= 0 or not self._gops:
                return self._last_gop
            cutoff = self._clock() - cushion
            chosen = self._gops[0]
            for gop in self._gops:
                if gop[2] > cutoff:
                    break
                chosen = gop
            return chosen[0], chosen[1]

    def join_behind(self, seconds: float, settle: bool = False) -> tuple[int, bytes, float] | None:
        """(cursor, header, media seconds) of the newest GOP with that many seconds of video
        after it. None if less is held, unless settle is set: then the oldest GOP will do.
        A ring that is nearly full can't hold more, so it always settles."""
        with self._lock:
            full = self._bytes >= self._max_bytes * _FULL
            if not self._gops:
                # A GOP larger than the whole ring: its start is gone, but waiting won't help.
                if self._last_gop and (settle or self._eos or full):
                    return self._last_gop[0], self._last_gop[1], self._media
                return None
            chosen = None
            for gop in self._gops:
                if gop[3] > self._media - seconds:
                    break
                chosen = gop
            if chosen is None:
                if not (settle or self._eos or full):
                    return None
                chosen = self._gops[0]
            return chosen[0], chosen[1], chosen[3]

    def has(self, cursor: int) -> bool:
        with self._lock:
            return cursor < self._next_seq

    def media_at(self, cursor: int) -> float:
        """Media seconds of the chunk at cursor, or of the newest one."""
        with self._lock:
            return next((media for seq, _, media in self._entries if seq >= cursor), self._media)

    def read(self, cursor: int, until: float | None = None) -> tuple[bytes, int, str]:
        """Non-blocking. Returns (data, new_cursor, status).

        With `until`, nothing past that many media seconds is returned, except what would
        otherwise soon be dropped because the ring is nearly full.

        If the cursor had fallen off the tail, status is SKIPPED and data begins with the
        header of the GOP it was moved to. EOS once the producer has finished and everything
        has been read; otherwise OK (data may be empty: wait and retry).
        """
        with self._lock:
            status = OK
            prefix = b""
            oldest = self._entries[0][0] if self._entries else self._next_seq
            if cursor < oldest:
                status = SKIPPED
                if self._last_gop and self._last_gop[0] >= oldest:
                    cursor, prefix = self._last_gop
                else:
                    cursor = oldest
            parts, size = [prefix] if prefix else [], 0
            ahead = 0                        # bytes held from this chunk on
            if until is not None:
                ahead = sum(len(data) for seq, data, _ in self._entries if seq >= cursor)
            held_back = False
            for seq, data, media in self._entries:
                if seq < cursor:
                    continue
                if until is not None and media > until and ahead < self._max_bytes * _FULL:
                    held_back = True
                    break
                ahead -= len(data)
                if size and size + len(data) > self._max_read:
                    break
                parts.append(data)
                size += len(data)
                cursor = seq + 1
            if not size and not held_back and self._eos and status == OK:
                status = EOS
            return b"".join(parts), cursor, status

    async def wait(self, cursor: int, timeout: float) -> None:
        """Wait until there is data at/after cursor, the ring closes, or timeout."""
        loop = asyncio.get_running_loop()
        with self._lock:
            if self._eos or cursor < self._next_seq:
                return
            fut = loop.create_future()
            self._waiters.append((loop, fut))
        try:
            await asyncio.wait_for(fut, timeout)
        except asyncio.TimeoutError:
            pass
        finally:
            with self._lock:
                if (loop, fut) in self._waiters:
                    self._waiters.remove((loop, fut))


def _resolve(fut: asyncio.Future) -> None:
    if not fut.done():
        fut.set_result(None)
