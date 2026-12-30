"""Picking the first channels by kind. The provider's names here are made up in the usual styles."""
import os
from unittest import mock

import m3u_browser_index
import m3u_service
import models
from test_pages import PagesCase

NAMES = (
    "US: CNN ᴿᴬᵂ", "US: CNN HD", "US: CNN 4K", "CA: CNN HD", "FR: CNN HD", "US: CNN BRASIL HD", "US: MSNBC HD",
    "TV: NEWSNATION ᴿᴬᵂ", "UK: BBC NEWS HD", "UK: CNBC HD", "US: C-SPAN 1",
    "NCAAF 03: ESPNU", "US: ESPNU HD", "US: ESPN 2 HD", "US: Fox Sports 1 HD", "NCAAF 13: FS1", "US: ESPN, HD",
    "US: HBO EAST HD", "US: STARZ 4K",
    "US: ABC 4 (WXYZ) SPRINGFIELD HD", "US: ABC 4 (WXYZ) SPRINGFIELD ᴿᴬᵂ", "US: CBS 100 (KXYZ) SPRINGFIELD",
    "US: CW SPRINGFIELD", "US: SPRINGFIELD FALCONS TV", "US: FOX SPORTS SPRINGFIELD", "US: FOX 5 (WQQQ) SHELBYVILLE HD",
)


class Picker(PagesCase):
    def setUp(self):
        super().setUp()
        with open(os.path.join(self.dir, "xtream_playlist_2.m3u"), "w", encoding="utf-8") as playlist:
            playlist.write("#EXTM3U\n" + "".join(
                f'#EXTINF:-1 tvg-logo="http://logo.test/person/{i}.png" group-title="US",{name}\n'
                f"http://provider.test/live/person/secret/{i}.ts\n" for i, name in enumerate(NAMES, 1)))
        for name in ("_cache", "_build_failures"):
            patch = mock.patch.dict(getattr(m3u_browser_index, name), clear=True)
            patch.start()
            self.addCleanup(patch.stop)
        patch = mock.patch("routes._do_epg_refresh")
        self.guide = patch.start()
        self.addCleanup(patch.stop)

    def find(self, *kinds, local=""):
        reply = self.client.post("/setup/channels/find", data={"kinds": kinds, "local": local})
        self.assertEqual(reply.status_code, 200)
        self.assertNotIn("person", reply.text)
        return {group["key"]: group["channels"] for group in reply.json()["groups"]}

    def names(self, *kinds, **more):
        return {c["name"]: c["number"] for channels in self.find(*kinds, **more).values() for c in channels}

    def add(self, *chosen):
        return self.client.post("/setup/channels", json=[{"name": n, "number": number} for n, number in chosen]).json()

    def lines(self, value=None):
        with models.SessionLocal() as db:
            if value is not None:
                models.set_app_config(db, "hdhr_includes", value)
            return models.get_app_config(db, "hdhr_includes") or ""

    def test_best_copy_of_each(self):
        self.assertEqual(self.names("news"), {
            "US: CNN HD": 100, "US: MSNBC HD": 102, "UK: BBC NEWS HD": 105, "TV: NEWSNATION ᴿᴬᵂ": 106, "US: C-SPAN 1": 107})
        self.assertEqual(self.names("sports"), {"US: ESPN 2 HD": 121, "US: ESPNU HD": 122, "US: Fox Sports 1 HD": 126})
        self.assertEqual(self.names("movies"), {"US: HBO EAST HD": 182, "US: STARZ 4K": 184})
        self.assertEqual(self.find("music", "nonsense"), {"music": []})

    def test_local_stations(self):
        near = {"US: ABC 4 (WXYZ) SPRINGFIELD HD": 4, "US: CBS 100 (KXYZ) SPRINGFIELD": 2, "US: CW SPRINGFIELD": 3}
        self.assertEqual(self.names(local="springfield"), near)
        self.assertEqual(self.names(local="kxyz, WQQQ"), {
            "US: FOX 5 (WQQQ) SHELBYVILLE HD": 5, "US: CBS 100 (KXYZ) SPRINGFIELD": 2})
        self.assertEqual(self.names(local="nowhere"), {})
        self.assertEqual(self.names(local=" , "), {})

    def test_added_channels_reach_the_lineup(self):
        chosen = self.names("news", "sports", "movies", local="springfield")
        answer = self.add(*chosen.items())
        self.assertEqual(answer["added"], len(chosen))
        self.guide.assert_called_once()
        with open(os.path.join(self.dir, m3u_service.HDHR_PLAYLIST_FILENAME), encoding="utf-8") as playlist:
            text = playlist.read()
        self.assertEqual(text.count("#EXTINF"), len(chosen))
        for name, number in chosen.items():
            self.assertTrue(any(f'"{number}"' in line and name in line for line in text.splitlines()), name)

    def test_what_is_there_stays(self):
        self.lines("100|US: Own Choice,7|CNN")
        news = self.find("news")["news"]
        self.assertTrue(news[0]["there"])
        self.assertEqual(self.add(("US: MSNBC HD", 100), ("US: ESPNU HD", 7), ("Not a channel", 9), ("US: ESPN, HD", 8))["added"], 2)
        self.assertEqual(self.lines(), "100|US: Own Choice,7|CNN,101|US: MSNBC HD,8|US: ESPNU HD")
        self.assertEqual(self.add(("US: MSNBC HD", 300))["added"], 0)
        self.assertEqual(self.lines().count("MSNBC"), 1)

    def test_not_ready(self):
        os.remove(os.path.join(self.dir, "xtream_playlist_2.m3u"))
        with mock.patch.object(m3u_browser_index, "get_browser_index", side_effect=RuntimeError):
            self.assertFalse(self.client.post("/setup/channels/find", data={"kinds": "news"}).json()["ok"])
            self.assertFalse(self.add(("US: CNN HD", 1))["ok"])
        self.assertEqual(self.lines(), "")

    def test_ways_in(self):
        self.assertIn("What do you watch?", self.page("/setup/channels"))
        self.assertIn('href="/setup/channels"', self.page("/setup/progress"))
        self.assertNotIn('href="/setup/channels"', self.page("/channels"))
        self.client.post("/view", data={"simple": "1"})
        for path in ("/", "/channels"):
            self.assertIn('href="/setup/channels"', self.page(path))
        with models.SessionLocal() as db:
            db.query(models.Item).delete()
            db.commit()
        reply = self.client.get("/setup/channels", follow_redirects=False)
        self.assertEqual(reply.headers["location"], "/setup")
