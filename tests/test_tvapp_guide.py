import os
import tempfile
import time
import unittest
from unittest import mock

import tvapp_guide

NOW = 1_800_000_000


def stamp(at):
    return time.strftime("%Y%m%d%H%M%S +0000", time.gmtime(at))


def xmltv(channels, shows):
    """channels: {id: name}. shows: (id, start, end, title), with times in hours from now."""
    names = "".join(f'<channel id="{i}"><display-name>{n}</display-name></channel>' for i, n in channels.items())
    return f"<tv>{names}" + "".join(
        f'<programme channel="{i}" start="{stamp(NOW + a * 3600)}" stop="{stamp(NOW + b * 3600)}"><title>{t}</title>'
        f"<sub-title>Part 1</sub-title><desc>{'word ' * 100}</desc></programme>" for i, a, b, t in shows) + "</tv>"


class GuideTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dir, self.web, self.down, self.downloads = folder.name, {}, False, []
        for name, value in (("M3U_DIR", self.dir), ("EPG_XML_SOURCES", ["http://guide.test/epg_US.xml"]),
                            ("EPG_USE_PROVIDER_DATA", True), ("EPG_CACHE_MAX_AGE", 86400)):
            self.patch(tvapp_guide.config, name, value)
        self.patch(tvapp_guide, "_in_process", self.here)
        for kept in (tvapp_guide._names_read, tvapp_guide._failed):
            kept.clear()
            self.addCleanup(kept.clear)

    def patch(self, *args):
        patch = mock.patch.object(*args)
        patch.start()
        self.addCleanup(patch.stop)

    def here(self, work, *args):
        """Instead of another process and the internet."""
        if work is tvapp_guide.download:
            self.downloads.append(args[0])
            if self.down:
                return False
            path = os.path.join(self.dir, "web.xml")
            with open(path, "w") as f:
                f.write(self.web[args[0]])
            work, args = tvapp_guide.store, (path, args[1])
        try:
            work(*args, now=NOW)
        except ValueError:
            return False
        return True

    def us(self, channels, shows=None):
        self.web["http://guide.test/epg_US.xml"] = xmltv(
            channels, shows or [(i, 0, 1, f"On {n}") for i, n in channels.items()])

    def provider(self, channels):
        path = os.path.join(self.dir, "epg_7.xml")
        with open(path, "w") as f:
            f.write(xmltv(channels, [(i, 0, 1, f"{n} live") for i, n in channels.items()]))
        return path

    def titles(self, *channels, **more):
        return [[s["title"] for s in shows] for shows in tvapp_guide.listings(7, list(channels), now=NOW + 60, **more)]

    def test_a_show_has_what_the_app_needs_and_everything_stays_in_the_temp_folder(self):
        self.us({"1": "Garden"}, [("1", 1, 2, "Later"), ("1", -1, 1, "Now"), ("1", -3, -1, "Over"),
                                  ("1", 0.5, 1.5, "Overlaps"), ("1", 2, 3, "Garden"), ("1", 60, 61, "Too far off")])
        shows = tvapp_guide.listings(7, ["US: GARDEN HD"], now=NOW)[0]
        self.assertEqual([s["title"] for s in shows], ["Now", "Later"])
        self.assertEqual((shows[0]["start"], shows[0]["end"], shows[0]["episode"]), (NOW - 3600, NOW + 3600, "Part 1"))
        self.assertTrue(shows[0]["about"].endswith("word…"))
        self.assertLessEqual(len(shows[0]["about"]), tvapp_guide.ABOUT_LENGTH + 1)
        self.assertTrue(all(s["db"].startswith(self.dir) for s in tvapp_guide.sources(7)))
        self.assertEqual([f for f in os.listdir(self.dir) if f.endswith(".tmp")], [])

    def test_the_offset_moves_the_shows(self):
        self.us({"1": "Garden"}, [("1", -2, -1, "Before"), ("1", -1, 1, "Now")])
        shows = tvapp_guide.listings(7, ["US: Garden"], offset_hours=1, now=NOW)[0]
        self.assertEqual([(s["title"], s["start"]) for s in shows], [("Now", NOW)])

    def test_names_that_are_the_same_channel(self):
        self.us({"1": "HGTV", "2": "FS1", "3": "History", "4": "Movies East", "5": "Movies West", "6": "WXYZ-DT"})
        self.assertEqual(self.titles(
            "US: HGTV FHD", "US: Home and Garden Television", "US: HISTORY CHANNEL", "US: MOVIES", "US: MOVIES PACIFIC",
            "US: ABC (WXYZ) SOMEWHERE", "PRIME: HISTORY"),
            [["On HGTV"], ["On HGTV"], ["On History"], ["On Movies East"], ["On Movies West"], ["On WXYZ-DT"], ["On History"]])

    def test_a_doubtful_match_is_no_match(self):
        self.us({"1": "Mega", "2": "WXYZ-DT", "3": "Weather Channel", "4": "Weather Network", "5": "Movies"})
        self.assertEqual(self.titles(
            "UK: MEGA", "GO: MEGA", "M+: MEGA", "US: ABC WXYZ-D2", "US: MOVIES +1", "US: MOVIES 2", "US: WEATHER", "US: Nothing"),
            [[]] * 8)

    def test_the_provider_fills_in_and_serves_other_countries(self):
        self.us({"1": "Garden"})
        self.provider({"a": "US: Garden", "b": "UK: Garden", "c": "US: Films"})
        self.assertEqual(self.titles("US: Garden", "UK: Garden", "US: Films"),
                         [["On Garden"], ["UK: Garden live"], ["US: Films live"]])

    def test_the_provider_file_is_read_again_only_when_it_changed(self):
        self.us({"1": "Garden"})
        path = self.provider({"b": "UK: Old"})
        self.assertEqual(self.titles("UK: Old"), [["UK: Old live"]])
        with mock.patch.object(tvapp_guide, "_in_process", side_effect=AssertionError("read again")):
            self.titles("UK: Old")
        self.provider({"b": "UK: Newer"})
        os.utime(path, ns=(1, 1))
        self.assertEqual(self.titles("UK: Old", "UK: Newer"), [[], ["UK: Newer live"]])

    def test_a_download_that_fails_waits_and_keeps_the_old_listings(self):
        self.us({"1": "Garden"})
        self.titles("US: Garden")
        self.titles("US: Garden")
        self.assertEqual(len(self.downloads), 1)
        old = tvapp_guide.sources(7)[0]["db"]
        os.utime(old, (1, 1))
        self.down = True
        self.assertEqual([self.titles("US: Garden"), self.titles("US: Garden")], [[["On Garden"]]] * 2)
        self.assertEqual(len(self.downloads), 2)

    def test_a_guide_without_coming_shows_does_not_replace_a_good_one(self):
        self.us({"1": "Garden"})
        self.titles("US: Garden")
        os.utime(tvapp_guide.sources(7)[0]["db"], (1, 1))
        self.us({"1": "Garden"}, [("1", -90, -80, "Old")])
        self.assertEqual(self.titles("US: Garden"), [["On Garden"]])

    def test_nothing_is_downloaded_when_no_channel_is_asked_for(self):
        self.assertEqual(tvapp_guide.listings(7, []), [])
        self.assertEqual(self.downloads, [])

    def test_an_error_is_logged_without_an_address(self):
        with self.assertLogs("tvapp_guide", "WARNING") as log, self.assertRaises(SystemExit), \
                mock.patch.object(tvapp_guide.requests, "get", side_effect=OSError("http://guide.test/?password=secret")):
            tvapp_guide._quietly(tvapp_guide.download, "http://guide.test/?password=secret", os.path.join(self.dir, "x.db"))
        self.assertNotIn("secret", str(log.output))


class ProcessTest(unittest.TestCase):
    def test_a_source_is_read_in_another_process(self):
        with tempfile.TemporaryDirectory() as folder:
            xml, db = os.path.join(folder, "a.xml"), os.path.join(folder, "a.db")
            start, end = (time.strftime("%Y%m%d%H%M%S +0000", time.gmtime(time.time() + s)) for s in (0, 3600))
            with open(xml, "w") as f:
                f.write('<tv><channel id="1"><display-name>A</display-name></channel>'
                        f'<programme channel="1" start="{start}" stop="{end}"><title>B</title></programme></tv>')
            self.assertTrue(tvapp_guide._in_process(tvapp_guide.store, xml, db, "s"))
            self.assertEqual(tvapp_guide._stored_stamp(db), "s")
            self.assertFalse(tvapp_guide._in_process(tvapp_guide.store, xml + "x", db, "t"))
            self.assertEqual(tvapp_guide._stored_stamp(db), "s")


if __name__ == "__main__":
    unittest.main()
