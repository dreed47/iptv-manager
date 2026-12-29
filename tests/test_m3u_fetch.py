"""A bad answer from the provider never wipes a saved list. Nothing here touches real files."""
import os
from unittest import mock

import requests

import m3u_service
import models
import test_pages

FULL = {
    "get_live_streams": [{"stream_id": 1, "name": "One"}, {"stream_id": 2, "name": "Two"}],
    "get_vod_streams": [{"stream_id": 5, "name": "Film"}],
    "get_series": [{"series_id": 7, "name": "Show"}],
}


class Reply:
    def __init__(self, data):
        self.data, self.text = data, ""

    def json(self):
        return self.data

    def raise_for_status(self):
        pass


class FetchTest(test_pages.PagesCase):
    def setUp(self):
        super().setUp()
        self.answers, self.asked = dict(FULL), []
        for patch in (mock.patch.object(m3u_service.requests, "get", self.get),
                      mock.patch.object(m3u_service.time, "sleep", lambda _seconds: None)):
            patch.start()
            self.addCleanup(patch.stop)
        os.remove(os.path.join(self.dir, "xtream_playlist_2.m3u"))

    def get(self, url, **_options):
        if "player_api.php" not in url:
            raise requests.exceptions.ConnectionError("not in this test")
        action = url.partition("&action=")[2]
        if not action:
            return Reply({"user_info": {"auth": 1}})
        self.asked.append(action)
        return Reply(self.answers[action])

    def fetch(self, item_id=2):
        with models.SessionLocal() as db:
            ok, _, _ = m3u_service.do_fetch_m3u(item_id, db)
        self.assertTrue(ok)
        with open(os.path.join(self.dir, f"xtream_playlist_{item_id}.m3u")) as f:
            return f.read()

    def test_full_lists_are_saved_as_they_are(self):
        first = self.fetch()
        self.assertEqual(first.count("#EXTINF"), 4)
        self.assertEqual(len(self.asked), 3)
        self.assertEqual(self.fetch(), first)

    def test_an_empty_list_keeps_the_saved_one(self):
        full = self.fetch()
        for action, part in (("get_live_streams", "/live/"), ("get_vod_streams", "/movie/"), ("get_series", "/series/")):
            for bad in ([], {"error": "busy"}, None):
                with self.subTest(action=action, bad=bad):
                    self.answers = {**FULL, action: bad}
                    kept = self.fetch()
                    self.assertEqual(kept.count(part), full.count(part))
                    self.assertEqual(sorted(kept.splitlines()), sorted(full.splitlines()))

    def test_the_other_lists_still_update(self):
        self.fetch()
        self.answers = {**FULL, "get_vod_streams": [], "get_live_streams": [{"stream_id": 3, "name": "Three"}]}
        now = self.fetch()
        self.assertIn("/live/person/secret/3.ts", now)
        self.assertNotIn("/live/person/secret/1.ts", now)
        self.assertIn("/movie/person/secret/5.mp4", now)

    def test_asks_again_after_an_empty_answer(self):
        answers = [[], FULL["get_vod_streams"]]
        real = self.get
        with mock.patch.object(m3u_service.requests, "get", lambda url, **o: Reply(answers.pop(0))
                               if url.endswith("get_vod_streams") else real(url, **o)):
            self.assertIn("/movie/person/secret/5.mp4", self.fetch())
        self.assertEqual(answers, [])

    def test_a_provider_without_movies_works(self):
        self.answers = {**FULL, "get_vod_streams": []}
        self.assertEqual(self.fetch().count("#EXTINF"), 3)

    def test_a_shared_list_keeps_what_the_other_account_lacks(self):
        self.fetch(3)
        os.utime(os.path.join(self.dir, "xtream_playlist_3.m3u"), (1, 1))
        self.answers = {**FULL, "get_vod_streams": []}
        self.fetch(2)       # fresh, without movies, and account 3 copies it
        self.asked.clear()
        self.assertIn("/movie/person/secret/5.mp4", self.fetch(3))
        self.assertEqual(self.asked, [])
