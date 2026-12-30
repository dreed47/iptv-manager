"""A viewer that stops a movie must free the provider connection at once."""
import asyncio
import gc
import time
import unittest
from types import SimpleNamespace
from unittest import mock

import hdhomerun_routes as hdhr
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


class QuietMovieTest(unittest.TestCase):
    """A player with a full buffer, or on pause, reads nothing for a while. The movie is still open."""

    def setUp(self):
        self.sessions = {}
        for target in (hdhr, routes):
            patch = mock.patch.object(target, "_active_streams", self.sessions)
            patch.start()
            self.addCleanup(patch.stop)
        session = SimpleNamespace(get=lambda *_a, **_k: FakeUpstream())
        patch = mock.patch.object(routes, "get_provider_session", lambda _id: session)
        patch.start()
        self.addCleanup(patch.stop)
        request = SimpleNamespace(headers={}, client=SimpleNamespace(host="10.0.0.1"))
        self.response = asyncio.run(
            routes._proxy_finite_stream("u", request, "video/mp4", stream_label="VOD:5", item_id=1, session_id="s"))
        self.addCleanup(self.close)
        self.movie = self.response._chunks
        next(self.movie)

    def close(self):
        self.movie.close()
        self.response._release()

    def quiet_for(self, seconds):
        self.sessions["s"]["last_chunk_at"] = time.time() - seconds
        self.purge()

    def purge(self):
        """One round of the background thread."""
        with mock.patch.object(hdhr.time, "sleep", side_effect=[None, InterruptedError]):
            with self.assertRaises(InterruptedError):
                hdhr._purge_stale_sessions()

    def admit(self, client="10.0.0.2"):
        return hdhr.try_admit_session(client, "VOD:6", 1, 1, "other")[0]

    def test_stays_listed_until_the_connection_closes(self):
        self.quiet_for(9999)
        self.assertEqual([s["session_id"] for s in hdhr.get_active_streams()], ["s"])
        self.close()
        self.assertEqual((hdhr.get_active_streams(), self.sessions), ([], {}))

    def test_nobody_takes_its_connection_while_the_player_empties_its_buffer(self):
        self.quiet_for(60)
        self.assertFalse(self.admit())

    def test_a_long_pause_gives_way(self):
        self.quiet_for(9999)
        self.assertTrue(self.admit())

    def test_counts_again_after_a_long_pause(self):
        self.quiet_for(9999)
        next(self.movie)
        self.assertFalse(self.admit())

    def test_can_be_stopped_after_a_long_pause(self):
        self.quiet_for(9999)
        self.assertTrue(hdhr.kill_stream("s", block_ip=False))
        self.assertEqual(hdhr.get_active_streams(), [])
        self.assertEqual(list(self.movie), [])

    def test_a_silent_channel_is_still_dropped(self):
        self.sessions["live"] = {"last_chunk_at": time.time() - 60, "killed": False}
        self.purge()
        self.assertNotIn("live", self.sessions)
