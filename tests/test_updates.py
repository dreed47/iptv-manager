"""The check for a newer release. It never reaches the internet here."""
import json
import os
import re
import unittest
from unittest import mock

import update_routes
import updates
from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def read(*path):
    with open(os.path.join(ROOT, *path), encoding="utf-8") as f:
        return f.read()


class UpdatesTest(unittest.TestCase):
    def setUp(self):
        self.now, self.asked = 0, 0
        self.answer = {"tag_name": "v0.3", "body": "- One\r\n- Two\r\n"}

    def fetch(self):
        self.asked += 1
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer

    def make(self, version="0.2", **more):
        return updates.Updates(self.fetch, version=version, clock=lambda: self.now, **more)

    def test_numbers_are_compared_as_numbers(self):
        self.assertGreater(updates.numbers("v0.18"), updates.numbers("0.9"))
        self.assertEqual(updates.numbers("1.0"), updates.numbers("1"))
        for bad in ("", None, "beta 1", "0.2-rc1", "0.2\n0.3", "v", "1.2.3.4.5", 2, "٣.٤"):
            self.assertIsNone(updates.numbers(bad), bad)

    def test_a_newer_release_is_offered_and_an_older_one_is_not(self):
        self.assertEqual(self.make().state(), {"version": "0.2", "latest": "0.3", "available": True, "notes": "- One\n- Two"})
        same, ahead = self.make("0.3").state(), self.make("0.4").state()
        self.assertEqual((same["available"], same["notes"]), (False, "- One\n- Two"))
        self.assertEqual((ahead["available"], ahead["notes"]), (False, ""))

    def test_asks_only_every_few_hours_and_sooner_after_a_failure(self):
        check = self.make()
        check.state(), check.state()
        self.assertEqual(self.asked, 1)
        self.now += updates.FRESH_SECONDS
        self.answer = OSError("no internet")
        self.assertTrue(check.state()["available"])      # keeps what it knew
        check.state()
        self.assertEqual(self.asked, 2)
        self.now += updates.RETRY_SECONDS
        check.state()
        self.assertEqual(self.asked, 3)

    def test_odd_answers_offer_nothing(self):
        for odd in (OSError(), {}, [], {"tag_name": None}, {"tag_name": "beta 1"}):
            self.answer = odd
            self.assertEqual(self.make().state(), {"version": "0.2", "latest": None, "available": False, "notes": ""})

    def test_a_beta_home_gets_the_newest_of_any_kind_and_others_ask_for_the_official_one(self):
        rows = [{"tag_name": "v0.9"}, {"tag_name": "v0.21", "draft": True}, {"tag_name": "nightly"},
                {"tag_name": "v0.20", "prerelease": True, "body": "- New"}, {"tag_name": "v0.19"}]
        for beta, answer, feed, latest in ((True, rows, updates.BETA_FEED, "0.20"), (False, rows[-1], updates.FEED, "0.19")):
            reply = mock.MagicMock()
            reply.__enter__.return_value.read.return_value = json.dumps(answer).encode()
            with mock.patch.object(updates.urllib.request, "urlopen", return_value=reply) as opened:
                self.assertEqual(updates.Updates(version="0.18", beta=beta).state()["latest"], latest)
            self.assertEqual(opened.call_args.args[0].full_url, feed)
        self.assertTrue(updates.FEED.endswith("/releases/latest"))

    def test_off_never_asks(self):
        self.assertFalse(self.make(on=False).state()["available"])
        self.assertEqual(self.asked, 0)

    def test_the_request_names_nobody_and_large_answers_are_refused(self):
        reply = mock.MagicMock()
        reply.__enter__.return_value.read.return_value = b"x" * (updates.MAX_BYTES + 1)
        with mock.patch.object(updates.urllib.request, "urlopen", return_value=reply) as opened:
            self.assertRaises(ValueError, updates.fetch_release)
        request = opened.call_args.args[0]
        self.assertEqual(request.full_url, "https://api.github.com/repos/dreed47/iptv-manager/releases/latest")
        self.assertEqual(request.headers, {"User-agent": "update-check", "Accept": "application/vnd.github+json"})

    def test_the_dashboard_can_ask(self):
        app = FastAPI()
        app.include_router(update_routes.router)
        with mock.patch.object(update_routes, "updates", {"on": self.make(version="0.1"), "off": self.make()}):
            self.assertTrue(TestClient(app).get("/api/update").json()["available"])
            with mock.patch.dict(os.environ, {"UPDATE_COMMAND": "sh ~/iptv/update.sh"}):
                self.assertEqual(TestClient(app).get("/api/update").json()["command"], "sh ~/iptv/update.sh")
            for question, env, version in (("?beta=on", "", "0.1"), ("?beta=off", "on", None), ("", "on", "0.1"), ("", "", None), ("?beta=x", "", None)):
                with mock.patch.object(update_routes, "BETA", env):
                    said = TestClient(app).get("/api/update" + question).json()["version"]
                self.assertEqual(said == "0.1", version == "0.1", (question, env))
        self.assertIn("app.include_router(update_router)", read("main.py"))
        self.assertIn("/api/update", read("templates", "_home_cards.html"))
        for page in ("dashboard.html", "simple_home.html"):
            self.assertIn('{% include "_home_cards.html" %}', read("templates", page))

    def test_version_and_changelog_go_together(self):
        self.assertIsNotNone(updates.numbers(updates.installed()))
        self.assertEqual(re.search(r"^## (\S+)", read("CHANGELOG.md"), re.M)[1], updates.installed())

    def test_the_new_version_is_built_before_the_running_one_stops(self):
        script = read("restart_container.sh")
        self.assertLess(script.index("build ${NO_CACHE}"), script.index("docker stop"))


if __name__ == "__main__":
    unittest.main()
