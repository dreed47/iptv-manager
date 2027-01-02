"""One ChannelEngine per active channel: a single upstream connection, normalized through
FFmpeg, split at keyframes into a RingBuffer that every consumer of the channel reads from.

Pipeline (three threads per engine):
    upstream reader  ──raw TS──▶  FFmpeg stdin
    FFmpeg stdout    ──clean TS──▶ TsSplitter ──▶ RingBuffer ──▶ consumers (asyncio, output_ts)
    FFmpeg stderr    ──▶ debug log / tail kept for failure reports

FFmpeg remuxes video (no re-encode), drops corrupt packets, normalizes audio, and always
emits the same PIDs, so its output is a predictable, well-formed stream. It flags every
keyframe with the TS random_access_indicator, which is what TsSplitter keys on.

Reconnects are invisible to viewers. The engine watches the raw upstream and replaces the
connection when it closes, errors, goes silent (ENGINE_STALL_SECS), runs slower than
ENGINE_MIN_SPEED × real-time, or rewinds. Every session's FFmpeg output goes through a
TimelineRewriter, which continues the output clock exactly where the previous session
stopped, starts the new session on a keyframe and trims content the provider replayed, so
the stream clients receive never jumps, rewinds or restarts. A connection that sends a
recorded clip instead of live video is dropped before viewers see it. While reconnecting, viewers
get keepalive filler (output_ts). The engine gives up only after ENGINE_OUTAGE_SECS with
no output (or ENGINE_START_RETRIES failed connects before the first keyframe).
"""
from __future__ import annotations

import itertools
import logging
import os
import subprocess
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field

import requests

import config
from redact import redact
from streaming import alternates
from streaming import metrics as stream_metrics
from streaming.ringbuffer import RingBuffer
from streaming.timeline import TimelineRewriter
from streaming.tsfix import PTS_HZ, TsObserver, pts_delta

logger = logging.getLogger(__name__)

TS_PACKET = 188
VIDEO_PID = 0x100           # fixed by -mpegts_start_pid
PMT_PID = 0x1000            # fixed by -mpegts_pmt_start_pid
_NO_VIDEO_FALLBACK_BYTES = 4 * 1024 * 1024
_READ_SIZE = TS_PACKET * 348   # ~64KB
_MAX_REPLAY_SKIP = 60 * PTS_HZ   # a reconnect landing further back than this is a different timeline
_SKIP_WAIT_SECS = 10
_BACKOFF = (0.5, 1, 2, 4, 5)
_HEALTHY_SESSION_SECS = 60       # a connection that lasted this long wasn't a failure, however it ended
_WRONG_LANGUAGE_COOLDOWN = 24 * 3600
# Live video can't arrive far ahead of the clock: providers start with a burst of up to about a
# minute, then send in real time. A connection further ahead than this plays a file, usually the
# short clip some providers send, over and over, in place of a channel that is down.
_NOT_LIVE_LEAD_SECS = 120
_NOT_LIVE_CHECK_SECS = 60       # only this early in a connection
# A connection's output waits until it looks live. That is at once for a normal channel; only one
# with a lot of video in few bytes, as in those clips, is held, and for no longer than this.
_HOLD_MAX_SECS = 3
_HOLD_LEAD_SECS = 5
_HOLD_MIN_BYTES = 512 * 1024
_HOLD_MIN_SECS = 0.5
_UNTAGGED = {"", "und", "mul", "mis", "qaa", "zxx"}
_PREFETCH_BYTES = 2 * 1024 * 1024
_PREFETCH_SECS = 8

# Feeds that failed recently (channel_key → monotonic time until which they're avoided), so a
# re-tune starts on a working copy instead of rediscovering the failure.
_feed_bad_until: dict[tuple, float] = {}
_feed_lock = threading.Lock()


def _feed_is_bad(item_id: int, url: str) -> bool:
    with _feed_lock:
        return _feed_bad_until.get(stream_metrics.channel_key(item_id, url), 0) > time.monotonic()


