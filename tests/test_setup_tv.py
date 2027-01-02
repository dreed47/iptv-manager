"""The last two setup pages: play a channel in the browser, and connect a TV."""
import asyncio
import os
import re
import shutil
import subprocess
import unittest
from unittest import mock

from fastapi import HTTPException
from fastapi.responses import StreamingResponse

import config
import hdhomerun_routes
import iptv_me
import network_address
import setup_steps
from streaming import browser_ts
from test_pages import PagesCase


class PagesTest(PagesCase):
    def setUp(self):
        super().setUp()
        for target, value in ((mock.patch("setup_routes.next_page", return_value=None), None),
                              (mock.patch.object(config, "ADVERTISED_BASE_URL", "http://192.168.1.50:5005"), None),
                              (mock.patch.object(config, "HDHR_ADVERTISE_HOST", "192.168.1.50"), None)):
            target.start()
            self.addCleanup(target.stop)

    def get(self, path):
        return self.client.get(path, follow_redirects=False)

    def test_try_lists_the_added_channels(self):
        with mock.patch.object(hdhomerun_routes, "load_channel_lineup",
                               return_value=[{"GuideNumber": "7.1", "GuideName": "News <One>", "URL": "x"}]):
            page = self.get("/setup/try")
        self.assertIn('data-number="7.1"', page.text)
        self.assertIn("News &lt;One&gt;", page.text)

    def test_try_without_channels(self):
        with mock.patch.object(hdhomerun_routes, "load_channel_lineup", return_value=[]):
            page = self.get("/setup/try").text
        self.assertIn("Pick some channels first", page)
        self.assertNotIn("data-number=", page)

    def test_unfinished_setup_comes_first(self):
        with mock.patch("setup_routes.next_page", return_value="/setup"):
            for path in ("/setup/try", "/setup/popular", "/setup/teams", "/setup/tv"):
                self.assertEqual(self.get(path).headers["location"], "/setup")

    def test_why_a_channel_does_not_play(self):
        for status, detail, expected in ((503, "All provider connections in use", 409), (429, "Stopped", 409),
                                         (503, "Channel unavailable: 404", 502), (404, "No such channel", 502)):
            with mock.patch.object(hdhomerun_routes, "stream_channel", side_effect=HTTPException(status, detail)):
                self.assertEqual(self.get("/setup/try/7.1").status_code, expected, detail)

    def test_the_browser_plays_through_the_real_channel_address(self):
        seen = {}

        async def play_live(pool, url, client_ip, **viewer):
            seen.update(viewer, url=url)
            raise HTTPException(503, "Channel unavailable: 404")

        with mock.patch.dict(hdhomerun_routes._channel_source_urls, {"7.1": "http://provider.test/x.ts"}), \
                mock.patch.object(config, "STREAM_ENGINE", "engine"), \
                mock.patch.object(hdhomerun_routes.provider_pool, "play_live", play_live):
            self.assertEqual(self.get("/setup/try/7.1").status_code, 502)
        self.assertEqual((seen["url"], seen["backup"], seen["reserve"]), ("http://provider.test/x.ts", 0, 0))

    def test_channel_player_gets_browser_sound(self):
        with mock.patch.dict(hdhomerun_routes._channel_source_urls, {"7.1": "http://provider.test/x.ts"}):
            text = self.get("/player/7.1").text
        self.assertIn('url: "http://testserver/setup/try/7.1"', text)
        self.assertIn('const streamUrl = "http://testserver/auto/v7.1?reserve=0"', text)     # for VLC and IINA

    def test_tv_page_has_the_address(self):
        with mock.patch("network_address.question", return_value=None), \
                mock.patch("network_address.is_known", return_value=True):
            text = self.get("/setup/tv").text
        self.assertIn('data-copy="http://192.168.1.50:5005"', text)
        self.assertIn('data-copy="http://192.168.1.50:5005/epg.xml"', text)
        self.assertIn('href="http://192.168.1.50:5110/settings#sources"', text)
        self.assertIn('class="type">192.168.1.50:5110/tv<', text)
        self.assertLess(text.index("Install the IPTV Me server"), text.index("Get the Downloader app"))
        self.assertNotIn("Your TV is connected", text)

    def test_tv_page_asks_for_an_unknown_address(self):
        question = {"known": False, "current": "", "suggested": "192.168.1.60"}
        with mock.patch("network_address.question", return_value=question), \
                mock.patch("network_address.is_known", return_value=False):
            text = self.get("/setup/tv").text
        self.assertIn('name="page" value="tv"', text)
        self.assertNotIn("data-copy=", text)

    def test_the_address_form_returns_to_its_own_page(self):
        for page, start in (("tv", "/setup/tv?"), ("", "/?"), ("//evil.test", "/?")):
            reply = self.client.post("/network_address", data={"host": "not an address", "page": page},
                                     follow_redirects=False)
            self.assertTrue(reply.headers["location"].startswith(start), page)


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "needs FFmpeg")
class StepsTest(PagesCase):
    """The step bar, and Back, Skip and Next."""
    KNOWN = {"people": [{"id": 1, "name": "Me", "kids": False}], "only_me": True, "key": False, "chosen": {}, "teams": 0}
    SPORTS = [{"key": "nfl", "name": "NFL", "teams": [("CHI", "Chicago Bears")]}]

    def setUp(self):
        super().setUp()
        self.lineup, self.known = [], dict(self.KNOWN)
        for patch in (mock.patch.object(config, "IPTV_ME_URL", "http://iptv-me:5110"),
                      mock.patch.object(config, "HDHR_ADVERTISE_HOST", "192.168.1.50"),
                      mock.patch.object(network_address, "learn"),
                      mock.patch.object(network_address, "is_known", return_value=True),
                      mock.patch.object(iptv_me, "connect", return_value=False),
                      mock.patch.object(iptv_me, "sports", return_value=self.SPORTS),
                      mock.patch.object(iptv_me, "overview", side_effect=lambda: self.known),
                      mock.patch.object(hdhomerun_routes, "load_channel_lineup", side_effect=lambda db: self.lineup)):
            patch.start()
            self.addCleanup(patch.stop)

    def steps(self):
        steps, _, _ = setup_steps.look(self.known)
        return [step.name for step in steps if step.done]

    def buttons(self, path):
        """Where Back, Skip and Next go. A button that sends a form has no address."""
        box = self.page(path).split('<div class="buttons">')[1].split("</div>")[0]
        found = {words: address for address, words in re.findall(r'href="([^"]*)"[^>]*>([^<]+)</a>', box)}
        return found | {words: "" for words in re.findall(r"<button[^>]*>([^<]+)</button>", box)}

    def test_each_step_is_marked_when_it_is_done(self):
        self.assertEqual(self.steps(), ["Provider"])
        self.lineup = [{"GuideNumber": "7", "GuideName": "News", "URL": "x"}]
        self.known |= {"only_me": False, "key": True, "teams": 2}
        self.assertEqual(self.steps(), ["Provider", "Channels", "People", "Streaming", "Teams"])
        self.assertEqual(self.client.post("/setup/tried").json(), {"ok": True})
        self.assertEqual(self.client.post("/setup/tv", follow_redirects=False).headers["location"], "/setup/finish")
        self.assertEqual(self.steps(), [step[1] for step in setup_steps.STEPS])
        with mock.patch("network_address.is_known", return_value=True):
            text = self.page("/setup/tv")
        self.assertLess(text.index("Your TV is connected"), text.index("<summary>Connect another TV"))
        self.assertLess(text.index("<summary>Connect another TV"), text.index("Get the Downloader app"))
        self.assertIn("Everything is set up", self.page("/setup/finish"))

    def test_back_and_skip_follow_the_order(self):
        pages = [setup_steps._href(step[0]) for step in setup_steps.STEPS] + [setup_steps.FINISH]
        self.assertEqual(self.buttons("/setup"), {"Next": "/setup/channels"})
        for before, page, following in zip(pages, pages[1:], pages[2:]):
            if page in ("/setup/channels", "/setup/try"):
                continue        # without channels there is nothing to try
            found = self.buttons(page)
            self.assertEqual((found["Back"], found["Skip"]), (before, following), page)
        self.assertEqual(self.buttons("/setup/channels")["Skip"], "/setup/people")
        self.assertEqual(self.buttons("/setup/finish"), {"Back": "/setup/tv", "Open IPTV Me": "http://192.168.1.50:5110"})
        self.assertIn('<a href="/">Go to the server', self.page("/setup/finish"))

    def test_a_finished_step_has_no_skip(self):
        self.known |= {"only_me": False, "key": True, "teams": 2}
        for page in ("people", "popular", "teams"):
            self.assertNotIn("Skip", self.buttons(f"/setup/{page}"), page)

    def test_every_step_says_what_it_does_on_the_tv(self):
        self.lineup = [{"GuideNumber": "7", "GuideName": "News", "URL": "x"}]
        for step in setup_steps.STEPS:
            page = self.page(setup_steps._href(step[0]))
            self.assertIn('class="on-tv"', page, step[0])
            self.assertIn(f'>{step[1]}</', page, step[0])

    def test_the_last_page_puts_it_on_a_phone(self):
        page = self.page("/setup/finish")
        self.assertIn('href="http://192.168.1.50:5110"', page)
        self.assertIn("Add to Home Screen", page)
        network_address.is_known.return_value = False       # a wrong address is worse than none
        self.assertNotIn("Put it on your phone", self.page("/setup/finish"))
        self.assertEqual(self.buttons("/setup/finish"), {"Back": "/setup/tv", "Go to Home": "/"})

    def test_a_separate_iptv_me_has_to_answer(self):
        def answer(status, body):
            return mock.Mock(status_code=status, json=mock.Mock(return_value=body))
        with mock.patch.object(config, "IPTV_ME_URL", ""), mock.patch.object(iptv_me.requests, "get") as get:
            self.known = None
            get.return_value = answer(200, {"people": []})
            self.assertEqual(self.buttons("/setup/finish")["Open IPTV Me"], "http://192.168.1.50:5110")
            self.assertIn("Put it on your phone", self.page("/setup/finish"))
            for wrong in (answer(404, {}), answer(200, {"other": 1}), answer(200, [])):
                get.return_value = wrong
                self.assertFalse(iptv_me.has_page())
            get.side_effect = iptv_me.requests.ConnectionError
            self.assertEqual(self.buttons("/setup/finish")["Go to Home"], "/")

    def test_without_iptv_me_the_list_is_shorter(self):
        with mock.patch.object(config, "IPTV_ME_URL", ""), mock.patch("iptv_me.has_page", return_value=False):
            self.known = None
            page = self.page("/setup/finish")
        self.assertNotIn("Streaming", page)
        self.assertNotIn("Put it on your phone", page)
        self.assertIn("All 4 steps", page)


