"""Which source channel each of our channels gets its listings from."""
import unittest
import xml.etree.ElementTree as ET

import epg_manager


def source(channels):
    """An XMLTV source from {id: name} or {id: (name, shows)}. A channel has one show unless it says otherwise."""
    elements, shows = [], []
    for number, value in channels.items():
        name, count = value if isinstance(value, tuple) else (value, 1)
        channel = ET.Element("channel", id=number)
        ET.SubElement(channel, "display-name").text = name
        elements.append(channel)
        for hour in range(count):
            show = ET.Element("programme", channel=number, start=f"203001010{hour}0000 +0000", stop=f"203001010{hour + 1}0000 +0000")
            ET.SubElement(show, "title").text = f"Show on {name}"
            shows.append(show)
    return elements, shows


def ours(name, tvg_id="ours", **more):
    clean = epg_manager._strip_prefix(name)
    return {"tvg_id": tvg_id, "tvg_chno": "", "raw_name": name, "clean_name": clean, "norm": epg_manager._normalize(clean),
            "logo": "", "epg_skip": False, **more}


def match(name, *sources, channel_map=None):
    """The source channel that one channel of ours gets, or None."""
    _, matched = epg_manager.build_epg_xml([ours(name)], [source(s) for s in sources], channel_map)
    return matched["ours"]["src_id"] if "ours" in matched else None


class MatchTest(unittest.TestCase):
    def test_other_names_for_the_same_channel(self):
        for name, theirs in (
            ("US: A&E HD", "A and E HD East"),
            ("US: E! ENTERTAINMENT HD", "E! Entertainment Television HD"),
            ("US: FXM HD", "FX Movie Channel HD"),
            ("US: ION", "ION Television HD"),
            ("US: OWN HD", "Oprah Winfrey Network HD"),
            ("US: C-SPAN 1 HD", "CSPAN"),
            ("US: NEWS NATION HD", "NewsNation"),
            ("US: FOX SPORTS 1 HD", "FS1 HD"),
            ("US: FOX SPORTS 2 HD", "FS2 HD"),
            ("US: ESPN U HD", "ESPNU HD"),
            ("US: SHOWTIME HD", "Paramount+ with Showtime HD"),
        ):
            with self.subTest(name):
                self.assertEqual(match(name, {"1": theirs}), "1")

    def test_the_right_channel_wins_over_one_that_looks_like_it(self):
        for name, wrong, right in (
            ("US: DISCOVERY HD", "Discovery en Español", "Discovery Channel HD"),
            ("US: HISTORY HD", "History Channel En Español", "History HD"),
            ("US: THE WEATHER CHANNEL HD", "Weather Nation TV HD", "The Weather Channel HD"),
            ("US: ESPN HD", "ESPN Deportes HD", "ESPN HD"),
            ("US: HALLMARK HD", "Hallmark Family", "Hallmark Channel HD"),
            ("US: LIFETIME HD", "Lifetime Real Women", "Lifetime HD"),
            ("US: STARZ HD", "Starz Encore (Pacific)", "Starz HD"),
            ("US: TBS HD", "TBS HD (Pacific)", "TBS HD"),
            ("US: AMC HD", "AMC+ HD", "AMC HD"),
        ):
            for order in ((wrong, right), (right, wrong)):
                with self.subTest(name, order=order):
                    self.assertEqual(match(name, {n: n for n in order}), right)

    def test_the_right_name_in_a_later_source_wins_over_a_look_alike(self):
        self.assertEqual(match("US: ESPN HD", {"a": "ESPN Deportes HD"}, {"b": "ESPN HD"}), "b")

    def test_the_first_source_wins_when_both_have_the_channel(self):
        self.assertEqual(match("US: ESPN HD", {"a": "ESPN HD"}, {"b": "ESPN HD"}), "a")

    def test_a_source_channel_without_shows_is_no_use(self):
        self.assertEqual(match("US: ESPN HD", {"a": ("ESPN HD", 0)}, {"b": "ESPN HD"}), "b")
        self.assertEqual(match("US: ESPN HD", {"ours": ("Something", 0), "b": "ESPN HD"}), "b")
        self.assertIsNone(match("US: ESPN HD", {"a": ("ESPN HD", 0)}))

    def test_the_same_id_comes_before_the_name(self):
        self.assertEqual(match("US: ESPN HD", {"a": "ESPN HD", "ours": "Anything"}), "ours")

    def test_a_chosen_channel_always_wins(self):
        self.assertEqual(match("US: ESPN HD", {"ours": "ESPN HD", "b": "Other"}, channel_map={"ours": "b"}), "b")

    def test_a_look_alike_is_still_better_than_nothing(self):
        self.assertEqual(match("US: STARZ HD", {"a": "Starz (Pacific)"}), "a")

    def test_a_loop_channel_gets_no_listings(self):
        _, matched = epg_manager.build_epg_xml([ours("24/7: ESPN", epg_skip=True)], [source({"a": "ESPN"})])
        self.assertEqual(matched, {})

    def test_a_channel_listed_twice_gets_the_shows_twice(self):
        xml, matched = epg_manager.build_epg_xml([ours("US: ESPN HD", "one"), ours("US: ESPN", "two")], [source({"a": "ESPN HD"})])
        self.assertEqual({k: m["src_id"] for k, m in matched.items()}, {"one": "a", "two": "a"})
        self.assertEqual(sorted(p.get("channel") for p in ET.fromstring(xml).iter("programme")), ["one", "two"])


if __name__ == "__main__":
    unittest.main()