def _mark_feed_bad(item_id: int, url: str, secs: float | None = None) -> None:
    with _feed_lock:
        now = time.monotonic()
        for k in [k for k, t in _feed_bad_until.items() if t <= now]:
            del _feed_bad_until[k]
        _feed_bad_until[stream_metrics.channel_key(item_id, url)] = now + (secs or config.ENGINE_FAILOVER_COOLDOWN)


def ffmpeg_command(audio_track: int = 0, language: str = "eng") -> list[str]:
    """audio_track: which of the input's audio tracks to keep (0 = first). language: ISO 639
    tag written on the output audio. Most provider feeds leave it untagged, and Plex treats
    untagged audio as foreign, turning subtitles/closed captions on by default."""
    audio = config.ENGINE_AUDIO_CODEC
    if audio == "copy":
        audio_args = ["-c:a", "copy"]
    else:
        audio_args = ["-c:a", audio, "-ar", "48000", "-ac", "2", "-b:a", "192k"]
    return [
        "ffmpeg", "-hide_banner", "-nostats", "-loglevel", "warning",
        "-fflags", "+genpts+discardcorrupt",
        "-f", "mpegts", "-i", "pipe:0",
        "-map", "0:v:0?", "-map", f"0:a:{audio_track}?",
        "-c:v", "copy", *audio_args, "-metadata:s:a:0", f"language={language}",
        "-f", "mpegts",
        "-mpegts_service_id", "1",
        "-mpegts_pmt_start_pid", str(PMT_PID),
        "-mpegts_start_pid", str(VIDEO_PID),
        "pipe:1",
    ]


class TsSplitter:
    """Cuts FFmpeg's output at keyframes and remembers the latest PAT/PMT."""

    def __init__(self):
        self._carry = b""
        self._pat = b""
        self._pmt = b""
        self._out_bytes = 0
        self._seen_gop = False

    def _header(self) -> bytes:
        return self._pat + self._pmt if self._pat and self._pmt else b""

    def split(self, data: bytes) -> list[tuple[bytes, bytes | None]]:
        """Returns (segment, header) pairs. header is None for a continuation segment; for a
        segment that starts at a keyframe it is the PAT+PMT that preceded that keyframe in the
        stream — exactly what a decoder joining there needs, with continuity counters that
        flow straight into the next PAT/PMT the stream carries."""
        buf = self._carry + data if self._carry else data
        n = len(buf)
        i = 0
        while i < n and buf[i] != 0x47:          # FFmpeg output is aligned; this only guards a bad start
            i += 1
        start = i
        usable = start + (n - start) // TS_PACKET * TS_PACKET
        cuts: dict[int, bytes] = {}
        for p in range(start, usable, TS_PACKET):
            b1 = buf[p + 1]
            if not b1 & 0x40:
                continue
            pid = ((b1 & 0x1F) << 8) | buf[p + 2]
            if pid == 0:
                self._pat = bytes(buf[p:p + TS_PACKET])
            elif pid == PMT_PID:
                self._pmt = bytes(buf[p:p + TS_PACKET])
            elif pid == VIDEO_PID and (buf[p + 3] >> 4) & 2 and buf[p + 4] and buf[p + 5] & 0x40:
                cuts[p] = self._header()
        self._carry = bytes(buf[usable:])
        self._out_bytes += usable - start

        if not cuts and not self._seen_gop and self._out_bytes >= _NO_VIDEO_FALLBACK_BYTES:
            cuts[start] = self._header()          # audio-only stream: make it joinable anyway
        if cuts:
            self._seen_gop = True
        bounds = [start, *[c for c in cuts if c > start], usable]
        return [(bytes(buf[a:b]), cuts.get(a)) for a, b in zip(bounds, bounds[1:]) if b > a]


