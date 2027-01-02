"""Continuous MPEG-TS HTTP output from a ChannelEngine (Plex HDHomeRun, Xtream .ts, VLC).

Each response starts with PAT/PMT followed by a video keyframe, so the client always has
something it can begin decoding. When the client goes away ViewerResponse detaches the
viewer at once, and the engine's idle timer takes over (the old sync generators kept
pulling from the provider for ~20s after a client left).

The response is only started once the engine has keyframe-aligned data, so a channel
that can't be tuned gets a prompt error status instead of a hanging 200.
"""
from __future__ import annotations

import asyncio
import logging
import time

from fastapi import HTTPException
from fastapi.responses import StreamingResponse

import config
from streaming import registry
from streaming.engine import ChannelEngine, Consumer
from streaming.ringbuffer import EOS, SKIPPED

logger = logging.getLogger(__name__)

# MPEG-TS null packet (PID 0x1FFF): decoders discard it, but it keeps the connection busy
# while the engine replaces an upstream connection, so clients don't time out.
NULL_PACKET = b"\x47\x1f\xff\x10" + b"\xff" * 184

# A viewer with a reserve gets this much video at once, so its player starts quickly. The rest
# follows at playing speed, and the reserve stays here to cover gaps in the provider's stream.
RESERVE_LEAD_SECS = 3.0


class AccountRefused(HTTPException):
    """The channel didn't start because the provider refuses this account. Another one may play it."""


async def ts_response(*, item_id: int, url: str, label: str, max_sessions: int, client_ip: str,
                      user_agent: str, channel: str, channel_name: str, source: str,
                      busy_status: int, cushion: float = 0, backup: int = 0,
                      reserve: float = 0) -> StreamingResponse:
    consumer = Consumer(client_ip=client_ip, user_agent=user_agent, source=source,
                        channel=channel, channel_name=channel_name, item_id=item_id)
    try:
        engine = registry.acquire(item_id, url, label, max_sessions, consumer, name=channel_name,
                                  backup=backup)
    except registry.BudgetExceeded as exc:
        logger.warning(f"Stream rejected [{label}] for {client_ip}: {exc}")
        raise HTTPException(status_code=busy_status, detail=f"All provider connections in use ({exc})",
                            headers={"Retry-After": "10"})

    deadline = time.monotonic() + config.ENGINE_START_TIMEOUT
    while not engine.ring.joinable:
        if engine.finished or time.monotonic() > deadline:
            registry.release(engine, consumer)
            reason = engine.failure or f"no keyframe within {config.ENGINE_START_TIMEOUT}s"
            logger.warning(f"Stream start failed [{label}] for {client_ip}: {reason}")
            kind = AccountRefused if engine.refused else HTTPException
            raise kind(status_code=503, detail=f"Channel unavailable: {reason}")
        await asyncio.sleep(0.1)

    logger.info(f"Viewer joined [{label}] {source} {client_ip} ({len(engine.consumers)} watching)")
    return ViewerResponse(engine, consumer, cushion, reserve)


class ViewerResponse(StreamingResponse):
    """Frees the viewer's slot when the response ends, however it ends.

    Starlette never closes the body generator itself. If the client leaves while a send is
    blocked (its buffer is full), or before the first chunk, the generator's own cleanup only
    runs when Python's garbage collector finds it. Until then the provider connection is held.
    """

    def __init__(self, engine: ChannelEngine, consumer: Consumer, cushion: float, reserve: float = 0):
        super().__init__(_stream(engine, consumer, cushion, reserve), media_type="video/mp2t",
                         headers={"Cache-Control": "no-cache, no-store"})
        self._engine, self._consumer = engine, consumer

    async def __call__(self, scope, receive, send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            try:
                await self.body_iterator.aclose()
            finally:
                # A generator that never started has no cleanup of its own to run.
                if self._consumer.id in self._engine.consumers:
                    registry.release(self._engine, self._consumer)


async def _stream(engine: ChannelEngine, consumer: Consumer, cushion: float = 0, reserve: float = 0):
    """Send the channel to one viewer.

    With a cushion the viewer starts behind live and gets everything held at once: that suits a
    player that keeps its own buffer. With a reserve the server keeps the buffer instead. It
    waits until that many seconds are held, then sends them at playing speed, so a gap in the
    provider's stream that is shorter than the reserve never reaches the viewer.
    """
    ring = engine.ring
    reason = "client disconnected"
    pace_start = None       # when, and at which media second, sending at playing speed began
    try:
        if reserve > 0:
            began = time.monotonic()
            while (joined := ring.join_behind(reserve, time.monotonic() - began >= reserve)) is None:
                if consumer.killed:
                    reason = "killed by admin"
                    return
                # The connection is busy from the first second, so nobody takes it for dead.
                yield NULL_PACKET
                await asyncio.sleep(0.5)
            cursor, header, media = joined
            pace_start = time.monotonic(), media
        else:
            cursor, header = ring.join(cushion)
        yield header
        last_sent = time.monotonic()
        while True:
            if consumer.killed:
                reason = "killed by admin"
                break
            until = None
            if pace_start:
                until = pace_start[1] + time.monotonic() - pace_start[0] + RESERVE_LEAD_SECS
            data, cursor, status = ring.read(cursor, until)
            if status == EOS:
                reason = "channel ended"
                break
            if status == SKIPPED:
                logger.warning(f"Viewer fell behind [{engine.label}] {consumer.client_ip}; jumped to latest keyframe")
                if pace_start:
                    pace_start = time.monotonic(), ring.media_at(cursor)
            if data:
                consumer.bytes_sent += len(data)
                consumer.last_chunk_at = time.time()
                last_sent = time.monotonic()
                yield data
            else:
                if pace_start and ring.has(cursor):
                    await asyncio.sleep(0.05)        # held, but not due yet
                else:
                    await ring.wait(cursor, 1.0)
                if time.monotonic() - last_sent >= config.ENGINE_KEEPALIVE_SECS:
                    last_sent = time.monotonic()
                    yield NULL_PACKET
    finally:
        registry.release(engine, consumer)
        logger.info(f"Viewer left [{engine.label}] {consumer.client_ip}: {reason}, "
                    f"{consumer.bytes_sent / 1048576:.1f}MB in {time.time() - consumer.started_at:.0f}s")
