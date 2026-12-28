"""A changed provider login reaches every saved list. Nothing here touches real files."""
import os
from unittest import mock

import config
import hdhomerun_routes
import models
import provider_login
import xtream_server_routes
import test_pages

HDHR = (
    "#EXTM3U\n"
    '#EXTINF:-1 tvg-chno="5" tvg-logo="http://pictures.test/person/secret/5.png" x-item-id="2",Five\n'
    "http://provider.test/live/person/secret/5.ts\n"
    '#EXTINF:-1 tvg-chno="6" x-item-id="3",Six\n'
    "http://provider.test/live/person/secret/6.ts\n"
)
RAW = b"#EXTM3U\r\n#EXTINF:-1,Caf\xe9\r\nhttp://other.test/movie/person/secret/7.mp4\r\n"


class ProviderLoginTest(test_pages.PagesCase):
    def setUp(self):
        super().setUp()
        for module, name, value in (
            (hdhomerun_routes, "_channel_source_urls", {}), (hdhomerun_routes, "_channel_names", {}),
            (hdhomerun_routes, "_channel_item_id", {}), (hdhomerun_routes, "_source_url_to_guide", {}),
            (xtream_server_routes, "_episode_cache", {9: "http://provider.test/series/person/secret/9.mp4"}),
            (xtream_server_routes, "_vod_url_cache", {8: "http://provider.test/movie/person/secret/8.mp4"}),
        ):
            patch = mock.patch.object(module, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.write("hdhr_filtered_playlist.m3u", HDHR.encode())
        self.write("raw_playlist_2.m3u", RAW)
        with models.SessionLocal() as db:
            hdhomerun_routes.load_channel_lineup(db)

    def write(self, name, data):
        with open(os.path.join(self.dir, name), "wb") as f:
            f.write(data)

    def read(self, name):
        with open(os.path.join(self.dir, name), "rb") as f:
            return f.read()

    def save(self, path="/providers/2", **changes):
        form = {"name": "Main", "slug": "main", "server_url": "http://provider.test", "username": "person",
                "user_pass": "secret", "proxy_username": "tv", "proxy_password": "tv", **changes}
        reply = self.client.post(path, data=form, follow_redirects=False)
        self.assertEqual(reply.status_code, 303)
        return reply.headers["location"]

    def test_new_password_reaches_every_list(self):
        self.assertIn("success", self.save(user_pass="fresh!"))
        hdhr = self.read("hdhr_filtered_playlist.m3u").decode()
        self.assertEqual(hdhr, HDHR.replace("live/person/secret/5.ts", "live/person/fresh!/5.ts"))
        self.assertIn(b"/live/person/fresh!/1.ts", self.read("xtream_playlist_2.m3u"))
        self.assertEqual(self.read("raw_playlist_2.m3u"), RAW.replace(b"secret", b"fresh!"))
        self.assertEqual([n for n in os.listdir(self.dir) if n.endswith(".tmp")], [])

    def test_playing_uses_the_new_password_at_once(self):
        self.save(user_pass="fresh!")
        self.assertEqual(hdhomerun_routes._channel_source_urls,
                         {"5": "http://provider.test/live/person/fresh!/5.ts",
                          "6": "http://provider.test/live/person/secret/6.ts"})
        self.assertEqual(hdhomerun_routes._source_url_to_guide["http://provider.test/live/person/fresh!/5.ts"], "5")
        self.assertIn("/fresh!/", xtream_server_routes._episode_cache[9])
        self.assertIn("/fresh!/", xtream_server_routes._vod_url_cache[8])

    def test_a_wrong_password_can_be_corrected(self):
        before = self.read("hdhr_filtered_playlist.m3u")
        self.save(user_pass="typo")
        self.save(user_pass="secret")
        self.assertEqual(self.read("hdhr_filtered_playlist.m3u"), before)

    def test_new_server_address_follows_too(self):
        self.save(server_url="http://moved.test/")
        self.assertIn(b"http://moved.test/live/person/secret/1.ts", self.read("xtream_playlist_2.m3u"))
        self.assertEqual(self.read("raw_playlist_2.m3u"), RAW)

    def test_same_length_password_is_noticed_by_the_caches_and_keeps_the_age(self):
        path = os.path.join(self.dir, "xtream_playlist_2.m3u")
        os.utime(path, (1000, 1000))
        self.save(user_pass="sEcret")
        self.assertEqual(os.path.getmtime(path), 1001)

    def test_saving_without_a_new_login_leaves_the_lists_alone(self):
        with mock.patch.object(provider_login, "_swap_file") as swap:
            self.save(name="Renamed")
        swap.assert_not_called()

    def test_the_older_settings_form_does_the_same(self):
        self.save("/settings", user_pass="fresh!")
        self.assertIn(b"/fresh!/5.ts", self.read("hdhr_filtered_playlist.m3u"))

    def test_a_failed_update_is_reported(self):
        with mock.patch.object(provider_login, "_swap_file", side_effect=OSError("disk full")):
            self.assertIn("error=Provider+saved", self.save(user_pass="fresh!"))

    def test_an_empty_old_login_changes_nothing(self):
        old, new = provider_login.Login("http://a.test", "", ""), provider_login.Login("http://a.test", "u", "p")
        self.assertTrue(provider_login.apply_change(2, old, new))
        self.assertEqual(self.read("hdhr_filtered_playlist.m3u").decode(), HDHR)

    def test_uses_the_temp_folder(self):
        self.assertEqual(config.M3U_DIR, self.dir)
