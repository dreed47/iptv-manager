import os
import sqlite3
import tempfile
import unittest

import m3u_browser_index
import tvapp_channels
from tvapp_channels import current, search, split_name

NAMES = [
    "###### US NEWS ######", "FR: CNN HD", "PRIME: CNN ᴿᴬᵂ", "US: CNN 4K", "US: CNN HD", "US: CNN ᴿᴬᵂ", "UK: CNN HD",
    "US: CNN BRASIL HD", "BR: CNN BRASIL HD", "US: HLN BY CNN", "US: FOOD NETWORK ᴴᴰ", "PRIME: FOOD NETWORK ◉ ᵁᴴᴰ",
    "TAMIL: FOOD NETWORK", "24/7: WWE RAW", "US: ADULT SWIM HD", "ADULT: FOOD NETWORK", "US: PLAYBOY TV",
    "End| Steelers at Ravens", "NFL | 11 - 1pm Panthers at Steelers", "US: ESPN 2 HD", "IN-PREM: ESPN 2",
    "NCAAF 02: ESPN2", "CA EN: CNN ᴿᴬᵂ", "CA: CNN HD", "ESPN+ 9 | CNN: Debate (2026-12-31 02:00:00)", "CNN Tonight @ Nov 19 06:00",
]


class ChannelsTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = os.path.join(folder.name, "index.db")
        self.write(NAMES)
        tvapp_channels._read.clear()

    def write(self, names, start=1):
        if os.path.exists(self.path):
            os.remove(self.path)
        con = sqlite3.connect(self.path)
        con.executescript(m3u_browser_index._INDEX_SCHEMA)
        con.executemany("INSERT INTO channels (name, group_title, url) VALUES (?, 'Live', ?)",
                        [(name, f"http://provider.test/live/a/b/{number}.ts") for number, name in enumerate(names, start)])
        con.execute("INSERT INTO channels (name, url) VALUES ('CNN: The Movie', 'http://provider.test/movie/a/b/9.mkv')")
        con.commit()
        con.close()

    def names(self, text, **more):
        return [channel["name"] for channel in search(self.path, text, **more)]

    def test_copies_become_one_entry_with_the_hd_copy_of_the_nearest_country(self):
        self.assertEqual(self.names("cnn"), ["US: CNN HD", "CA: CNN HD", "UK: CNN HD", "US: CNN BRASIL HD", "US: HLN BY CNN"])
        self.assertEqual(search(self.path, "cnn")[0], {"id": "5", "name": "US: CNN HD", "title": "CNN", "tag": "US", "logo": ""})

    def test_other_languages_have_their_own_channels(self):
        self.assertEqual(self.names("cnn", language="fr")[0], "FR: CNN HD")
        self.assertEqual(self.names("cnn", language="pt")[1:], ["BR: CNN BRASIL HD"])

    def test_words_may_be_run_together_or_misspelled(self):
        self.assertEqual(self.names("food netwrok"), ["US: FOOD NETWORK ᴴᴰ"])
        self.assertEqual(self.names("espn2"), ["US: ESPN 2 HD"])
        self.assertEqual(self.names("espn 2"), ["US: ESPN 2 HD"])

    def test_adult_channels_headings_and_finished_games_are_left_out(self):
        self.assertEqual(self.names("playboy"), [])
        self.assertEqual(self.names("us news"), [])
        self.assertEqual(self.names("adult swim"), ["US: ADULT SWIM HD"])
        self.assertEqual(self.names("steelers"), ["NFL | 11 - 1pm Panthers at Steelers"])

    def test_only_marks_of_sharpness_leave_the_name(self):
        self.assertEqual(split_name("24/7: WWE RAW")["title"], "WWE RAW")
        self.assertEqual(split_name("US: CNN ◉ ᴿᴬᵂ ⱽᴵᴾ")["title"], "CNN")
        self.assertIsNone(split_name(""))

    def test_a_renumbered_channel_is_found_again(self):
        kept = [{"id": "5", "name": "US: CNN HD"}, {"id": "11", "name": "US: FOOD NETWORK ᴴᴰ"}, {"id": "77", "name": "US: GONE HD"}]
        self.assertEqual([c and c["id"] for c in current(self.path, kept)], ["5", "11", None])
        self.write(["UK: SKY NEWS", "US: CNN ᴿᴬᵂ", "US: FOOD NETWORK ᴴᴰ"], start=4)     # 5 is still CNN, 11 is gone
        self.assertEqual([c and (c["id"], c["name"]) for c in current(self.path, kept)],
                         [("5", "US: CNN ᴿᴬᵂ"), ("6", "US: FOOD NETWORK ᴴᴰ"), None])
        self.write(["US: SKY NEWS", "UK: CNN HD", "US: CNN 4K"], start=5)                 # 5 is another channel now
        self.assertEqual(current(self.path, kept[:1])[0]["id"], "7")

    def test_the_list_is_read_again_when_the_index_changes(self):
        self.assertEqual(len(search(self.path, "food network", stamp=(1,))), 1)
        self.write(["US: BET HD"])
        self.assertEqual(len(search(self.path, "food network", stamp=(1,))), 1)
        self.assertEqual(search(self.path, "food network", stamp=(2,)), [])


if __name__ == "__main__":
    unittest.main()
