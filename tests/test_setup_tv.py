"""The last two setup pages: play a channel in the browser, and connect a TV."""
import asyncio
import os
import shutil
import subprocess
import unittest
from unittest import mock

from fastapi import HTTPException
from fastapi.responses import StreamingResponse

import config
import hdhomerun_routes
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

    def test_try_without_channels_goes_on(self):
        with mock.patch.object(hdhomerun_routes, "load_channel_lineup", return_value=[]):
            self.assertEqual(self.get("/setup/try").headers["location"], "/setup/people")

    def test_unfinished_setup_comes_first(self):
        with mock.patch("setup_routes.next_page", return_value="/setup"):
            for path in ("/setup/try", "/setup/popular", "/setup/teams", "/setup/tv"):
                self.assertEqual(self.get(path).headers["location"], "/setup")

    def test_why_a_channel_does_not_play(self):
        for status, detail, expected in ((503, "All provider connections in use", 409), (429, "Stopped", 409),
                                         (503, "Channel unavailable: 404", 502), (404, "No such channel", 502)):
            with mock.patch.object(hdhomerun_routes, "stream_channel", side_effect=HTTPException(status, detail)):
                self.assertEqual(self.get("/setup/try/7.1").status_code, expected, detail)

    def test_channel_player_gets_browser_sound(self):
        with mock.patch.dict(hdhomerun_routes._channel_source_urls, {"7.1": "http://provider.test/x.ts"}):
            text = self.get("/player/7.1").text
        self.assertIn('url: "http://testserver/setup/try/7.1"', text)
        self.assertIn('const streamUrl = "http://testserver/auto/v7.1"', text)     # for VLC and IINA

    def test_tv_page_has_the_address(self):
        with mock.patch("network_address.question", return_value=None), \
                mock.patch("network_address.is_known", return_value=True):
            text = self.get("/setup/tv").text
        self.assertIn('data-copy="http://192.168.1.50:5005"', text)
        self.assertIn('data-copy="http://192.168.1.50:5005/epg.xml"', text)
        self.assertIn('href="http://192.168.1.50:5110"', text)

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
