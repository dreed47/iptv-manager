"""Simple view hides pages and jargon, and changes nothing else."""
import asyncio
import os
import re
import unittest
from unittest import mock

import config
import models
import provider_login
import provider_setup
import simple_view
import xtream_server_routes as xtream
from test_pages import PagesCase
from test_setup import FORM, SetupCase, answer

PAGES = ("/", "/channels", "/library", "/provider", "/providers", "/providers/2", "/hdhomerun", "/logos", "/tools", "/more")
NEW = {"server": "http://provider.test", "username": "person", "password": "", "streams": "3"}


class NewInstall(SetupCase):
    def test_setup_turns_it_on(self):
        self.assertFalse(simple_view.is_on())
        with self.fetch():
            self.save()
            self.finish()
        self.assertTrue(simple_view.is_on())
        self.assertIn("Show everything", self.page("/"))

    def test_provider_page_needs_a_provider(self):
        self.assertEqual(self.goes("/provider"), "/setup")
        self.assertFalse(self.client.post("/provider", data=FORM).json()["ok"])
        self.assertFalse(self.client.post("/provider/test", data=FORM).json()["ok"])

    def test_full_setup_link(self):
        self.assertIn('value="/providers/new"', self.page("/setup"))


class More(PagesCase):
    """The page that explains the extra features."""

    def test_in_both_menus(self):
        for simple in ("0", "1"):
            self.client.post("/view", data={"simple": simple}, follow_redirects=False)
            self.assertIn('<a href="/more" class="nav-item', self.page("/"))
            self.assertIn('<a href="/more" class="nav-item active', self.page("/more"))

    def test_every_button_opens_a_page(self):
        links = set(re.findall(r'<a href="(/[^"#]*)[^"]*" class="btn', self.page("/more")))
        self.assertLessEqual({"/providers", "/hdhomerun", "/logos", "/tools", "/epg/channel-map", "/setup/finish"}, links)
        for link in links:
            self.assertEqual(self.client.get(link).status_code, 200, link)
        tools = self.page("/tools")
        for card in re.findall(r'href="/tools#([^"]+)"', self.page("/more")):
            self.assertIn(f'id="{card}"', tools)

    def test_vpn_and_antenna_fit_the_install(self):
        alone = self.page("/more")
        self.assertIn("/tools#vpnToolsTitle", alone)
        self.assertNotIn("Open IPTV Me<", alone)
        with mock.patch.object(config, "IPTV_ME_URL", "http://iptv-me.test"):
            together = self.page("/more")
        self.assertIn("/tools#vpnToolsTitle", together)
        self.assertIn("Open IPTV Me<", together)
        self.assertIn(':5110/settings#sources"', together)

    def test_vpn_says_whether_this_computer_is_ready(self):
        for url in ("", "http://iptv-me.test"):
            with mock.patch.object(config, "IPTV_ME_URL", url):
                with mock.patch("vpn_manager.device_ready", return_value=True):
                    self.assertIn("This computer is ready for it.", self.page("/more"))
                with mock.patch("vpn_manager.device_ready", return_value=False):
                    page = self.page("/more")
                self.assertNotIn("This computer is ready for it.", page)
                self.assertIn("easy-install.md#vpn" if url else "DEPLOYMENT.md#openvpn", page)


class SimpleCase(PagesCase):
    def switch(self, on, **form):
        reply = self.client.post("/view", data={"simple": "1" if on else "0", **form}, follow_redirects=False)
        self.assertEqual(reply.status_code, 303)
        return reply.headers["location"]

    def item(self):
        with models.SessionLocal() as db:
            return db.get(models.Item, 2)


class Switch(SimpleCase):
    def setUp(self):
        super().setUp()
        # These pages come with a made-up catalog that a build would replace.
        patch = mock.patch.object(xtream, "prepare_catalog")
        patch.start()
        self.addCleanup(patch.stop)

    def test_older_install_keeps_the_full_view(self):
        self.assertFalse(simple_view.is_on())
        home = self.page("/")
        self.assertIn("HDHomeRun + Xtream Proxy", home)
        self.assertIn("Use Simple view", home)
        self.assertIn("Use Simple view", self.page("/tools"))

    def test_there_and_back(self):
        before = {path: self.page(path) for path in PAGES}
        self.assertEqual(self.switch(True), "/")
        for path in PAGES:
            page = self.page(path)
            self.assertIn('href="/provider"', page, path)
            for hidden in ("/providers", "/hdhomerun", "/logos", "/tools"):
                self.assertNotIn(f'<a href="{hidden}" class="nav-item', page, path)
        self.assertEqual(self.switch(False), "/")
        for path in PAGES:
            self.assertEqual(self.page(path), before[path], path)

    def test_plain_words(self):
        self.switch(True)
        for path in ("/", "/library", "/provider", "/channels"):
            page = self.page(path)
            for word in ("Jellyfin", "HDHomeRun", "VPN", "Xtream"):
                self.assertNotIn(word, page, path)

    def test_only_known_pages_come_next(self):
        self.assertEqual(self.switch(False, next="/providers/new"), "/providers/new")
        for bad in ("https://bad.test", "//bad.test", "/api/x"):
            self.assertEqual(self.switch(False, next=bad), "/")

    def test_missing_table_means_full_view(self):
        models.AppConfig.__table__.drop(models.SessionLocal().get_bind())
        self.assertFalse(simple_view.is_on())


