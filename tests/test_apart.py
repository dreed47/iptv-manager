"""Heavy work in a process of its own. The jobs below run in real child processes."""
import logging
import os
import time
import unittest
from unittest import mock

import requests

import apart
import config
import m3u_service
import models
from test_pages import PagesCase

log = logging.getLogger("apart.test")


def busy(seconds):
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        sum(range(1000))
    return os.getpid()


def tells(on_step):
    on_step("movie", live=7)
    log.warning("reading %s", "lists")
    return "done"


def fails(kind):
    raise kind("no")


def odd_error():
    class Odd(Exception):
        pass
    raise Odd("http://provider.test/get.php?username=person&password=secret")


def dies():
    os._exit(3)


def places():
    import epg_manager
    with models.SessionLocal() as db:
        return config.M3U_DIR, epg_manager.EPG_CACHE_PATH, str(db.get_bind().url), db.query(models.Item).count()


class Apart(unittest.TestCase):
    def test_runs_elsewhere_and_answers(self):
        self.assertNotEqual(apart.run(busy, 0), os.getpid())

    def test_steps_and_log_lines_arrive(self):
        steps = []
        with self.assertLogs("apart.test", "WARNING") as seen:
            self.assertEqual(apart.run(tells, on_step=lambda step, **counts: steps.append((step, counts))), "done")
        self.assertEqual(steps, [("movie", {"live": 7})])
        self.assertEqual(seen.records[0].getMessage(), "reading lists")

    def test_errors_keep_their_kind(self):
        for kind in (OSError, requests.ConnectionError, ValueError):
            with self.assertRaises(kind) as caught:
                apart.run(fails, kind)
            self.assertEqual(str(caught.exception), "no")

    def test_an_error_that_cannot_travel_still_arrives_without_the_login(self):
        with self.assertRaises(RuntimeError) as caught:
            apart.run(odd_error)
        self.assertIn("Odd", str(caught.exception))
        self.assertNotIn("secret", str(caught.exception))

    def test_a_process_that_dies_is_an_error(self):
        with self.assertRaisesRegex(RuntimeError, "stopped unexpectedly"):
            apart.run(dies)

    def test_a_stuck_process_is_ended(self):
        started = time.monotonic()
        with mock.patch.object(apart, "LIMIT_SECONDS", 1), self.assertRaises(TimeoutError):
            apart.run(time.sleep, 60)
        self.assertLess(time.monotonic() - started, 20)


class SameFiles(PagesCase):
    def test_uses_the_folder_and_database_of_the_caller(self):
        folder, guide, database, items = apart.run(places)
        self.assertEqual(folder, self.dir)
        self.assertEqual(os.path.dirname(guide), self.dir)
        self.assertIn(self.dir, database)
        with models.SessionLocal() as db:
            self.assertEqual(items, db.query(models.Item).count())

    def test_a_missing_provider_is_an_answer(self):
        self.assertFalse(m3u_service.fetch_m3u(987654)[0])


if __name__ == "__main__":
    unittest.main()
