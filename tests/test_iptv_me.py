"""Both apps installed together: IPTV Me gets this app's address, and a person's own choice stays."""
import os
import re
import subprocess
import tempfile
import unittest
from unittest import mock

import requests

import config
import iptv_me
import network_address
from test_pages import PagesCase

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OURS = "http://192.168.1.50:5005"
INSIDE = "http://iptv-manager:5005"


class ConnectTest(unittest.TestCase):
    def setUp(self):
        self.kept = {}
        self.saved = ""
        self.put = mock.Mock()
        for patch in (mock.patch.object(config, "IPTV_ME_URL", "http://iptv-me:5110"),
                      mock.patch.object(config, "IPTV_ME_INSIDE_URL", INSIDE),
                      mock.patch.object(config, "ADVERTISED_BASE_URL", OURS),
                      mock.patch.object(network_address, "is_known", return_value=True),
                      mock.patch.object(iptv_me, "SessionLocal"),
                      mock.patch.object(iptv_me, "get_app_config", lambda db, key: self.kept.get(key)),
                      mock.patch.object(iptv_me, "set_app_config", lambda db, key, value: self.kept.update({key: value})),
                      mock.patch.object(requests, "get", side_effect=self.get),
                      mock.patch.object(requests, "put", self.put)):
            patch.start()
            self.addCleanup(patch.stop)

    def get(self, url, timeout):
        self.assertEqual(url, "http://iptv-me:5110/api/source/manager")
        return mock.Mock(json=lambda: {"address": self.saved})

    def test_gives_the_address_when_there_is_none(self):
        self.assertTrue(iptv_me.connect())
        self.assertEqual(self.put.call_args.kwargs["json"], {"address": OURS, "inside": INSIDE})

    def test_never_replaces_an_address_somebody_entered(self):
        self.saved = "http://192.168.1.77:5005"
        self.assertTrue(iptv_me.connect())
        self.put.assert_not_called()

    def test_the_address_it_gave_follows_a_change(self):
        iptv_me.connect()
        self.saved = OURS
        self.put.reset_mock()
        iptv_me.connect()
        self.put.assert_not_called()
        with mock.patch.object(config, "ADVERTISED_BASE_URL", "http://192.168.1.60:5005"):
            self.assertTrue(iptv_me.connect())
        self.assertEqual(self.put.call_args.kwargs["json"], {"address": "http://192.168.1.60:5005", "inside": INSIDE})

    def test_waits_until_the_address_is_known(self):
        with mock.patch.object(network_address, "is_known", return_value=False):
            self.assertFalse(iptv_me.connect())
        self.put.assert_not_called()

    def test_separate_installs_are_left_alone(self):
        with mock.patch.object(config, "IPTV_ME_URL", ""), mock.patch.object(requests, "get") as get:
            self.assertFalse(iptv_me.connect())
        get.assert_not_called()

    def test_a_refusal_is_tried_again_next_time(self):
        self.put.side_effect = requests.ConnectionError("down")
        self.assertFalse(iptv_me.connect())
        self.assertEqual(self.kept, {})


class TvPageTest(PagesCase):
    def test_the_last_page_connects(self):
        with mock.patch("setup_routes.next_page", return_value=None), \
                mock.patch.object(network_address, "learn"), mock.patch.object(iptv_me, "connect", return_value=False) as connect:
            self.assertEqual(self.client.get("/setup/tv").status_code, 200)
        connect.assert_called_once_with()


