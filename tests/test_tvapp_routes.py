import os
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest import mock

import m3u_browser_index
import tvapp_routes
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from models import get_db


def provider_row():
    return SimpleNamespace(id=7, name="Main", max_sessions=1, server_url="http://provider.test",
                           username="person", user_pass="secret")


BASE = "http://provider.test/live/person/secret/"
PLAYLIST = f"""#EXTM3U
#EXTINF:-1 tvg-name="NFL | 11 - 1pm Panthers at Steelers" group-title="NFL",NFL | 11 - 1pm Panthers at Steelers
{BASE}606181.ts
#EXTINF:-1 tvg-name="NFL | 07 - 1pm Buccaneers at Falcons" group-title="NFL",NFL | 07 - 1pm Buccaneers at Falcons
{BASE}606177.ts
#EXTINF:-1 tvg-name="Panthers Movie" group-title="Movies",Panthers Movie
http://provider.test/movie/person/secret/606181.mkv
"""


class TvAppTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        for name, value in (("M3U_DIR", self.dir.name), ("STREAM_ENGINE", "engine")):
            if hasattr(m3u_browser_index.config, name):
                patch = mock.patch.object(m3u_browser_index.config, name, value)
                patch.start()
                self.addCleanup(patch.stop)
        with open(os.path.join(self.dir.name, "xtream_playlist_7.m3u"), "w") as f:
            f.write(PLAYLIST)
        for cache in (m3u_browser_index._cache, m3u_browser_index._build_failures):
            cache.clear()
            self.addCleanup(cache.clear)
        only = mock.patch.object(tvapp_routes.provider_pool, "_enabled", lambda _db: [])
        only.start()
        self.addCleanup(only.stop)
        provider = mock.patch.object(tvapp_routes, "streaming_provider", return_value=provider_row())
        provider.start()
        self.addCleanup(provider.stop)
        self.played = {}

        async def fake_response(**kwargs):
            self.played.update(kwargs)
            return {"ok": True}

        player = mock.patch.object(tvapp_routes.provider_pool.output_ts, "ts_response", fake_response)
        player.start()
        self.addCleanup(player.stop)
        app = FastAPI()
        app.include_router(tvapp_routes.router)
        app.dependency_overrides[get_db] = lambda: None
        self.client = TestClient(app)

    def test_a_channel_is_found_and_found_again_after_it_moved(self):
        found = self.client.get("/api/tv/channels/find", params={"q": "panthers"}).json()["channels"]
        self.assertEqual([c["id"] for c in found], ["606181"])
        self.assertNotIn("secret", str(found))
        self.assertEqual(self.client.get("/api/tv/channels/find?q=nfl&language=xx").status_code, 422)
        kept = {"channels": [{"id": "1", "name": found[0]["name"]}, {"id": "2", "name": "Gone"}]}
        now = self.client.post("/api/tv/channels/current", json=kept).json()["channels"]
        self.assertEqual([now[0]["id"], now[1]], ["606181", None])

    def test_a_channel_comes_with_its_logo_but_never_with_the_login(self):
        with open(os.path.join(self.dir.name, "xtream_playlist_7.m3u"), "w") as f:
            f.write(f"""#EXTM3U
#EXTINF:-1 tvg-name="US: GARDEN" tvg-logo="http://pictures.test/garden.png?size=2" group-title="US",US: GARDEN
{BASE}1.ts
#EXTINF:-1 tvg-name="US: GARDEN TWO" tvg-logo="http://provider.test/person/secret/2.png" group-title="US",US: GARDEN TWO
{BASE}2.ts
#EXTINF:-1 tvg-name="US: GARDEN THREE" tvg-logo="file:///etc/passwd" group-title="US",US: GARDEN THREE
{BASE}3.ts
#EXTINF:-1 tvg-name="US: GARDEN FOUR" group-title="US",US: GARDEN FOUR
{BASE}4.ts
""")
        m3u_browser_index._cache.clear()
        found = self.client.get("/api/tv/channels/find", params={"q": "garden"}).json()["channels"]
        logos = {"1": "http://pictures.test/garden.png?size=2", "2": "", "3": "", "4": ""}
        self.assertEqual({c["id"]: c["logo"] for c in found}, logos)
        kept = {"channels": [{"id": c["id"], "name": c["name"]} for c in found]}
        now = self.client.post("/api/tv/channels/current", json=kept).json()["channels"]
        self.assertEqual({c["id"]: c["logo"] for c in now}, logos)

    def test_the_guide_of_kept_channels_uses_the_guide_offset(self):
        with mock.patch.object(tvapp_routes.tvapp_guide, "listings", return_value=[[{"title": "News"}], []]) as listings, \
                mock.patch.object(tvapp_routes, "get_app_config", return_value="-2"):
            kept = {"channels": [{"id": "1", "name": "US: A"}, {"id": "2", "name": "US: B"}]}
            reply = self.client.post("/api/tv/channels/guide", json=kept)
        self.assertEqual(reply.json(), {"channels": [[{"title": "News"}], []]})
        listings.assert_called_once_with(7, ["US: A", "US: B"], -2)

    def test_index_is_built_in_the_temp_folder(self):
        self.client.get("/api/tv/channels?search=nfl")
        self.assertTrue(m3u_browser_index._cache[7].db_path.startswith(self.dir.name))

    def test_search_gives_names_but_never_addresses_or_logins(self):
        reply = self.client.get("/api/tv/channels", params={"search": "Panthers"})
        self.assertEqual(reply.json(), {"channels": [
            {"id": "606181", "name": "NFL | 11 - 1pm Panthers at Steelers", "group": "NFL"}]})
        self.assertNotIn("secret", reply.text)

    def test_plays_the_live_channel_under_the_provider_limit(self):
        self.assertEqual(self.client.get("/api/tv/channels/606181/stream?cushion=30").status_code, 200)
        self.assertEqual(self.played["url"], BASE + "606181.ts")
        self.assertEqual((self.played["item_id"], self.played["max_sessions"]), (7, 1))
        self.assertEqual((self.played["busy_status"], self.played["cushion"]), (503, 30))

    def test_says_so_when_every_account_is_in_use(self):
        with mock.patch.object(tvapp_routes.provider_pool, "choose", side_effect=tvapp_routes.provider_pool.AllBusy):
            reply = self.client.get("/api/tv/channels/606181/stream")
        self.assertEqual((reply.status_code, reply.headers["retry-after"], self.played), (503, "10", {}))

    def test_cushion_is_clamped(self):
        self.client.get("/api/tv/channels/606181/stream?cushion=9999")
        self.assertEqual(self.played["cushion"], tvapp_routes.config.ENGINE_MAX_CUSHION_SECS)

    def test_a_backup_feed_is_only_used_when_asked_for(self):
        for query, backup in (("", 0), ("?backup=2", 2), ("?backup=-1", 0)):
            self.client.get(f"/api/tv/channels/606181/stream{query}")
            self.assertEqual(self.played["backup"], backup, query)

    def test_unknown_or_odd_numbers_are_not_found(self):
        for number in ("999", "6061", "%25", "abc", "1" * 13):
            self.assertEqual(self.client.get(f"/api/tv/channels/{number}/stream").status_code, 404, number)
        self.assertEqual(self.played, {})

    def test_a_viewer_just_removed_is_kept_out(self):
        with mock.patch.object(tvapp_routes.hdhr, "is_ip_blocked", return_value=True):
            self.assertEqual(self.client.get("/api/tv/channels/606181/stream").status_code, 429)