class BrowserSoundTest(PagesCase):
    def run_response(self, leave_after=None, chunks=1):
        made = subprocess.run(
            [shutil.which("ffmpeg"), "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=s=320x180:r=25",
             "-f", "lavfi", "-i", "sine", "-t", "3", "-c:v", "mpeg2video", "-c:a", "ac3", "-f", "mpegts", "-"],
            capture_output=True, check=True).stdout
        self.closed, sent, processes = False, [], []
        real = asyncio.create_subprocess_exec

        async def remember(*args, **more):
            processes.append(await real(*args, **more))
            return processes[-1]

        async def main():
            gone = asyncio.Event()

            async def body():
                try:
                    for _ in range(chunks):
                        yield made
                        await asyncio.sleep(0)
                    if leave_after:
                        await asyncio.sleep(60)
                finally:
                    self.closed = True

            async def receive():
                await gone.wait()
                return {"type": "http.disconnect"}

            async def send(message):
                sent.append(message)
                if leave_after and len(sent) > leave_after:
                    gone.set()

            with mock.patch("asyncio.create_subprocess_exec", remember):
                await browser_ts.BrowserResponse(StreamingResponse(body()))(
                    {"type": "http", "asgi": {"spec_version": "2.3"}}, receive, send)

        asyncio.run(asyncio.wait_for(main(), 30))
        self.assertIsNotNone(processes[0].returncode)
        return sent

    def test_sound_becomes_aac(self):
        sent = self.run_response()
        self.assertEqual(sent[0]["status"], 200)
        self.assertEqual(sent[-1], {"type": "http.response.body", "body": b""})
        path = os.path.join(self.dir, "out.ts")
        with open(path, "wb") as out:
            out.write(b"".join(m["body"] for m in sent[1:]))
        codecs = subprocess.run([shutil.which("ffprobe"), "-v", "error", "-show_entries", "stream=codec_name", "-of",
                                 "csv=p=0", path], capture_output=True, text=True, check=True).stdout.split()
        self.assertEqual(sorted(set(codecs)), ["aac", "mpeg2video"])

    def test_leaving_stops_everything(self):
        self.run_response(leave_after=1, chunks=2)
        self.assertTrue(self.closed)


if __name__ == "__main__":
    unittest.main()
