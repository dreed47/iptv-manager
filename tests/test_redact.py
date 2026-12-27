import logging
import os
import re
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

import requests

from redact import RedactingFormatter, redact

USER, PASSWORD = "fakeuser", "fakepass9"


class RedactTests(unittest.TestCase):
    def assertHidden(self, text):
        out = redact(text)
        self.assertNotIn(USER, out)
        self.assertNotIn(PASSWORD, out)
        return out

    def test_every_url_form(self):
        q = f"username={USER}&password={PASSWORD}"
        for text in (
            f"http://tv.example:80/get.php?{q}&type=m3u_plus",
            f"HTTPConnectionPool(host='tv.example', port=80): Max retries exceeded with url: /player_api.php?{q} (Caused by X)",
            f"404 Client Error: Not Found for url: http://tv.example/live/{USER}/{PASSWORD}/12.ts",
            f"Max retries exceeded with url: /movie/{USER}/{PASSWORD}/12.mp4 (Caused by X)",
            f"for url: https://tv.example/series/{USER}/{PASSWORD}/12.mkv",
            f"for url: http://tv.example/{USER}/{PASSWORD}/12",
            f"for url: http://tv.example/{USER}/{PASSWORD}/12.ts",
            f"Max retries exceeded with url: /{USER}/{PASSWORD}/12 (Caused by X)",
            f"/timeshift/{USER}/{PASSWORD}/60/2026-01-01:10-00/12.ts",
            f"http://{USER}:{PASSWORD}@tv.example/x",
            f"GET /api/proxy_url?url=http%3A%2F%2Ftv.example%2Flive%2F{USER}%2F{PASSWORD}%2F12.ts",
            f"url=http%3A%2F%2Ftv.example%2Fget.php%3Fusername%3D{USER}%26password%3D{PASSWORD}%26type%3Dts",
            f'{{"user_info": {{"username": "{USER}", "password": "{PASSWORD}"}}}}',
            f'{{"username": "{USER}", "password": "{PASSWORD}',
        ):
            with self.subTest(text=text):
                self.assertHidden(text)

    def test_the_useful_part_stays(self):
        out = self.assertHidden(f"404 Client Error for url: http://tv.example/live/{USER}/{PASSWORD}/12.ts")
        self.assertEqual(out, "404 Client Error for url: http://tv.example/live/***/***/12.ts")
        for text in ("Saved 12 records (25 lines) from M3U URL", "http://tv.example:8080/player_api.php",
                     "Engine [ch 5] no data for 60s", "/app/data/library/movies/A (1999)/A.strm"):
            self.assertEqual(redact(text), text)

    def test_log_lines_and_tracebacks(self):
        formatter = RedactingFormatter(logging.Formatter("%(levelname)s %(message)s"))
        try:
            raise ValueError(f"http://tv.example/live/{USER}/{PASSWORD}/1.ts")
        except ValueError as exc:
            record = logging.LogRecord("x", logging.ERROR, "f", 1, "failed %s", (exc,), sys.exc_info())
        out = formatter.format(record)
        self.assertIn("Traceback", out)
        self.assertNotIn(USER, out)
        self.assertNotIn(PASSWORD, out)

    def test_app_log_handlers_are_wrapped(self):
        with open(os.path.join(os.path.dirname(__file__), "..", "main.py"), encoding="utf-8") as f:
            source = f.read()
        for call in re.findall(r"setFormatter\((\w+)", source):
            self.assertEqual(call, "RedactingFormatter")

    def test_failed_playlist_fetch_hides_the_login(self):
        import config
        import m3u_service
        item = SimpleNamespace(id=1, name="Fake", server_url="http://tv.example", username=USER, user_pass=PASSWORD,
                               m3u_refresh_hours=0)
        db = mock.MagicMock()
        db.query.return_value.filter.return_value.first.return_value = item

        def fail(url, **_):
            raise requests.exceptions.ConnectionError(f"Max retries exceeded with url: {url}")

        with tempfile.TemporaryDirectory() as folder, mock.patch.object(config, "M3U_DIR", folder), \
                mock.patch.object(m3u_service.requests, "get", side_effect=fail):
            ok, message, _ = m3u_service.do_fetch_m3u(1, db)
        self.assertFalse(ok)
        self.assertIn("Failed to fetch M3U", message)
        self.assertNotIn(USER, message)
        self.assertNotIn(PASSWORD, message)


if __name__ == "__main__":
    unittest.main()
