"""First setup: plain answers about the login, then the download. The provider here is made up."""
import json
import os
import time
import unittest
from unittest import mock

import requests

import config
import m3u_service
import models
import provider_setup
from test_pages import PagesCase

SECRET = "s3cret-Word"
FORM = {"server": "http://provider.test:8080", "username": "person", "password": SECRET}


def answer(code=200, body=None, **user):
    text = json.dumps({"user_info": {"auth": 1, "status": "Active", **user}}) if body is None else body
    return code, text.encode()


class TypedLogin(unittest.TestCase):
    def test_addresses(self):
        for typed, expected in (
            ("http://tv.test:8080", "http://tv.test:8080"), (" tv.test:8080/ ", "http://tv.test:8080"),
            ("HTTPS://TV.test/", "https://tv.test"), ("http://tv.test/player_api.php", "http://tv.test"),
            ("http://tv.test/panel/get.php?type=m3u", "http://tv.test/panel"), ("[2001:db8::1]:80", "http://[2001:db8::1]:80"),
            ("http://a:b@tv.test", "http://tv.test"), ("", ""), ("ftp://tv.test", ""), ("http://tv.test:port", ""), ("[", ""),
        ):
            self.assertEqual(provider_setup.read_login(typed, "u", "p")[0].server, expected, typed)

    def test_login_inside_a_link(self):
        link = "http://tv.test:80/get.php?username=me&password=a%26b&type=m3u_plus"
        login, _ = provider_setup.read_login(link, "", "")
        self.assertEqual((login.server, login.username, login.password), ("http://tv.test:80", "me", "a&b"))
        login, _ = provider_setup.read_login(link, " typed ", "word")
        self.assertEqual((login.username, login.password), ("typed", "word"))


class Answers(unittest.TestCase):
    def ask(self, *replies, **form):
        with mock.patch.object(provider_setup, "_ask", side_effect=replies) as asked, \
                mock.patch.object(provider_setup, "_ASK_AGAIN", 0):
            result, login = provider_setup.check(**{**FORM, **form})
        self.asked = asked.call_count
        self.assertNotIn(SECRET, json.dumps(result))
        self.assertNotIn("provider.test", json.dumps(result))
        return result, login

    def test_what_goes_wrong(self):
        for reply, words in (
            (requests.exceptions.ConnectTimeout(), "didn't answer in time"),
            (requests.exceptions.ConnectionError(f"http://provider.test/{SECRET}"), "Nothing answers"),
            (requests.exceptions.InvalidURL("bad"), "doesn't work"),
            (answer(401, ""), "refused this login"), (answer(503, ""), "has a problem"), (answer(429, ""), "has a problem"),
            (answer(200, "<html>"), "isn't an IPTV login"),
            (answer(200, "[]"), "isn't an IPTV login"), (answer(200, "{}"), "isn't an IPTV login"),
            (answer(auth=0), "Wrong username or password"), (answer(auth="0"), "Wrong username or password"),
            (answer(status="Expired"), "ended"), (answer(exp_date="1600000000"), "ended on September"),
            (answer(status="Banned"), "turned this account off"),
        ):
            result, _ = self.ask(reply)
            self.assertFalse(result["ok"])
            self.assertIn(words, result["message"])

    def test_not_found_is_asked_twice(self):
        missing = answer(404, "not here")
        self.assertIn("isn't an IPTV login", self.ask(missing, missing)[0]["message"])
        self.assertEqual(self.asked, 2)
        self.assertTrue(self.ask(missing, answer())[0]["ok"])

    def test_missing_parts_ask_nobody(self):
        for form in ({"server": ""}, {"server": "["}, {"username": " "}, {"password": ""}):
            result, _ = self.ask(**form)
            self.assertFalse(result["ok"])
            self.assertEqual(self.asked, 0)

    def test_it_works(self):
        result, _ = self.ask(answer(auth="1", max_connections="2", exp_date=str(int(time.time()) + 9e6)[:-2]))
        self.assertTrue(result["ok"])
        self.assertEqual(result["streams"], 2)
        self.assertIn("runs until", result["message"])
        for unknown in (None, "0", "many"):
            self.assertEqual(self.ask(answer(max_connections=unknown))[0]["streams"], 0)

    def test_https_is_tried_when_nobody_said_which(self):
        result, login = self.ask(requests.exceptions.ConnectionError(), answer(), server="provider.test")
        self.assertTrue(result["ok"])
        self.assertEqual(login.server, "https://provider.test")
        self.assertFalse(self.ask(requests.exceptions.ConnectionError(), answer())[0]["ok"])