@dataclass
class Consumer:
    client_ip: str
    user_agent: str
    source: str
    channel: str
    channel_name: str
    item_id: int
    id: str = field(default_factory=lambda: str(uuid.uuid4()))
    started_at: float = field(default_factory=time.time)
    last_chunk_at: float = field(default_factory=time.time)
    bytes_sent: int = 0
    killed: bool = False

    def as_session(self) -> dict:
        return {
            "session_id": self.id,
            "channel": self.channel,
            "channel_name": self.channel_name,
            "item_id": self.item_id,
            "client_ip": self.client_ip,
            "user_agent": self.user_agent,
            "started_at": self.started_at,
            "last_chunk_at": self.last_chunk_at,
            "bytes_sent": self.bytes_sent,
            "killed": self.killed,
        }


class ChannelEngine:
    def __init__(self, item_id: int, url: str, label: str, name: str = "", backup: int = 0):
        self.key = stream_metrics.channel_key(item_id, url)
        self.item_id = item_id
        self.url = url
        self.label = label
        self.ring = RingBuffer(config.ENGINE_RING_MB * 1024 * 1024)
        self.consumers: dict[str, Consumer] = {}
        self.lock = threading.Lock()
        self.started_at = time.time()
        self.idle_since = time.time()
        self.finished = False
        self.failure: str | None = None
        self.refused = False                        # the provider refuses this account
        self.on_finished = None
        self.before_start = None                    # called in the engine's thread before it connects
        self._stop = threading.Event()
        self._stop_reason = ""
        self._ended = threading.Event()
        self._http = requests.Session()
        self._resp = None
        self._proc: subprocess.Popen | None = None
        self._end_reason = ""
        self._obs = None
        self._monitor = None
        self._session_skip = 0.0
        self._sessions_run = 0
        self._slow_streak = 0
        self._last_output = time.monotonic()
        self.reconnects = 0
        self.failovers = 0
        self._primary = alternates.Feed(url, name or label)
        self.feed = self._primary                   # the copy of the channel currently streamed
        self._backups: list[alternates.Feed] | None = None
        self._tried: set[str] = set()
        self._start_backup = backup                 # a viewer asked to start on this backup copy (0: none)
        self._bad_events: deque[float] = deque()
        self._lang: str | None = None               # the channel's own audio language, once seen
        self._wrong_language = False
        self._not_live = False                      # this connection sent a recorded clip, not the channel
        self._looks_live = threading.Event()        # this connection's output may go to viewers
        self.audio_track = 0
        self.timeline = TimelineRewriter()
        self._thread = threading.Thread(target=self._run, daemon=True, name=f"engine-{self.key[1]}")

    # ---- control ----------------------------------------------------------------

    def start(self) -> None:
        self._thread.start()

    def stop(self, reason: str) -> None:
        if self._stop.is_set():
            return
        self._stop_reason = reason
        self._stop.set()
        # Callers may be on the event loop, so nothing here may wait. Closing the response would:
        # it needs a lock the engine's thread holds until the provider sends more data. Shutting
        # the socket down wakes that thread, which then closes the connection itself.
        for interrupt in (lambda: self._resp is not None and self._resp.raw.shutdown(),
                          lambda: self._proc and self._proc.kill()):
            try:
                interrupt()
            except Exception:
                pass

    def wait_ended(self, timeout: float) -> bool:
        """Wait until the provider connection is closed. Never call this on the event loop."""
        return self._ended.wait(timeout)

    @property
    def stopping(self) -> bool:
        return self._stop.is_set()

    def attach(self, consumer: Consumer) -> None:
        with self.lock:
            self.consumers[consumer.id] = consumer

    def detach(self, consumer: Consumer) -> int:
        with self.lock:
            self.consumers.pop(consumer.id, None)
            if not self.consumers:
                self.idle_since = time.time()
            return len(self.consumers)

    def client_ips(self) -> set[str]:
        with self.lock:
            return {c.client_ip for c in self.consumers.values()}

    # ---- pipeline -------------------------------------------------------------------

    def _run(self) -> None:
        self._obs = stream_metrics.acquire(self.item_id, self.url, self.label, "engine") if config.STREAM_OBSERVE else None
        self._monitor = self._obs or TsObserver()   # raw-upstream counters drive reconnect decisions
        rewriter = self.timeline
        splitter = TsSplitter()
        self._start_feed()
        failures = 0
        reason = "initial"
        prev_max: int | None = None
        try:
            if self.before_start:
                self.before_start()
            while not self._stop.is_set():
                if failures:
                    if not self.ring.joinable and failures > config.ENGINE_START_RETRIES:
                        if config.ENGINE_FAILOVER and self._failover():
                            failures = 0           # channel won't start: try a backup copy
                            continue
                        break
                    if self.ring.joinable and time.monotonic() - self._last_output > config.ENGINE_OUTAGE_SECS:
                        self.failure = f"no data for {config.ENGINE_OUTAGE_SECS:.0f}s ({self.failure})"
                        break
                    if self._stop.wait(_BACKOFF[min(failures - 1, len(_BACKOFF) - 1)]):
                        break
                try:
                    self._tried.add(self.feed.url)
                    self._resp = self._http.get(
                        self.feed.url,
                        headers={"User-Agent": config.PROXY_USER_AGENT, "Accept": "*/*"},
                        stream=True,
                        timeout=(config.STREAM_CONNECT_TIMEOUT, config.ENGINE_STALL_SECS),
                    )
                    self._resp.raise_for_status()
                except Exception as exc:
                    self.failure = f"upstream connect failed: {redact(exc)}"
                    logger.warning(f"Engine [{self.label}] {self.failure} (attempt {failures + 1})")
                    failures += 1
                    status = getattr(getattr(exc, "response", None), "status_code", None) or 0
                    if 400 <= status < 500 and self._account_refused():
                        break
                    if self._note_bad() and self._failover():
                        failures = 0
                    continue
                if self._stop.is_set():
                    break                          # stopped while connecting
                self._monitor.new_session(reason)
                session_start = time.monotonic()
                produced = self._run_session(rewriter, splitter, prev_max)
                cur = self._monitor.current
                if produced and cur is not None and cur.max_dts is not None:
                    prev_max = cur.max_dts
                if self._stop.is_set():
                    break
                if produced:
                    failures = 0
                else:
                    failures += 1
                    self.failure = self._end_reason or "no video from upstream"
                    if self._account_refused():
                        break
                if self.ring.joinable:
                    self.reconnects += 1
                    reason = f"reconnect: {self._end_reason}"
                    logger.info(f"Engine [{self.label}] {self._end_reason}; reconnecting (#{self.reconnects})")
                else:
                    reason = "retry"
                bad = (not produced or time.monotonic() - session_start < _HEALTHY_SESSION_SECS
                       or self._end_reason.startswith(("upstream slow", "upstream rewound")))
                if self._wrong_language:
                    self._wrong_language = False
                    if self._failover(_WRONG_LANGUAGE_COOLDOWN):
                        failures = 0
                        reason = f"failover: {self.feed.name}"
                elif bad and (self._note_bad() or self._not_live and config.ENGINE_FAILOVER) and self._failover():
                    failures = 0
                    reason = f"failover: {self.feed.name}"
        except Exception:
            logger.exception(f"Engine [{self.label}] crashed")
        finally:
            self.ring.close()
            self.finished = True
            if self._resp is not None:
                self._resp.close()
            self._http.close()
            self._ended.set()
            if self._obs:
                stream_metrics.release(self._obs)
            reason = self._stop_reason or self.failure or self._end_reason or "ended"
            logger.info(f"Engine stopped [{self.label}]: {reason}, up {time.time() - self.started_at:.0f}s, "
                        f"{self.reconnects} reconnects, {rewriter.skipped_seconds:.1f}s replay trimmed")
            if self.on_finished:
                self.on_finished(self)

    # ---- failover -------------------------------------------------------------------

    def _start_feed(self) -> None:
        """Start on a backup copy if the viewer asked for one, or the channel's own feed failed recently."""
        if config.ENGINE_FAILOVER and self._start_backup:
            # Asking says nothing about the feed for other viewers, so it isn't marked as bad.
            wanted = self._find_backups()[self._start_backup - 1:self._start_backup]
            if wanted and not _feed_is_bad(self.item_id, wanted[0].url):
                logger.info(f"Engine [{self.label}] starting on '{wanted[0].name}', as asked")
                self.feed = wanted[0]
                return
        if config.ENGINE_FAILOVER and _feed_is_bad(self.item_id, self.feed.url):
            backup = self._next_feed()
            if backup:
                logger.info(f"Engine [{self.label}] '{self.feed.name}' failed recently; starting on '{backup.name}'")
                self.feed = backup
                self.failovers += 1

    def _account_refused(self) -> bool:
        """Whether the channel fails because the provider refuses the account. A backup copy or
        another try can't help then."""
        import account_health   # it reads the provider pool, which imports this package
        if not account_health.stream_refused(self.item_id, self.feed.url):
            return False
        self.refused = True
        self.failure = account_health.explain(self.item_id) or "the provider refuses this account"
        return True

    def _note_bad(self) -> bool:
        """Record a failed connection on the current feed. True when the feed has failed
        ENGINE_FAILOVER_AFTER times within ENGINE_FAILOVER_WINDOW."""
        now = time.monotonic()
        self._bad_events.append(now)
        while self._bad_events and self._bad_events[0] < now - config.ENGINE_FAILOVER_WINDOW:
            self._bad_events.popleft()
        return config.ENGINE_FAILOVER and len(self._bad_events) >= config.ENGINE_FAILOVER_AFTER

    def _failover(self, cooldown: float | None = None) -> bool:
        """Switch to the next backup copy of the channel. False when there's none to try."""
        _mark_feed_bad(self.item_id, self.feed.url, cooldown)
        self._bad_events.clear()
        backup = self._next_feed()
        if not backup:
            logger.warning(f"Engine [{self.label}] '{self.feed.name}' keeps failing and no working backup feed is left")
            return False
        self.failovers += 1
        logger.warning(f"Engine [{self.label}] '{self.feed.name}' keeps failing; switching to backup "
                       f"'{backup.name}' (failover #{self.failovers})")
        self.feed = backup
        self._slow_streak = 0
        return True

    def _find_backups(self) -> list[alternates.Feed]:
        if self._backups is None:
            try:
                self._backups = alternates.find(self.item_id, self.url, self._primary.name)
            except Exception:
                logger.exception(f"Engine [{self.label}] backup feed lookup failed")
                self._backups = []
            names = ", ".join(f.name for f in self._backups) or "none"
            logger.info(f"Engine [{self.label}] backup feeds: {names}")
        return self._backups

    def _next_feed(self) -> alternates.Feed | None:
        for feed in [self._primary, *self._find_backups()]:
            if feed.url == self.feed.url or _feed_is_bad(self.item_id, feed.url):
                continue
            if not self.ring.joinable and feed.url in self._tried:
                continue                      # still trying to start: don't go round in circles
            return feed
        return None

    def _run_session(self, rewriter: TimelineRewriter, splitter: TsSplitter, prev_max: int | None) -> bool:
        """Run one upstream connection through FFmpeg and the timeline rewriter into the ring.
        Returns True if this session produced output."""
        self._end_reason = ""
        self._session_skip = 0.0
        self._not_live = False
        self._looks_live.clear()
        skip_ready = threading.Event()
        if prev_max is None:
            skip_ready.set()
        chunks = self._resp.iter_content(chunk_size=64 * 1024)
        prefetched = self._prefetch(chunks)
        if prefetched is None:
            return False
        audio_track = self._pick_audio()
        if audio_track is None:
            return False
        proc = subprocess.Popen(
            ffmpeg_command(audio_track, self._lang or "eng"), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            bufsize=0,
        )
        self._proc = proc
        if self._stop.is_set():
            proc.kill()
        stderr_tail: deque[str] = deque(maxlen=20)
        threading.Thread(target=self._drain_stderr, args=(proc, stderr_tail), daemon=True,
                         name=f"engine-{self.key[1]}-stderr").start()
        writer = threading.Thread(target=self._feed_upstream, args=(proc, prev_max, skip_ready, chunks, prefetched),
                                  daemon=True,
                                  name=f"engine-{self.key[1]}-upstream")
        writer.start()
        self._sessions_run += 1
        begun = self._sessions_run == 1          # the rewriter starts out in its first session
        logger.info(f"Engine session {self._sessions_run} [{self.label}] → {self.feed.url}")

        produced = False
        held: list[bytes] = []
        fd = proc.stdout.fileno()
        while True:
            data = os.read(fd, _READ_SIZE)
            if data:
                held.append(data)
                if not self._looks_live.is_set():
                    continue
            if self._not_live:
                held.clear()
            if held and not begun:
                begun = True
                skip_ready.wait(_SKIP_WAIT_SECS)
                rewriter.new_session(self._session_skip)
                if self._session_skip:
                    logger.info(f"Engine [{self.label}] trimming {self._session_skip:.1f}s replayed by upstream")
            for part in held:
                out = rewriter.process(part)
                if out:
                    produced = True
                    self._last_output = time.monotonic()
                    for segment, header in splitter.split(out):
                        self.ring.append(segment, header)
            held.clear()
            if not data:
                break

        writer.join(timeout=5)
        try:
            rc = proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            rc = proc.wait()
        proc.stdout.close()
        if rc not in (0, None) and not self._stop.is_set():
            self._end_reason = (self._end_reason or "ffmpeg exited") + f" (rc={rc}: {redact(' | '.join(stderr_tail))[-300:]})"
        return produced

    def _prefetch(self, chunks) -> list[bytes] | None:
        """Read the start of the connection until its track list (PMT) is known, so the
        audio language can be checked before FFmpeg starts. None if the connection failed."""
        got: list[bytes] = []
        size = 0
        deadline = time.monotonic() + _PREFETCH_SECS
        try:
            for chunk in chunks:
                if self._stop.is_set():
                    break
                if not chunk:
                    continue
                self._monitor.feed(chunk)
                got.append(chunk)
                size += len(chunk)
                cur = self._monitor.current
                if (cur is not None and cur.pmt_seen) or size >= _PREFETCH_BYTES or time.monotonic() > deadline:
                    break
        except Exception as exc:
            self._end_reason = f"upstream error: {exc.__class__.__name__}"
        if not got:
            self._end_reason = self._end_reason or "upstream closed"
            self._resp.close()
            return None
        return got

    def _pick_audio(self) -> int | None:
        """Choose the audio track in the channel's language. None (connection dropped) when
        this is a backup copy whose audio is only in another language."""
        cur = self._monitor.current
        langs = cur.audio_langs if cur is not None else []
        known = [lang for lang in langs if lang not in _UNTAGGED]
        if self.feed is self._primary and known and self._lang is None:
            self._lang = "eng" if "eng" in known else known[0]
        target = self._lang or "eng"
        if self.feed is not self._primary and known and target not in known:
            self._end_reason = f"wrong language ({'/'.join(known)}, want {target})"
            self._wrong_language = True
            logger.warning(f"Engine [{self.label}] backup '{self.feed.name}' is {'/'.join(known)}, "
                           f"not {target}; skipping it")
            self._resp.close()
            return None
        self.audio_track = langs.index(target) if target in langs else 0
        if self.audio_track:
            logger.info(f"Engine [{self.label}] using audio track {self.audio_track + 1} ({target}) of {langs}")
        return self.audio_track

    def _feed_upstream(self, proc: subprocess.Popen, prev_max: int | None, skip_ready: threading.Event,
                       chunks, prefetched: list[bytes]) -> None:
        resp = self._resp
        monitor = self._monitor
        started = time.monotonic()
        grace = min(config.ENGINE_SPEED_GRACE * (2 ** self._slow_streak), 60)
        samples: deque[tuple[float, int]] = deque()
        fed = 0
        backlog = len(prefetched)
        try:
            for chunk in itertools.chain(prefetched, chunks):
                if self._stop.is_set():
                    break
                if not chunk:
                    continue
                if backlog:
                    backlog -= 1                     # already fed to the monitor by _prefetch
                else:
                    monitor.feed(chunk)
                fed += len(chunk)
                cur = monitor.current
                if not skip_ready.is_set():
                    if cur is not None and cur.first_dts is not None:
                        d = pts_delta(cur.first_dts, prev_max)
                        self._session_skip = d / PTS_HZ if 0 < d <= _MAX_REPLAY_SKIP else 0.0
                        skip_ready.set()
                    elif fed > _NO_VIDEO_FALLBACK_BYTES:
                        skip_ready.set()
                if cur is not None and cur.jumps_back:
                    self._end_reason = "upstream rewound"
                    return
                now = time.monotonic()
                if self._check_live(cur, fed, now - started):
                    return
                if now - started > 60:
                    self._slow_streak = 0
                if config.ENGINE_MIN_SPEED and cur is not None and cur.max_dts is not None and now - started >= grace:
                    samples.append((now, cur.max_dts))
                    while len(samples) > 1 and samples[1][0] <= now - config.ENGINE_SPEED_WINDOW:
                        samples.popleft()
                    span = now - samples[0][0]
                    if span >= config.ENGINE_SPEED_WINDOW:
                        speed = pts_delta(samples[0][1], cur.max_dts) / PTS_HZ / span
                        if speed < config.ENGINE_MIN_SPEED:
                            self._slow_streak += 1
                            self._end_reason = f"upstream slow ({speed:.2f}x real-time)"
                            return
                proc.stdin.write(chunk)
            self._end_reason = "upstream closed"
        except requests.exceptions.RequestException as exc:   # subclasses OSError: must come first
            self._end_reason = f"upstream error: {exc.__class__.__name__}"
        except (BrokenPipeError, ValueError, OSError) as exc:
            self._end_reason = f"ffmpeg input closed ({exc.__class__.__name__})"
        except Exception as exc:
            self._end_reason = f"upstream error: {redact(exc)}"
        finally:
            skip_ready.set()
            for close in (proc.stdin.close, resp.close):
                try:
                    close()
                except Exception:
                    pass

    def _check_live(self, cur, fed: int, elapsed: float) -> bool:
        """Compare the video received with the time it took. True when this connection can't be
        live; otherwise lets its output go to viewers as soon as it looks live."""
        if elapsed > _NOT_LIVE_CHECK_SECS:
            self._looks_live.set()
            return False
        lead = 0.0
        if cur is not None and cur.first_dts is not None and cur.max_dts is not None and not cur.jumps_fwd:
            lead = pts_delta(cur.first_dts, cur.max_dts) / PTS_HZ - elapsed
        if lead > _NOT_LIVE_LEAD_SECS:
            self._not_live = True
            self._end_reason = "the provider sent a recorded clip instead of the channel"
            logger.warning(f"Engine [{self.label}] '{self.feed.name}' sent {lead:.0f}s more video than "
                           f"live TV can have; skipping it")
            return True
        if elapsed >= _HOLD_MAX_SECS or (lead < _HOLD_LEAD_SECS
                                         and (fed >= _HOLD_MIN_BYTES or elapsed >= _HOLD_MIN_SECS)):
            self._looks_live.set()
        return False

    def _drain_stderr(self, proc: subprocess.Popen, tail: deque) -> None:
        try:
            for raw in proc.stderr:
                line = raw.decode(errors="replace").strip()
                if line:
                    tail.append(line)
                    logger.debug(f"ffmpeg [{self.label}] {line}")
        finally:
            proc.stderr.close()