class AddPeopleTest(unittest.TestCase):
    """A stand-in for IPTV Me's profiles, with its rule about names."""

    def setUp(self):
        self.people = [{"id": 1, "name": "Me", "kids": 0}]
        for patch in (mock.patch.object(config, "IPTV_ME_URL", "http://iptv-me:5110"),
                      mock.patch.object(requests, "get", side_effect=lambda url, timeout: self.reply({"people": self.people})),
                      mock.patch.object(requests, "put", side_effect=self.put),
                      mock.patch.object(requests, "post", side_effect=self.post)):
            patch.start()
            self.addCleanup(patch.stop)

    @staticmethod
    def reply(body, status=200):
        return mock.Mock(status_code=status, json=lambda: body)

    def taken(self, name):
        if any(p["name"].lower() == name.lower() for p in self.people):
            return self.reply({"detail": f"There is already a {name}"}, 422)

    def put(self, url, json, timeout):
        if refused := self.taken(json["name"]):
            return refused
        next(p for p in self.people if p["id"] == int(url.rsplit("/", 1)[1]))["name"] = json["name"]
        return self.reply({"ok": True})

    def post(self, url, json, timeout):
        if refused := self.taken(json["name"]):
            return refused
        self.people.append({"id": len(self.people) + 1, **json})
        return self.reply({"id": len(self.people)})

    def add(self, *people):
        return iptv_me.add_people([{"name": name, "kids": kids} for name, kids in people])

    def names(self):
        return [(p["name"], bool(p["kids"])) for p in self.people]

    def test_the_first_adult_takes_over_the_profile_that_was_there(self):
        self.assertTrue(iptv_me._only_me(self.people))
        self.assertEqual(self.add((" Ann ", False), ("Bo", True), ("Cy", False)), "")
        self.assertEqual(self.names(), [("Ann", False), ("Bo", True), ("Cy", False)])
        self.assertFalse(iptv_me._only_me(self.people))

    def test_a_child_never_takes_over_the_adult_profile(self):
        self.assertEqual(self.add(("Bo", True)), "")
        self.assertEqual(self.names(), [("Me", False), ("Bo", True)])

    def test_somebody_called_me(self):
        self.assertEqual(self.add(("me", False), ("Bo", False)), "")
        self.assertEqual(self.names(), [("Me", False), ("Bo", False)])

    def test_a_refused_name_can_be_corrected_and_sent_again(self):
        self.assertEqual(self.add(("Ann", False), ("ann", True)), "There is already a ann.")
        self.assertEqual(self.add(("Ann", False), ("Bo", True)), "")
        self.assertEqual(self.names(), [("Ann", False), ("Bo", True)])

    def test_profiles_already_there_stay(self):
        self.people = [{"id": 1, "name": "Ann", "kids": 0}]
        self.assertFalse(iptv_me._only_me(self.people))
        self.assertEqual(self.add(("Cy", False)), "")
        self.assertEqual(self.names(), [("Ann", False), ("Cy", False)])

    def test_no_answer(self):
        with mock.patch.object(requests, "get", side_effect=requests.ConnectionError("down")):
            self.assertIsNone(iptv_me.overview())
            self.assertIn("doesn't answer", self.add(("Ann", False)))


class FirstFavoritesTest(unittest.TestCase):
    def setUp(self):
        self.kept, self.favorites, self.added = {}, [], []
        self.people = [{"id": 3, "name": "Bo", "kids": 1}, {"id": 4, "name": "Ann", "kids": 0}]
        for patch in (mock.patch.object(config, "IPTV_ME_URL", "http://iptv-me:5110"),
                      mock.patch.object(iptv_me, "SessionLocal"),
                      mock.patch.object(iptv_me, "get_app_config", lambda db, key: self.kept.get(key)),
                      mock.patch.object(iptv_me, "set_app_config", lambda db, key, value: self.kept.update({key: value})),
                      mock.patch.object(requests, "get", side_effect=self.get),
                      mock.patch.object(requests, "put", side_effect=self.put)):
            patch.start()
            self.addCleanup(patch.stop)

    def get(self, url, timeout, params=None):
        return mock.Mock(json=lambda: {"people": self.people} if url.endswith("/people") else {"channels": self.favorites})

    def put(self, url, params, json, timeout):
        self.assertEqual((params, json), ({"person": 4}, {"favorite": True}))
        self.added.append(url.rsplit("/", 1)[1])
        return mock.Mock()

    def test_the_first_twelve_once(self):
        iptv_me.first_favorites([])                     # no channels yet: ask again next time
        numbers = [str(n) for n in range(1, 21)]
        iptv_me.first_favorites(numbers)
        self.assertEqual(self.added, numbers[:12])
        iptv_me.first_favorites(numbers)                # somebody removed them all since
        self.assertEqual(len(self.added), 12)

    def test_favorites_somebody_chose_stay_as_they_are(self):
        self.favorites = [{"key": "7"}]
        iptv_me.first_favorites(["1", "2"])
        self.favorites = []
        iptv_me.first_favorites(["1", "2"])
        self.assertEqual(self.added, [])

    def test_no_answer_is_tried_again_next_time(self):
        with mock.patch.object(requests, "get", side_effect=requests.ConnectionError("down")):
            iptv_me.first_favorites(["1"])
        self.assertEqual(self.kept, {})
        iptv_me.first_favorites(["1"])
        self.assertEqual(self.added, ["1"])