class SetupCase(PagesCase):
    lists = {"get_live_streams": [{"stream_id": 1, "name": "One", "category_id": "1"}],
             "get_vod_streams": [], "get_series": []}

    def setUp(self):
        super().setUp()
        with models.SessionLocal() as db:
            db.query(models.Item).delete()
            db.query(models.AppConfig).delete()
            db.commit()
        for name in os.listdir(self.dir):
            if name.endswith(".m3u"):
                os.remove(os.path.join(self.dir, name))
        for name, value in (("_problem", ""), ("_step", ""), ("_running", False), ("_again", False), ("_WAITS", (0, 0))):
            patch = mock.patch.object(provider_setup, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        for patch in (mock.patch.object(provider_setup, "_ask", return_value=answer(max_connections="3")),
                      mock.patch.object(provider_setup, "run_hdhr_playlist_build")):
            patch.start()
            self.addCleanup(patch.stop)

    def fetch(self, works=True, channels=True):
        """A stand-in for the download."""
        def run(item_id, db, on_step):
            on_step("movie", live=7)
            with open(os.path.join(config.M3U_DIR, f"xtream_playlist_{item_id}.m3u"), "w") as f:
                f.write("#EXTM3U\n" + ("#EXTINF:-1,One\nhttp://x.test/1\n" if channels and works else ""))
            return works, f"Failed http://provider.test/{SECRET}", 0
        return mock.patch.object(provider_setup, "do_fetch_m3u", side_effect=run)

    def save(self, **form):
        return self.client.post("/setup/provider", data={**FORM, "streams": "2", **form}).json()

    def finish(self):
        for _ in range(200):
            status = self.client.get("/setup/status").json()
            if status["state"] != "getting":
                return status
            time.sleep(0.02)
        self.fail("setup never finished")

    def goes(self, path):
        reply = self.client.get(path, follow_redirects=False)
        return reply.headers.get("location") or reply.status_code

    def item(self):
        with models.SessionLocal() as db:
            return db.query(models.Item).one()


class FirstSetup(SetupCase):
    def test_from_nothing_to_channels(self):
        self.assertEqual(self.goes("/"), "/setup")
        self.assertEqual(self.goes("/setup/progress"), "/setup")
        self.assertIn("Test connection", self.page("/setup"))
        self.assertEqual(set(self.client.post("/setup/test", data=FORM).json()), {"ok", "message", "streams"})
        with self.fetch():
            self.assertEqual(self.save(), {"ok": True, "next": "/setup/progress"})
            with mock.patch.object(provider_setup, "state", return_value=(provider_setup.GETTING, self.item())), \
                    mock.patch.object(provider_setup, "resume"):
                page = self.page("/setup/progress")
            status = self.finish()
        self.assertEqual((status["state"], status["counts"]), ("done", {"live": 7}))
        item = self.item()
        self.assertEqual((item.server_url, item.username, item.user_pass, item.max_sessions, item.m3u_refresh_hours),
                         ("http://provider.test:8080", "person", SECRET, 2, 24))
        with models.SessionLocal() as db:
            self.assertEqual(models.get_app_config(db, "hdhr_provider_id"), str(item.id))
        self.assertEqual(self.goes("/"), 200)
        self.assertEqual(self.goes("/setup/progress"), "/setup")
        # The page's script writes a count in every row, and stops at a row without a place for it.
        for step in provider_setup.STEPS:
            self.assertRegex(page, rf'<li data-step="{step}">[^<]+<b></b></li>')
        self.assertFalse(self.save()["ok"])
        self.item()

    def test_change_the_login_later(self):
        with self.fetch():
            self.save()
            self.finish()
        page = self.page("/setup")
        self.assertIn("Change the login", page)
        self.assertIn('href="/setup/channels"', page)
        self.assertNotIn(SECRET, page)
        change = {**FORM, "password": "n3w"}
        with mock.patch.object(provider_setup, "_ask", return_value=answer()):
            reply = self.client.post("/setup/login", data=change, follow_redirects=False)
        self.assertTrue(reply.json()["next"].startswith("/setup?"), reply.text)
        self.assertEqual(self.item().user_pass, "n3w")
        self.assertNotIn("n3w", self.page("/setup"))

    def test_a_bad_login_saves_nothing(self):
        with mock.patch.object(provider_setup, "_ask", return_value=answer(auth=0)):
            self.assertFalse(self.save()["ok"])
        self.assertEqual(self.goes("/"), "/setup")

    def test_failed_then_again(self):
        for fetch in (self.fetch(works=False), self.fetch(channels=False)):
            with fetch:
                self.save()
                status = self.finish()
            self.assertEqual(status["state"], "failed")
            self.assertTrue(status["problem"])
            self.assertNotIn(SECRET, json.dumps(status))
        self.assertEqual(self.goes("/"), "/setup/progress")
        page = self.page("/setup")
        self.assertIn("person", page)
        self.assertNotIn(SECRET, page)
        with self.fetch():
            self.assertEqual(self.client.post("/setup/retry", follow_redirects=False).status_code, 303)
            self.assertEqual(self.finish()["state"], "done")

    def test_a_short_no_is_tried_again(self):
        good, seen = [False, False, True], []

        def run(item_id, db, on_step):
            seen.append(provider_setup.progress()["again"])
            with self.fetch(works=good.pop(0)):
                return provider_setup.do_fetch_m3u(item_id, db, on_step=on_step)
        with mock.patch.object(provider_setup, "do_fetch_m3u", side_effect=run):
            self.save()
            status = self.finish()
        self.assertEqual((status["state"], status["problem"], status["again"]), ("done", "", False))
        self.assertEqual(seen, [False, True, True])

    def test_a_changed_login_replaces_the_failed_one(self):
        with self.fetch(works=False):
            self.save()
            self.finish()
        with self.fetch():
            self.assertTrue(self.save(username="other")["ok"])
            self.assertEqual(self.finish()["state"], "done")
        self.assertEqual(self.item().username, "other")

    def test_fetched_by_hand_after_a_failure(self):
        with self.fetch(works=False):
            self.save()
            self.finish()
        with open(os.path.join(self.dir, f"xtream_playlist_{self.item().id}.m3u"), "w") as f:
            f.write("#EXTM3U\n#EXTINF:-1,One\nhttp://x.test/1\n")
        self.assertEqual(self.goes("/"), 200)

    def test_a_crash_is_a_failure(self):
        with mock.patch.object(provider_setup, "do_fetch_m3u", side_effect=RuntimeError("x")):
            self.save()
            self.assertEqual(self.finish()["state"], "failed")

    def test_goes_on_after_a_restart(self):
        with mock.patch.object(provider_setup, "_start"):
            self.save()                             # the app stops before anything arrives
        self.assertEqual(self.goes("/"), "/setup/progress")
        with self.fetch() as fetch:
            self.page("/setup/progress")
            self.assertEqual(self.finish()["state"], "done")
        self.assertEqual(fetch.call_count, 1)

    def test_the_real_download_reports_each_step(self):
        seen = []

        def get(url, **kwargs):
            reply = mock.Mock(status_code=200, content=b"", text="")
            reply.iter_content.return_value = []
            reply.json.return_value = {"user_info": {"auth": "1"}}
            return reply
        with mock.patch.object(provider_setup, "_start"):
            self.save()
        with mock.patch.object(m3u_service.requests, "get", side_effect=get), \
                mock.patch.object(m3u_service, "_get_list", side_effect=lambda url, headers: self.lists[url.rpartition("=")[2]]), \
                models.SessionLocal() as db:
            ok, _, _ = m3u_service.do_fetch_m3u(self.item().id, db, on_step=lambda step, **counts: seen.append((step, counts)))
        self.assertTrue(ok)
        self.assertEqual(seen, [("live", {}), ("movie", {"live": 1}), ("series", {"movie": 0}),
                                ("saving", {"series": 0}), ("guide", {})])


class OlderInstall(PagesCase):
    def test_nothing_changes(self):
        self.assertEqual(self.client.get("/", follow_redirects=False).status_code, 200)
        page = self.client.get("/setup").text
        self.assertIn("2 provider accounts", page)
        self.assertNotIn("Change the login", page)
        with mock.patch.object(provider_setup, "_ask", return_value=answer()), \
                mock.patch.object(provider_setup, "_start") as start:
            self.assertFalse(self.client.post("/setup/provider", data=FORM).json()["ok"])
            self.client.get("/setup/status")
            self.client.post("/setup/retry")
        start.assert_not_called()
        with models.SessionLocal() as db:
            self.assertEqual(db.query(models.Item).count(), 2)


if __name__ == "__main__":
    unittest.main()
