"""A viewer that leaves must free its provider connection at once, whatever it was doing."""
import asyncio
import gc
import unittest
from unittest import mock

from streaming import output_ts


class FakeRing:
    joinable = True

    def join(self, cushion=0):
        return 0, b"header"

    def read(self, cursor, until=None):
        return b"x" * 188, cursor + 1, "ok"


class FakeEngine:
    def __init__(self):
        self.ring, self.label, self.consumers = FakeRing(), "test", {}
        self.finished, self.failure = False, None


class ViewerLeavesTest(unittest.TestCase):
    def leave(self, sends_before_blocking):
        """Play, stop reading after some chunks, then hang up. Returns the viewers left."""
        engine = FakeEngine()

        def acquire(item_id, url, label, max_sessions, consumer, name="", backup=0):
            engine.consumers[consumer.id] = consumer
            return engine

        def release(_engine, consumer):
            engine.consumers.pop(consumer.id, None)

        async def scenario():
            blocked, sent = asyncio.Event(), 0

            async def send(_message):
                nonlocal sent
                sent += 1
                if sent > sends_before_blocking:
                    blocked.set()
                    await asyncio.Event().wait()  # the client's buffer is full

            async def receive():
                await blocked.wait()
                return {"type": "http.disconnect"}

            response = await output_ts.ts_response(
                item_id=1, url="u", label="l", max_sessions=1, client_ip="127.0.0.1", user_agent="",
                channel="1", channel_name="One", source="test", busy_status=503)
            await response({"type": "http", "asgi": {"spec_version": "2.3"}}, receive, send)
            return len(engine.consumers)

        gc.disable()  # cleanup must not depend on the garbage collector
        try:
            with mock.patch.object(output_ts.registry, "acquire", acquire), \
                    mock.patch.object(output_ts.registry, "release", release):
                return asyncio.run(asyncio.wait_for(scenario(), 5))
        finally:
            gc.enable()

    def test_leaving_with_a_full_buffer_frees_the_slot(self):
        self.assertEqual(self.leave(sends_before_blocking=3), 0)

    def test_leaving_before_the_first_byte_frees_the_slot(self):
        self.assertEqual(self.leave(sends_before_blocking=0), 0)