def known(**changes):
    """What a new IPTV Me knows."""
    return {"people": [{"id": 1, "name": "Me", "kids": False}], "only_me": True, "key": False, "chosen": {}, "teams": 0} | changes


class KeyPageTest(PagesCase):
    def setUp(self):
        super().setUp()
        for patch in (mock.patch("setup_routes.next_page", return_value=None),
                      mock.patch.object(config, "IPTV_ME_URL", "http://iptv-me:5110")):
            patch.start()
            self.addCleanup(patch.stop)

    def visit(self, me):
        with mock.patch.object(iptv_me, "overview", return_value=me):
            return self.client.get("/setup/popular").text

    def test_asks_for_a_key_and_then_says_it_is_set(self):
        page = self.visit(known())
        self.assertIn("themoviedb.org", page)
        self.assertIn(">Skip</a>", page)
        page = self.visit(known(key=True))
        self.assertIn("Your key is set", page)
        self.assertNotIn(">Skip</a>", page)
        page = self.visit(None)
        self.assertIn("answer right now", page)
        self.assertIn(">Skip</a>", page)

    def test_passes_on_what_iptv_me_says(self):
        for status, body, message in ((200, {"set": True}, ""), (422, {"detail": "TMDB doesn't know that key."}, "TMDB doesn't know that key.")):
            with mock.patch.object(requests, "put", return_value=mock.Mock(status_code=status, json=lambda: body)):
                reply = self.client.post("/setup/popular", json={"key": "abc"})
            self.assertEqual(reply.json(), {"ok": not message, "message": message})

    def test_the_key_is_not_logged(self):
        with mock.patch.object(requests, "put", side_effect=requests.ConnectionError("body: s3cret")), self.assertLogs("iptv_me") as logs:
            self.assertIn("doesn't answer", self.client.post("/setup/popular", json={"key": "s3cret"}).json()["message"])
        self.assertNotIn("s3cret", "".join(logs.output))

    def test_separate_installs_have_no_such_page(self):
        with mock.patch.object(config, "IPTV_ME_URL", ""):
            self.assertEqual(self.client.get("/setup/popular", follow_redirects=False).headers["location"], "/setup/tv")
            self.assertEqual(self.client.post("/setup/popular", json={"key": "abc"}).status_code, 404)

    def test_the_last_page_fills_the_favorites(self):
        lineup = [{"GuideNumber": "7", "GuideName": "News"}]
        with mock.patch.object(network_address, "learn"), mock.patch.object(iptv_me, "connect", return_value=True), \
                mock.patch("hdhomerun_routes.load_channel_lineup", return_value=lineup), \
                mock.patch.object(iptv_me, "first_favorites") as fill:
            self.client.get("/setup/tv")
        fill.assert_called_with(["7"])


