import asyncio
import threading
import unittest

from streaming.ringbuffer import EOS, OK, SKIPPED, RingBuffer


def ts(seconds, packets=1):
    """TS packets that start with a clock reference at this time."""
    ticks = int(seconds * 90000) % (1 << 33)
    clock = bytes((ticks >> 25 & 0xFF, ticks >> 17 & 0xFF, ticks >> 9 & 0xFF, ticks >> 1 & 0xFF, (ticks & 1) << 7 | 0x7E, 0))
    first = b"\x47\x01\x00\x20" + bytes((183, 0x10)) + clock + b"\xff" * 176
    return first + (b"\x47\x1f\xff\x10" + b"\xff" * 184) * (packets - 1)


class RingBufferTest(unittest.IsolatedAsyncioTestCase):
    def test_join_starts_at_latest_gop_with_its_header(self):
        r = RingBuffer(1 << 20)
        self.assertIsNone(r.join())
        r.append(b"a", None)
        r.append(b"G1", b"H1")
        r.append(b"b", None)
        r.append(b"G2", b"H2")
        r.append(b"c", None)
        cursor, header = r.join()
        self.assertEqual(header, b"H2")
        data, cursor, status = r.read(cursor)
        self.assertEqual((data, status), (b"G2c", OK))
        self.assertEqual(r.read(cursor), (b"", cursor, OK))

    def test_cushion_joins_an_older_gop(self):
        now = [0.0]
        r = RingBuffer(1 << 20, clock=lambda: now[0])
        for t in (0, 10, 20, 30):
            now[0] = float(t)
            r.append(b"G%d" % t, b"H%d" % t)
        self.assertEqual(r.join()[1], b"H30")
        self.assertEqual(r.join(0)[1], b"H30")
        self.assertEqual(r.join(15)[1], b"H10")
        self.assertEqual(r.join(999)[1], b"H0")       # not that much held: oldest
        self.assertTrue(r.read(r.join(15)[0])[0].startswith(b"G10G20"))

    def test_cushion_never_picks_a_dropped_gop(self):
        now = [0.0]
        r = RingBuffer(10, clock=lambda: now[0])
        for t in range(5):
            now[0] = float(t)
            r.append(b"Gxxx", b"H%d" % t)
        cursor, header = r.join(999)
        self.assertEqual(header, b"H3")
        self.assertEqual(r.read(cursor)[2], OK)

    def test_fallen_behind_consumer_jumps_to_latest_gop_with_header(self):
        r = RingBuffer(10)
        r.append(b"Gxxx", b"H1")
        cursor, _ = r.join()
        for _ in range(5):
            r.append(b"yyyy", None)
        r.append(b"Gzzz", b"H2")
        data, _, status = r.read(cursor)
        self.assertEqual(status, SKIPPED)
        self.assertTrue(data.startswith(b"H2Gzzz"))

    def test_eos_after_drain(self):
        r = RingBuffer(1 << 20)
        r.append(b"G", b"H")
        r.close()
        cursor, _ = r.join()
        data, cursor, status = r.read(cursor)
        self.assertEqual((data, status), (b"G", OK))
        self.assertEqual(r.read(cursor)[2], EOS)

    def test_joins_that_much_video_behind(self):
        r = RingBuffer(1 << 20)
        self.assertIsNone(r.join_behind(5, settle=True))        # nothing to play yet
        for second in range(0, 5):
            r.append(ts(second), b"H%d" % second)
        self.assertIsNone(r.join_behind(5))
        self.assertEqual(r.join_behind(5, settle=True)[1:], (b"H0", 0.0))
        for second in range(5, 9):
            r.append(ts(second), b"H%d" % second)
        self.assertEqual(r.join_behind(5)[1:], (b"H3", 3.0))

    def test_a_clock_that_wraps_or_jumps_does_not_count_as_video(self):
        r = RingBuffer(1 << 20)
        wrap = (1 << 33) / 90000
        for clock in (wrap - 1, wrap + 1, wrap + 3, 5000, 5001, 20, 22):
            r.append(ts(clock), b"H")
        self.assertAlmostEqual(r.media_at(99), 7.0, places=3)

    def test_a_ring_that_is_full_or_finished_does_not_wait_for_more(self):
        full = RingBuffer(188 * 8)
        for second in range(6):
            full.append(ts(second), b"H")
        self.assertEqual(full.join_behind(30)[2], 0.0)
        finished = RingBuffer(1 << 20)
        finished.append(ts(0), b"H")
        finished.close()
        self.assertEqual(finished.join_behind(30), (0, b"H", 0.0))

    def test_a_keyframe_that_was_dropped_does_not_wait_forever(self):
        r = RingBuffer(188 * 4)
        r.append(ts(0), b"H")
        for second in range(1, 8):
            r.append(ts(second), None)
        cursor, header, media = r.join_behind(5)
        self.assertEqual((cursor, header, media), (0, b"H", 7.0))
        self.assertTrue(r.read(cursor, media)[0])

    def test_reads_no_further_than_asked(self):
        r = RingBuffer(1 << 20)
        for second in range(6):
            r.append(ts(second), b"H")
        data, cursor, status = r.read(0, until=2)
        self.assertEqual((len(data), cursor, status), (188 * 3, 3, OK))
        r.close()
        self.assertEqual(r.read(cursor, until=2), (b"", 3, OK))         # held back, not finished
        self.assertTrue(r.has(cursor))
        _, cursor, _ = r.read(cursor, until=99)
        self.assertEqual(r.read(cursor, until=99)[2], EOS)
        self.assertFalse(r.has(cursor))

    def test_a_nearly_full_ring_sends_early_instead_of_losing_it(self):
        r = RingBuffer(188 * 8)
        for second in range(7):
            r.append(ts(second), b"H")
        data, cursor, status = r.read(0, until=0)
        self.assertEqual((cursor, status), (2, OK))

    async def test_wait_wakes_on_append_from_thread(self):
        r = RingBuffer(1 << 20)
        r.append(b"G", b"H")
        _, cursor, _ = r.read(r.join()[0])
        threading.Timer(0.05, r.append, args=(b"next", None)).start()
        await asyncio.wait_for(r.wait(cursor, 5.0), 2.0)
        self.assertEqual(r.read(cursor)[0], b"next")

    async def test_wait_times_out(self):
        r = RingBuffer(1 << 20)
        r.append(b"G", b"H")
        _, cursor, _ = r.read(r.join()[0])
        await asyncio.wait_for(r.wait(cursor, 0.05), 1.0)


if __name__ == "__main__":
    unittest.main()
