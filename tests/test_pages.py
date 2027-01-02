"""Every page opens, and the parts that need server data get it. Nothing here touches real files."""
import os
import re
import sqlite3
import tempfile
import unittest
from unittest import mock

import config
import library_routes
import models
import provider_page
import routes
import setup_routes
import simple_view
import xtream_server_routes
from fastapi import FastAPI
from fastapi.testclient import TestClient
from hdhomerun_routes import router as hdhomerun_router
from sqlalchemy import create_engine

TITLES = (
    (101, "EN - The Zebra (2020)", "https://image.tmdb.org/t/p/w600_and_h900_bestv2/z.jpg", "movie"),
    (102, "EN - Apple Pie (2019)", "", "movie"),
    (103, "FR - Zebra Rouge (2018)", "javascript:alert(1)", "movie"),
    (201, "EN - Zebra Tales (2021)", "https://pictures.test/tales.jpg", "series"),
)


class PagesCase(unittest.TestCase):
    """The app on a temp folder and a temp database, with two providers."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dir = folder.name
        engine = create_engine(f"sqlite:///{self.dir}/app.db", connect_args={"check_same_thread": False})
        self.addCleanup(engine.dispose)
        models.Base.metadata.create_all(bind=engine)
        # Every module shares this one session maker, so this moves them all to the temp database.
        models.SessionLocal.configure(bind=engine)
        self.addCleanup(models.SessionLocal.configure, bind=models.engine)
        for patch in (
            mock.patch.object(config, "M3U_DIR", self.dir),
            mock.patch.object(xtream_server_routes, "M3U_DIR", self.dir),
            mock.patch.dict(xtream_server_routes._cache, clear=True),
            mock.patch.dict(xtream_server_routes._build_failures, clear=True),
            mock.patch.object(library_routes, "DATA_DIR", self.dir),
            mock.patch.dict(os.environ, {"LIBRARY_DIR": os.path.join(self.dir, "library"),
                                         "LOGO_DIR": os.path.join(self.dir, "logos")}),
            mock.patch.object(routes, "load_channel_lineup", lambda db: self.lineup),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        self.lineup = []
        with models.SessionLocal() as db:
            for number, name, enabled in ((2, "Main", True), (3, "Spare", False)):
                db.add(models.Item(id=number, name=name, server_url="http://provider.test", username="person",
                                   user_pass="secret", slug=name.lower(), enabled=enabled))
            models.set_app_config(db, "hdhr_provider_id", "2")
            db.commit()
        con = sqlite3.connect(os.path.join(self.dir, "catalog_2.db"))
        con.executescript(xtream_server_routes._CATALOG_SCHEMA)
        con.executemany("INSERT INTO streams (stream_id, name, logo, stream_type, item_id) VALUES (?, ?, ?, ?, 2)", TITLES)
        con.commit()
        con.close()
        with open(os.path.join(self.dir, "xtream_playlist_2.m3u"), "w") as playlist:
            playlist.write("#EXTM3U\n#EXTINF:-1 group-title=\"News\",One\nhttp://provider.test/live/person/secret/1.ts\n")
        app = FastAPI()
        for router in (routes.router, hdhomerun_router, library_routes.router, setup_routes.router,
                       provider_page.router, simple_view.router):
            app.include_router(router)
        self.client = TestClient(app)

    def page(self, path):
        reply = self.client.get(path)
        self.assertEqual(reply.status_code, 200, path)
        return reply.text

    def add(self, number, kind="movie"):
        return self.client.post("/library/add", data={"provider_id": 2, "kind": kind, "stream_id": number})

    @staticmethod
    def names(html):
        return re.findall(r'<div class="poster" data-name="([^"]*)"', html)


class PagesTest(PagesCase):
    def test_uses_only_the_temp_folder(self):
        self.assertTrue(library_routes.picks_path().startswith(self.dir))
        self.assertTrue(library_routes.library_dir().startswith(self.dir))
        with models.SessionLocal() as db:
            self.assertIn(self.dir, str(db.get_bind().url))

    def test_every_page_opens_and_fits_a_phone(self):
        for path in ("/", "/library", "/hdhomerun", "/logos", "/channels", "/providers", "/providers/2", "/tools",
                     "/tools/logs", "/epg/channel-map", "/m3u_browser/2"):
            with self.subTest(path=path):
                html = self.page(path)
                self.assertIn('name="viewport"', html)
                self.assertIn("[hidden] { display: none !important; }", html)

    def test_list_is_sorted_like_a_shelf_with_small_pictures(self):
        self.add(101)
        self.add(102)
        html = self.page("/library?provider=2&kind=movie")
        found = [name for name in self.names(html) if "apple" in name or "zebra" in name]
        self.assertEqual(len(found), 2)
        self.assertIn("apple", found[0])
        self.assertIn("https://image.tmdb.org/t/p/w185/z.jpg", html)

    def test_only_web_pictures_are_shown(self):
        self.add(103)
        self.assertNotIn("javascript:alert", self.page("/library?provider=2&kind=movie"))

    def test_search_covers_movies_and_series(self):
        html = self.page("/library?provider=2&kind=movie&q=zebra")
        self.assertIn("Movies (1)", html)
        self.assertIn("Series (1)", html)

    def test_search_is_english_until_another_language_is_chosen(self):
        path = "/library?provider=2&kind=movie&q=zebra"
        self.assertIn('value="EN" selected>English<', self.page(path))
        self.assertNotIn("zebra rouge", self.page(path + "&lang=ALL"))
        html = self.client.post("/library/language", data={"provider_id": 2, "kind": "movie", "q": "zebra", "lang": "FR"}).text
        self.assertIn('value="FR" selected>French<', html)
        self.assertIn("zebra rouge", html)
        self.assertNotIn("zebra tales", html)
        self.assertIn('value="FR" selected>', self.page("/library?provider=2&kind=series"))
        self.client.post("/library/language", data={"lang": "ALL"})
        self.assertIn("Movies (2)", self.page(path))
        self.client.post("/library/language", data={"lang": "<b>"})
        self.assertIn('value="EN" selected>', self.page(path))

    def test_search_marks_titles_already_on_the_list(self):
        self.assertNotIn("On your list", self.page("/library?provider=2&q=zebra"))
        self.add(101)
        self.assertIn("On your list", self.page("/library?provider=2&q=zebra"))

    def test_remove_offers_undo(self):
        self.add(101)
        html = self.client.post("/library/remove", data={"provider_id": 2, "kind": "movie", "stream_id": 101}).text
        self.assertIn(">Undo</button>", html)
        self.assertIn('name="stream_id" value="101"', html)
        self.assertFalse([name for name in self.names(html) if "zebra" in name])

    def test_dashboard_folds_the_disabled_provider(self):
        shown, _, folded = self.page("/").partition('class="fold prov-off"')
        self.assertIn("Main", shown)
        self.assertIn("Spare", folded)

    def test_both_home_pages_ask_for_refused_accounts(self):
        for simple in ("0", "1"):
            self.client.post("/view", data={"simple": simple}, follow_redirects=False)
            html = self.page("/")
            self.assertIn('<div class="card flash-error" id="accountProblems" role="status" hidden>', html)   # a "flash" would vanish
            self.assertIn('"/provider" ||' if simple == "1" else '"" ||', html)

    def test_channel_rows_get_the_lineup_logos(self):
        self.lineup = [{"GuideNumber": "160", "ImageURL": "http://pictures.test/160.png"}]
        self.assertIn("http://pictures.test/160.png", self.page("/hdhomerun"))

    def test_the_reserve_is_ten_seconds_until_someone_changes_it(self):
        def chosen():
            return re.findall(r'<option value="(\d+)" selected', self.page("/hdhomerun").split('name="live_reserve"')[1])

        self.assertEqual(chosen(), ["10"])
        for sent, expected in (("5", "5"), ("0", "0"), ("7", "0"), ("junk", "0"), ("10", "10")):
            reply = self.client.post("/hdhomerun", data={"live_reserve": sent}, follow_redirects=False)
            self.assertEqual(reply.status_code, 303)
            self.assertEqual(chosen(), [expected], sent)

    def test_the_reserve_says_when_it_needs_the_engine(self):
        for engine, shown in (("engine", False), ("legacy", True)):
            with mock.patch.object(config, "STREAM_ENGINE", engine):
                self.assertEqual("STREAM_ENGINE=engine</code>" in self.page("/hdhomerun"), shown)

    def test_channel_page_opens_without_a_lineup(self):
        with mock.patch.object(routes, "load_channel_lineup", side_effect=OSError("no list")):
            self.page("/hdhomerun")


if __name__ == "__main__":
    unittest.main()