class TeamsPageTest(PagesCase):
    SPORTS = {"nfl": {"name": "NFL", "teams": {"DET": "Detroit Lions", "CHI": "Chicago Bears"}}}

    def setUp(self):
        super().setUp()
        for patch in (mock.patch("setup_routes.next_page", return_value=None),
                      mock.patch.object(config, "IPTV_ME_URL", "http://iptv-me:5110")):
            patch.start()
            self.addCleanup(patch.stop)

    def visit(self, teams, sports=SPORTS):
        answers = {"api/settings": {"teams": teams}, "api/sports": sports, "api/tmdb": {"set": False},
                   "api/people": {"people": [{"id": 1, "name": "Me", "kids": 0}]}}
        with mock.patch.object(requests, "get", side_effect=lambda url, **_: mock.Mock(json=lambda: answers[url[20:]])):
            return self.client.get("/setup/teams").text

    def test_lists_the_teams_and_marks_the_chosen_ones(self):
        page = self.visit({"nfl": []})
        self.assertLess(page.index("Chicago Bears"), page.index("Detroit Lions"))
        self.assertIn('data-sport="nfl" value="CHI">', page)
        self.assertIn(">Skip</a>", page)
        page = self.visit({"nfl": ["CHI"]})
        self.assertIn('data-sport="nfl" value="CHI" checked disabled>', page)
        self.assertIn('data-sport="nfl" value="DET">', page)
        self.assertNotIn(">Skip</a>", page)
        self.assertIn("answer right now", self.visit({}, sports=[]))
        with mock.patch.object(requests, "get", side_effect=requests.ConnectionError("down")):
            self.assertIn("answer right now", self.client.get("/setup/teams").text)

    def test_saves_each_team(self):
        teams = [{"sport": "nfl", "team": "CHI"}, {"sport": "ncaaf", "team": "TA&M"}]
        with mock.patch.object(requests, "put") as put:
            self.assertEqual(self.client.post("/setup/teams", json=teams).json(), {"ok": True, "message": ""})
        self.assertEqual([call.args[0] for call in put.call_args_list],
                         ["http://iptv-me:5110/api/teams/nfl/CHI", "http://iptv-me:5110/api/teams/ncaaf/TA%26M"])
        with mock.patch.object(requests, "put", side_effect=requests.ConnectionError("down")):
            self.assertIn("Try again", self.client.post("/setup/teams", json=teams).json()["message"])
        self.assertEqual(self.client.post("/setup/teams", json=[{"sport": "nfl", "team": "../x"}]).status_code, 422)

    def test_separate_installs_have_no_such_page(self):
        with mock.patch.object(config, "IPTV_ME_URL", ""):
            self.assertEqual(self.client.get("/setup/teams", follow_redirects=False).headers["location"], "/setup/tv")
            self.assertEqual(self.client.post("/setup/teams", json=[]).status_code, 404)


class PeoplePageTest(PagesCase):
    def setUp(self):
        super().setUp()
        for patch in (mock.patch("setup_routes.next_page", return_value=None), mock.patch.object(network_address, "learn"),
                      mock.patch.object(network_address, "is_known", return_value=True),
                      mock.patch.object(iptv_me, "connect", return_value=False), mock.patch.object(config, "HDHR_ADVERTISE_HOST", "192.168.1.50"),
                      mock.patch.object(config, "IPTV_ME_URL", "http://iptv-me:5110")):
            patch.start()
            self.addCleanup(patch.stop)

    def test_asks_for_names_and_then_lists_them(self):
        with mock.patch.object(iptv_me, "overview", return_value=known()):
            self.assertIn('placeholder="Your first name"', self.client.get("/setup/people").text)
        people = [{"id": 1, "name": "Ann <3", "kids": False}, {"id": 2, "name": "Bo", "kids": True}]
        with mock.patch.object(iptv_me, "overview", return_value=known(people=people, only_me=False)):
            page = self.client.get("/setup/people").text
        self.assertIn("<strong>Ann &lt;3, Bo (Kids)</strong>", page)
        self.assertNotIn('placeholder="Your first name"', page)
        with mock.patch.object(iptv_me, "overview", return_value=None):
            self.assertIn("answer right now", self.client.get("/setup/people").text)

    def test_sends_the_people(self):
        with mock.patch.object(iptv_me, "add_people", return_value="") as add:
            reply = self.client.post("/setup/people", json=[{"name": "Ann"}, {"name": "Bo", "kids": True}])
        self.assertEqual(reply.json(), {"ok": True, "message": ""})
        add.assert_called_once_with([{"name": "Ann", "kids": False}, {"name": "Bo", "kids": True}])

    def test_separate_installs_have_no_people_page(self):
        with mock.patch.object(config, "IPTV_ME_URL", ""):
            self.assertEqual(self.client.get("/setup/people", follow_redirects=False).headers["location"], "/setup/tv")
            self.assertEqual(self.client.post("/setup/people", json=[{"name": "Ann"}]).status_code, 404)

    def test_the_tv_page_shows_only_the_tv_steps(self):
        text = self.client.get("/setup/tv").text
        self.assertIn('class="type">192.168.1.50:5110/tv<', text)
        self.assertIn('class="type">192.168.1.50<', text)
        self.assertNotIn("Install the IPTV Me server", text)
        self.assertIn("/epg.xml", text)

    def test_another_port_is_part_of_both_addresses(self):
        with mock.patch.object(config, "IPTV_ME_PORT", "5120"):
            text = self.client.get("/setup/tv").text
        self.assertIn('class="type">192.168.1.50:5120/tv<', text)
        self.assertIn('class="type">192.168.1.50:5120<', text)


