"""A viewer that stops a movie must free the provider connection at once."""
import asyncio
import gc
import unittest
from types import SimpleNamespace
from unittest import mock

import xtream_server_routes as routes


class FakeUpstream:
    status_code = 200
    headers = {"Content-Type": "video/mp4"}

    def __init__(self, chunks=None):
        self.closed, self.chunks = False, chunks

    def raise_for_status(self):
        pass

    def iter_content(self, chunk_size):
        if self.chunks is not None:
            yield from self.chunks
            return
        while True:
            yield b"x" * 188

    def close(self):
        self.closed = True


class MovieViewerLeavesTest(unittest.TestCase):
    def play(self, upstream, sends_before_blocking):
        """Play, stop reading after some messages, then hang up. Returns (slots held, bytes sent)."""
        slots, body = {}, []
        session = SimpleNamespace(get=lambda *_a, **_k: upstream)
        request = SimpleNamespace(headers={}, client=SimpleNamespace(host="127.0.0.1"))

        async def scenario():
            blocked, sent = asyncio.Event(), 0

            async def send(message):
                nonlocal sent
                sent += 1
                if sent > sends_before_blocking:
                    blocked.set()
                    await asyncio.Event().wait()  # the client's buffer is full
                body.append(message.get("body", b""))

            async def receive():
                await blocked.wait()
                return {"type": "http.disconnect"}

            response = await routes._proxy_finite_stream("u", request, "video/mp4", session_id="s")
            self.assertIn("s", slots)
            await response({"type": "http", "asgi": {"spec_version": "2.3"}}, receive, send)
            self.assertEqual(routes.provider_pool._open_titles, {})
            return len(slots), b"".join(body)

        gc.disable()  # cleanup must not depend on the garbage collector
        try:
            with mock.patch.object(routes, "_active_streams", slots), \
                    mock.patch.object(routes, "get_provider_session", lambda _id: session):
                return asyncio.run(asyncio.wait_for(scenario(), 5))
        finally:
            gc.enable()

    def test_leaving_with_a_full_buffer_frees_the_slot(self):
        upstream = FakeUpstream()
        self.assertEqual(self.play(upstream, 3)[0], 0)
        self.assertTrue(upstream.closed)

    def test_leaving_before_the_first_byte_frees_the_slot(self):
        upstream = FakeUpstream()
        self.assertEqual(self.play(upstream, 0)[0], 0)
        self.assertTrue(upstream.closed)

    def test_a_whole_movie_arrives_and_frees_the_slot(self):
        upstream = FakeUpstream([b"one", b"two", b"three"])
        self.assertEqual(self.play(upstream, 100), (0, b"onetwothree"))
        self.assertTrue(upstream.closed)