class TvMoviesTest(unittest.TestCase):
    INFO = {"info": {
        "description": "A deep dive.", "genre": "Drama, Sport", "duration_secs": "7680", "rating": 7.2,
        "movie_image": "http://pictures.test/p.jpg", "cover_big": "http://provider.test/person/secret/c.jpg",
        "backdrop_path": ["http://provider.test/person/secret/b.jpg"]}}

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.picks = os.path.join(self.dir.name, "library_picks.db")
        self.rows = {
            number: {"stream_id": number, "stream_type": kind, "name": name, "tvg_id": "55", "item_id": 7,
                     "logo": "http://pictures.test/logo.jpg"}
            for number, kind, name in (
                (71, "movie", "EN - The Swimmers (1989)"), (72, "movie", "4K-SC - Aardvark  (1992)"),
                (73, "series", "EN - A Show (2001)"), (74, "movie", "SC - Other Provider (2001)"),
                (75, "movie", "4K-A+ - The Lodge (2024) (US)"), (76, "movie", "XXX - Not for the TV (2020)"),
                (77, "movie", "No tag at all (2020)"),
            )
        }
        self.info, self.asked, self.played = self.INFO, [], []

        async def cache(_db, _item):
            return SimpleNamespace(db_path="unused")

        async def play(number, _request, _db, item, one_screen):
            self.played.append((number, item.id))
            return {"ok": True}

        def fetch(tvg_id, _item):
            self.asked.append(tvg_id)
            return self.info

        provider = provider_row()
        for target, name, value in (
            (tvapp_routes.library_routes, "picks_path", lambda: self.picks),
            (tvapp_routes, "streaming_provider", lambda _db: provider),
            (tvapp_routes.xtream, "get_xtream_cache", cache),
            (tvapp_routes.xtream, "_catalog_lookup", lambda _path, number: self.rows.get(number)),
            (tvapp_routes.xtream, "_fetch_vod_info", fetch),
            (tvapp_routes.xtream, "play_movie", play),
        ):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        con = tvapp_routes.library_picks.connect(self.picks)
        for provider_id, number, kind, name in (
            (7, 71, "movie", "EN - The Swimmers (1989)"), (7, 72, "movie", "4K-SC - Aardvark  (1992)"),
            (7, 73, "series", "EN - A Show (2001)"), (1, 74, "movie", "Other Provider (2001)"),
        ):
            tvapp_routes.library_picks.add_pick(con, provider_id, number, kind, name)
        con.close()
        app = FastAPI()
        app.include_router(tvapp_routes.router)
        app.dependency_overrides[get_db] = lambda: None
        self.client = TestClient(app)

    def test_lists_only_picked_movies_of_this_provider_with_tidy_names(self):
        movies = self.client.get("/api/tv/movies").json()["movies"]
        self.assertEqual([(m["id"], m["title"], m["year"], m["is_4k"]) for m in movies],
                         [("72", "Aardvark", "1992", True), ("71", "The Swimmers", "1989", False)])
        self.assertTrue(movies[0]["added"].endswith("Z"))

    def test_details_leave_out_pictures_that_carry_the_login(self):
        reply = self.client.get("/api/tv/movies/71")
        movie = reply.json()
        self.assertEqual(self.asked, ["55"])
        self.assertEqual((movie["title"], movie["plot"], movie["genres"], movie["seconds"]),
                         ("The Swimmers", "A deep dive.", ["Drama", "Sport"], 7680))
        self.assertEqual((movie["poster"], movie["backdrop"]), ("http://pictures.test/p.jpg", ""))
        self.assertNotIn("secret", reply.text)

    def test_details_survive_odd_provider_replies(self):
        for info in ({}, [], {"info": []}, {"info": {"genre": None, "duration_secs": "n/a", "backdrop_path": 5}}):
            self.info = info
            reply = self.client.get("/api/tv/movies/71")
            self.assertEqual((reply.status_code, reply.json()["poster"]), (200, "http://pictures.test/logo.jpg"), info)

    def test_provider_failure_is_an_error_not_an_empty_movie(self):
        self.info = None
        self.assertEqual(self.client.get("/api/tv/movies/71").status_code, 502)

    def test_plays_picked_movies_and_english_ones_only(self):
        for number in ("71", "72", "75"):
            self.assertEqual(self.client.get(f"/api/tv/movies/{number}/stream").status_code, 200, number)
        for number in ("73", "74", "76", "77", "99", "abc", "071", "1" * 13, "\u0661"):
            for path in ("", "/stream"):
                self.assertEqual(self.client.get(f"/api/tv/movies/{number}{path}").status_code, 404, number)
            self.assertEqual(self.client.put(f"/api/tv/movies/{number}/picked").status_code, 404, number)
        self.assertEqual(self.played, [(71, 7), (72, 7), (75, 7)])

    def test_details_of_a_movie_that_is_not_picked(self):
        movie = self.client.get("/api/tv/movies/75").json()
        self.assertEqual((movie["title"], movie["year"], movie["is_4k"], movie["picked"]), ("The Lodge", "2024", True, False))
        self.assertTrue(self.client.get("/api/tv/movies/71").json()["picked"])

    def test_adding_a_movie_picks_it_once_with_its_full_name(self):
        for _ in range(2):
            self.assertEqual(self.client.put("/api/tv/movies/75/picked").status_code, 200)
        con = tvapp_routes.library_picks.connect(self.picks)
        self.addCleanup(con.close)
        self.assertEqual([tuple(r) for r in con.execute("SELECT provider_id, stream_type, name FROM picks WHERE stream_id = 75")],
                         [(7, "movie", "4K-A+ - The Lodge (2024) (US)")])
        self.assertTrue(self.client.get("/api/tv/movies/75").json()["picked"])

    def test_removing_a_movie_touches_that_pick_only(self):
        for number in ("71", "71", "73", "74", "99", "abc", "071", "\u0661"):
            self.assertEqual(self.client.delete(f"/api/tv/movies/{number}/picked").status_code, 200, number)
        con = tvapp_routes.library_picks.connect(self.picks)
        self.addCleanup(con.close)
        self.assertEqual([r[0] for r in con.execute("SELECT stream_id FROM picks ORDER BY stream_id")], [72, 73, 74])
        self.assertFalse(self.client.get("/api/tv/movies/71").json()["picked"])


class TvSeriesTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.picks = os.path.join(self.dir.name, "library_picks.db")
        self.urls, self.played, self.status, self.asked = {}, [], 200, 0
        self.seasons = {
            "0": [{"id": "7000000009", "episode_num": 1, "title": "EN - Andor - S00E01 - Extra", "info": []}],
            "2": [{"id": "7000000003", "episode_num": "1", "season": 2, "title": "EN - Andor - S02E01"}],
            "1": [
                {"id": "7000000002", "episode_num": 2, "title": "EN - Andor - S01E02 - That Would Be Me", "info": {
                    "duration_secs": 2400, "air_date": "2022-09-21", "plot": "He hides.",
                    "movie_image": "http://pictures.test/2.jpg"}},
                {"id": "7000000001", "episode_num": 1, "title": "Kassa", "info": {
                    "duration_secs": "n/a", "movie_image": "http://provider.test/person/secret/1.jpg"}}],
        }

        async def cache(_db, _item):
            return SimpleNamespace(db_path="unused")

        def fetch(_row, _db):
            self.asked += 1
            for listed in self.seasons.values():
                for ep in listed:
                    self.urls[int(ep["id"])] = "http://provider.test/series/person/secret/" + ep["id"]
            return {"info": {"plot": "A thief.", "genre": "Drama / Sci-Fi & Fantasy", "cover": "http://pictures.test/c.jpg"},
                    "episodes": self.seasons}

        async def play(number, url, _request, _db, _item, one_screen):
            self.played.append((number, url))
            return JSONResponse({}, status_code=self.status)

        rows = {
            number: {"stream_id": number, "stream_type": kind, "name": name, "logo": ""}
            for number, kind, name in (
                (81, "series", "EN - Andor (2022)"), (82, "movie", "EN - A Film (2001)"), (83, "series", "SC - Other (2001)"),
                (84, "series", "A+ - Severance (2022)"),
            )
        }
        provider = provider_row()
        for target, name, value in (
            (tvapp_routes.library_routes, "picks_path", lambda: self.picks),
            (tvapp_routes, "streaming_provider", lambda _db: provider),
            (tvapp_routes, "_series_episodes", {}),
            (tvapp_routes.xtream, "_episode_cache", self.urls),
            (tvapp_routes.xtream, "get_xtream_cache", cache),
            (tvapp_routes.xtream, "_catalog_lookup", lambda _path, number: rows.get(number)),
            (tvapp_routes.xtream, "_fetch_series_info_from_row", fetch),
            (tvapp_routes.xtream, "play_episode", play),
        ):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        con = tvapp_routes.library_picks.connect(self.picks)
        for provider_id, number, kind, name in (
            (7, 81, "series", "EN - Andor (2022)"), (7, 82, "movie", "EN - A Film (2001)"), (1, 83, "series", "Other (2001)"),
        ):
            tvapp_routes.library_picks.add_pick(con, provider_id, number, kind, name)
        con.close()
        app = FastAPI()
        app.include_router(tvapp_routes.router)
        app.dependency_overrides[get_db] = lambda: None
        self.client = TestClient(app)

    def play(self, series, episode):
        return self.client.get(f"/api/tv/series/{series}/episodes/{episode}/stream").status_code

    def test_lists_only_picked_series_of_this_provider(self):
        series = self.client.get("/api/tv/series").json()["series"]
        self.assertEqual([(s["id"], s["title"], s["year"]) for s in series], [("81", "Andor", "2022")])

    def test_lists_say_when_the_library_was_refreshed(self):
        with tempfile.TemporaryDirectory() as folder, \
                mock.patch.object(tvapp_routes.library_routes, "library_dir", lambda: folder):
            self.assertIsNone(self.client.get("/api/tv/series").json()["refreshed"])
            tvapp_routes.library_picks.write_tree(folder, {})
            for kind in ("series", "movies"):
                self.assertAlmostEqual(self.client.get(f"/api/tv/{kind}").json()["refreshed"], time.time(), delta=5)
            with open(os.path.join(folder, ".refresh"), "w") as stamp:
                stamp.write("not a time")
            self.assertIsNone(self.client.get("/api/tv/series").json()["refreshed"])

    def test_details_list_the_episodes_in_viewing_order(self):
        reply = self.client.get("/api/tv/series/81")
        series = reply.json()
        self.assertEqual((series["plot"], series["genres"], series["poster"]),
                         ("A thief.", ["Drama", "Sci-Fi & Fantasy"], "http://pictures.test/c.jpg"))
        self.assertEqual([(e["season"], e["number"], e["name"]) for e in series["episodes"]],
                         [(1, 1, ""), (1, 2, "That Would Be Me"), (2, 1, ""), (0, 1, "Extra")])
        self.assertEqual(series["episodes"][1], {
            "id": "7000000002", "season": 1, "number": 2, "name": "That Would Be Me", "plot": "He hides.",
            "seconds": 2400, "aired": "2022-09-21", "picture": "http://pictures.test/2.jpg"})
        self.assertNotIn("secret", reply.text)

    def test_no_episodes_is_an_error(self):
        self.seasons = {}
        self.assertEqual(self.client.get("/api/tv/series/81").status_code, 502)

    def test_plays_only_episodes_of_that_series(self):
        self.assertEqual(self.play(81, "7000000002"), 200)
        self.assertEqual(self.played, [(7000000002, "http://provider.test/series/person/secret/7000000002")])
        self.urls[7000000099] = "http://provider.test/another-series"
        for series, episode in ((81, "7000000099"), (81, "abc"), (82, "7000000002"), (83, "7000000002"), ("x", "7000000002")):
            self.assertEqual(self.play(series, episode), 404, (series, episode))
        self.assertEqual(len(self.played), 1)

    def test_a_series_that_is_not_picked_plays_and_can_be_added(self):
        series = self.client.get("/api/tv/series/84").json()
        self.assertEqual((series["title"], series["picked"], len(series["episodes"])), ("Severance", False, 4))
        self.assertEqual(self.play(84, "7000000002"), 200)
        self.assertEqual(self.client.put("/api/tv/series/84/picked").status_code, 200)
        self.assertEqual({s["id"] for s in self.client.get("/api/tv/series").json()["series"]}, {"81", "84"})
        self.assertEqual(self.client.delete("/api/tv/series/84/picked").status_code, 200)
        self.assertEqual({s["id"] for s in self.client.get("/api/tv/series").json()["series"]}, {"81"})
        for number in ("82", "83"):
            self.assertEqual(self.client.put(f"/api/tv/series/{number}/picked").status_code, 404)

    def test_skipping_around_does_not_ask_the_provider_again(self):
        self.play(81, "7000000002")
        self.play(81, "7000000002")
        self.assertEqual(self.asked, 1)
        self.urls.clear()                           # dropped from the shared cache
        self.assertEqual((self.play(81, "7000000002"), self.asked), (200, 2))

    def test_a_failed_episode_is_looked_up_again(self):
        self.status = 502
        self.play(81, "7000000002")
        self.play(81, "7000000002")
        self.assertEqual(self.asked, 2)


if __name__ == "__main__":
    unittest.main()