class ComposeTest(unittest.TestCase):
    def setUp(self):
        with open(os.path.join(ROOT, "one-install", "compose.yml")) as f:
            self.both = f.read()
        with open(os.path.join(ROOT, "docker-compose.no-vpn.yml")) as f:
            self.alone = f.read()

    def test_every_folder_the_app_saves_in_is_kept(self):
        inside = re.findall(r"- \./\w+:(/app/\w+)", self.alone)
        self.assertEqual(len(inside), 4)
        manager = self.both.split("  iptv-me:\n")[0]
        self.assertEqual(re.findall(r"- \./data/iptv-manager/\w+:(/app/\w+)", manager), inside)

    def test_every_setting_has_a_value_of_its_own(self):
        self.assertIn("STREAM_ENGINE: ${STREAM_ENGINE:-engine}", self.both)
        self.assertEqual(re.findall(r"\$\{\w+\}", self.both), [])

    def test_only_the_manager_gets_the_settings_file_and_vpn_rights(self):
        manager, me = self.both.split("  iptv-me:\n")
        for part in ("    env_file: .env\n", "    cap_add:\n      - NET_ADMIN\n",
                     '    devices:\n      - "${VPN_DEVICE:-/dev/null}"\n'):
            self.assertIn(part, manager)
            self.assertNotIn(part, me)