class FirstCatalog(SimpleCase):
    """A new install has no list of movies and series until the first build."""

    def setUp(self):
        super().setUp()
        self.path = os.path.join(self.dir, "catalog_2.db")
        os.remove(self.path)

    def test_pages_wait_for_it(self):
        with mock.patch.object(xtream, "prepare_catalog") as prepare:
            self.assertIn("Getting movies and series ready", self.page("/library"))
            self.assertFalse(os.path.exists(self.path))
            open(self.path, "w").close()    # what an older version left behind
            self.assertIn("Getting movies and series ready", self.page("/library?q=heat"))
            self.switch(True)
            self.assertEqual(self.page("/").count("Getting ready"), 2)
        self.assertEqual(prepare.call_args_list, [mock.call(2)] * 3)

    def playlist(self):
        with open(os.path.join(self.dir, "xtream_playlist_2.m3u"), "w") as playlist:
            playlist.write('#EXTM3U\n#EXTINF:-1 tvg-id="" tvg-name="Heat" group-title="VOD",Heat\n'
                           "http://provider.test/movie/person/secret/7.mp4\n")

    def test_the_build_makes_it_ready(self):
        self.playlist()
        asyncio.run(xtream._prepare(2))
        self.assertTrue(xtream.catalog_ready(2))
        self.assertNotIn("Getting movies and series ready", self.page("/library"))
        self.switch(True)
        self.assertNotIn("Getting ready", self.page("/"))

    def test_missing_lists_keep_the_catalog(self):
        super().setUp()
        asyncio.run(xtream._prepare(2))
        self.assertGreater(os.path.getsize(os.path.join(self.dir, "catalog_2.db")), 0)
        self.assertTrue(xtream.catalog_ready(2))

    def test_a_failed_build_is_not_an_error_page(self):
        self.playlist()
        with mock.patch.object(xtream, "_build_cache", side_effect=OSError("disk")):
            asyncio.run(xtream._prepare(2))
        self.assertFalse(xtream.catalog_ready(2))
        self.assertIn("Getting movies and series ready", self.page("/library"))


class Provider(SimpleCase):
    def ask(self, **user):
        return mock.patch.object(provider_setup, "_ask", return_value=answer(**user))

    def test_page_never_holds_the_password(self):
        self.switch(True)
        for path in ("/", "/provider"):
            self.assertNotIn("secret", self.page(path))
        self.assertIn("1 more provider.", self.page("/provider"))

    def test_empty_password_keeps_the_saved_one(self):
        with self.ask(max_connections="3") as ask:
            self.assertTrue(self.client.post("/provider/test", data=NEW).json()["ok"])
            reply = self.client.post("/provider", data=NEW).json()
        self.assertEqual(ask.call_args.args[0].password, "secret")
        self.assertEqual(reply, {"ok": True, "next": "/provider?success=Saved."})
        item = self.item()
        self.assertEqual((item.user_pass, item.max_sessions, item.name), ("secret", 3, "Main"))
        self.assertIn("Your account works", self.page("/provider"))

    def test_password_inside_a_link_wins(self):
        link = "http://new.test:80/get.php?username=me&password=other"
        with self.ask():
            reply = self.client.post("/provider", data={**NEW, "server": link, "username": ""}).json()
        self.assertIn("different%20provider", reply["next"])
        item = self.item()
        self.assertEqual((item.server_url, item.username, item.user_pass), ("http://new.test:80", "me", "other"))
        # The saved lists follow, so live TV keeps working.
        with open(f"{self.dir}/xtream_playlist_2.m3u") as playlist:
            self.assertIn("/me/other/", playlist.read())

    def test_wrong_login_is_not_saved(self):
        with self.ask(auth=0):
            reply = self.client.post("/provider", data={**NEW, "password": "wrong"}).json()
        self.assertFalse(reply["ok"])
        self.assertEqual(self.item().user_pass, "secret")

    def test_lists_that_could_not_follow(self):
        with self.ask(), mock.patch.object(provider_login, "apply_change", return_value=False):
            reply = self.client.post("/provider", data={**NEW, "password": "next"}).json()
        self.assertIn("?error=", reply["next"])

    def test_get_lists_comes_back_in_plain_words(self):
        for works, word in ((True, "success"), (False, "error")):
            with mock.patch("routes.do_fetch_m3u", return_value=(works, "Raw words", 1)), \
                    mock.patch("routes.queue_refresh_filtered"), mock.patch("routes._do_epg_refresh"):
                for form, start in (({"next": "/provider"}, "/provider?"), ({}, "/providers/2?"),
                                    ({"next": "//bad.test"}, "/providers/2?")):
                    to = self.client.post("/generate_m3u", data={"item_id": 2, **form},
                                          follow_redirects=False).headers["location"]
                    self.assertTrue(to.startswith(start + word), to)
                    self.assertEqual("Raw" in to, start == "/providers/2?")


if __name__ == "__main__":
    unittest.main()