class InstallTest(unittest.TestCase):
    """Parts of install.sh, in a temporary folder, with a stand-in for Docker."""

    def run_part(self, part, env, refuses="nothing"):
        with open(os.path.join(ROOT, "one-install", "install.sh")) as f:
            script = f.read().removesuffix('main "$@"\n')
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, ".env")
            with open(path, "w") as f:
                f.write(env)
            stand_in = f'compose() {{ ! grep -q "{refuses}" "$DIR/.env"; }}\n'
            done = subprocess.run(["sh", "-c", f"{script}\n{stand_in}TMP=$DIR\n{part}\n"], capture_output=True,
                                  text=True, env={"PATH": os.environ["PATH"], "HOME": folder, "IPTV_DIR": folder})
            with open(path) as f:
                return done.returncode, done.stdout, f.read()

    def test_beta_versions_come_only_with_the_switch_and_nothing_goes_back(self):
        curl = """curl() { case "$*" in
            *releases/latest*) printf https://github.com/dreed47/iptv-me/releases/tag/v0.9 ;;
            *127.0.0.1:5110/api/settings*) printf '{"beta":SWITCH}' ;;
            *api.github.com/repos/dreed47/iptv-me/releases*) LIST ;;
            *) return 1 ;; esac; }
            wants_betas && BETAS=yes || BETAS=
            echo HERE > "$DIR/VERSION"; newest $ME "$DIR/VERSION"; newest $ME "$DIR/none" """
        rows = """printf '"tag_name": "v0.10",\\n"tag_name": "nightly",\\n"tag_name": "v0.8"\\n'"""
        for switch, answer, here, said in (("true", rows, "0.7", "v0.10 v0.10"), ("false", rows, "0.7", "v0.9 v0.9"),
                                           ("false", rows, "0.10", "v0.10 v0.9"), ("true", "return 22", "0.7", "v0.9 v0.9"),
                                           ("true", rows, "none", "v0.10 v0.10")):
            part = curl.replace("SWITCH", switch).replace("LIST", answer).replace("HERE", here)
            code, out, _ = self.run_part(part, "ME_PORT=5110\n")
            self.assertEqual((code, out.split()), (0, said.split()), (switch, answer, here))
        self.assertNotEqual(self.run_part("wants_betas", "TZ=UTC\n")[0], 0)       # a first install has no switch yet

    def test_the_apps_start_without_the_vpn_when_the_computer_refuses_it(self):
        code, said, env = self.run_part("start", "TZ=UTC\nVPN_DEVICE=/dev/net/tun\n", refuses="/dev/net/tun")
        self.assertEqual((code, env), (0, "TZ=UTC\nVPN_DEVICE=/dev/null\n"))
        self.assertIn("doesn't allow the built-in VPN", said)

    def test_another_problem_leaves_the_vpn_on(self):
        env = "TZ=UTC\nVPN_DEVICE=/dev/net/tun\n"
        self.assertEqual(self.run_part("start", env, refuses="TZ"), (1, "", env))

    def test_the_vpn_stays_off_when_somebody_turned_it_off(self):
        env = "TZ=UTC\nVPN_DEVICE=/dev/null\n"
        self.assertEqual(self.run_part("allow_vpn", env), (0, "", env))

    def test_the_bar_follows_the_build(self):
        log = ("#8 [iptv-manager 1/7] FROM python\n#9 [iptv-me 1/6] FROM python\n#7 [iptv-me internal] load\n"
               "#17 [iptv-manager 3/7] RUN apt-get\n#11 [iptv-me 6/6] COPY . .\n#12 [iptv-me 4/6] COPY a .\n")
        code, said, _ = self.run_part(f"printf '%s' '{log}' >\"$DIR/b\"; bar \"$DIR/b\"", "")
        self.assertEqual((code, said), (0, "[" + "#" * 10 + "." * 10 + "] "))

    def test_an_unknown_build_log_or_none_gives_no_bar(self):
        self.assertEqual(self.run_part('echo hello >"$DIR/b"; bar "$DIR/b"; bar "$DIR/none"; bar ""', "")[:2], (0, ""))

    def test_a_log_file_gets_plain_lines(self):
        self.assertEqual(self.run_part('working "Building."; done_now', "")[:2], (0, "Building.\n  Done.\n"))

    def test_a_missing_last_line_end_does_no_harm(self):
        self.assertEqual(self.run_part("set_vpn_device /dev/net/tun", "TZ=UTC\nA=b")[2],
                         "TZ=UTC\nA=b\nVPN_DEVICE=/dev/net/tun\n")

    # An install with version 1 running and version 2 downloaded. curl and docker are stand-ins.
    TWO = """DOCKER=docker; docker() { echo "docker $*" >>"$DIR/did"; }
        NEW=$DIR/.new; OLD=$DIR/.old; PARTS="iptv-manager iptv-me compose.yml update.sh"
        first=no; before="1 1"; after="2 2"; IPTV_TRIES=1; mkdir -p "$ASK" "$SAID"
        for v in "$DIR 1" "$NEW 2"; do
            to=${v% *}; mkdir -p "$to/iptv-manager/one-install" "$to/iptv-me/server"
            echo "${v#* }" | tee "$to/iptv-manager/one-install/compose.yml" "$to/iptv-manager/one-install/install.sh" >"$to/iptv-me/server/VERSION"
        done
        echo 1 >"$DIR/compose.yml"; echo 1 >"$DIR/update.sh"
        shows() { (cd "$DIR"; cat compose.yml update.sh iptv-me/server/VERSION; ls -d .old 2>/dev/null) | tr '\\n' ' '; }
    """

    def test_a_version_that_cant_be_built_leaves_the_old_one(self):
        code, said, _ = self.run_part(self.TWO + '(build) 2>/dev/null || shows', "TZ=UTC\n", refuses="TZ")
        self.assertEqual((code, said), (0, "1 1 1 "))

    def test_a_version_that_doesnt_answer_makes_way_for_the_old_one(self):
        part = self.TWO + """build; shows; curl() { return 7; }
            (not_working "It failed.") 2>&1 || shows; cat "$DIR/did" """
        code, said, _ = self.run_part(part, "TZ=UTC\n")
        self.assertEqual(code, 0)
        self.assertTrue(said.startswith("2 2 2 .old "), said)
        self.assertIn("the old one doesn't answer", said)
        self.assertIn("1 1 1 docker", said)
        self.assertIn("docker image tag iptv-iptv-me:latest iptv-iptv-me:before\n", said)
        self.assertIn("docker image tag iptv-iptv-me:before iptv-iptv-me:latest\n", said)
        said = self.run_part(part.replace("return 7", "return 0"), "TZ=UTC\n")[1]
        self.assertIn("you have the old one again", said)

    def test_a_first_install_has_nothing_to_go_back_to(self):
        said = self.run_part(self.TWO + 'first=yes; (not_working "It failed.") 2>&1 || shows', "TZ=UTC\n")[1]
        self.assertEqual(said, "\nIt failed.\n1 1 1 ")

    def test_a_second_run_leaves_the_running_one_alone(self):
        part = """check_computer() { :; }; mkdir "$DIR/.new"; exec 8>"$DIR/.lock"; flock -n 8
            (main) 2>&1 || ls -d "$DIR/.new" """
        code, said, _ = self.run_part(part, "TZ=UTC\n")
        self.assertEqual(code, 0, said)
        self.assertIn("An update is running already.", said)

    def test_the_code_comes_from_the_release_or_else_from_the_project(self):
        part = """NEW=$DIR/.new; newest() { echo v9; }
            get() { echo "$1" >>"$DIR/asked"; case $1 in *REFUSED*) return 22 ;; esac; echo x >"$3"; }
            tar() { case $4 in */iptv-me) f=server/Dockerfile ;; *) f=one-install/compose.yml ;; esac
                mkdir -p "$4/${f%/*}"; echo x >"$4/$f"; }
            download; cat "$DIR/asked" """
        asset = "https://github.com/dreed47/{}/releases/download/v9/{}\n"
        files = [asset.format("iptv-manager", "iptv-manager.tar.gz"), asset.format("iptv-me", "iptv-me-server.tar.gz")]
        copies = [f"https://github.com/dreed47/{app}/archive/refs/tags/v9.tar.gz\n" for app in ("iptv-manager", "iptv-me")]
        self.assertEqual(self.run_part(part.replace("REFUSED", "nothing"), "")[:2], (0, "".join(files)))
        self.assertEqual(self.run_part(part.replace("REFUSED", "/download/"), "")[:2],
                         (0, files[0] + copies[0] + files[1] + copies[1]))

    def test_the_button_says_how_it_went(self):
        ask = 'mkdir -p "$ASK/now" "$SAID"; BUTTON=yes; pressed; ls "$ASK"; cat "$SAID/state"; '
        self.assertEqual(self.run_part(ask + '(stop "No internet.") 2>/dev/null || cat "$SAID/state"', "")[1],
                         "working\nfailed\nNo internet.\n")
        self.assertEqual(self.run_part(ask + 'unanswered; cat "$SAID/state"', "")[1],
                         "working\nfailed\nThe update stopped halfway.\n")
        self.assertEqual(self.run_part(ask + 'BUTTON=; tell failed no; cat "$SAID/state"', "")[1], "working\nworking\n")

    def test_the_page_can_only_ask(self):
        with open(os.path.join(ROOT, "one-install", "compose.yml")) as f:
            both = f.read()
        self.assertIn("./button/said:/app/button/said:ro\n", both)
        said = self.run_part('button_units u "User=me"; cat "$DIR/u.service" "$DIR/u.path"', "")[1]
        self.assertRegex(said, r"\nExecStart=/bin/sh /\S+/update\.sh --button\n")
        self.assertRegex(said, r"\nPathExists=/\S+/button/ask/now\n")
        self.assertIn("\nUser=me\n", said)


if __name__ == "__main__":
    unittest.main()
