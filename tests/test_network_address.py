"""New installs work out their own address. Installs from before keep what they had."""
import os
import subprocess
import tempfile
import unittest
from unittest import mock

import config
import models
import network_address
import setup_routes
from test_pages import PagesCase

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class AddressText(unittest.TestCase):
    def test_only_home_addresses_are_learned(self):
        for header, expected in (
            ("192.168.1.50:5005", "192.168.1.50"), ("10.0.0.4", "10.0.0.4"), ("172.20.1.2:80", "172.20.1.2"),
            ("localhost:5005", None), ("127.0.0.1:5005", None), ("8.8.8.8", None), ("169.254.1.1", None),
            ("evil.test", None), ("192.168.1.50.evil.test", None), ("[::1]:5005", None), ("[", None), ("", None), (None, None),
        ):
            self.assertEqual(network_address.home_address(header), expected, header)

    def test_what_a_person_types(self):
        for text, expected in (
            (" 192.168.1.50 ", "192.168.1.50"), ("http://192.168.1.50:5005/", "192.168.1.50"), ("media-box.lan", "media-box.lan"),
            ("127.0.0.1", "127.0.0.1"), ("192.168.1", None), ("192.168.1.999", None), ("0.0.0.0", None),
            ("a b", None), ("<script>", None), ("[", None), ("", None),
        ):
            self.assertEqual(network_address.clean(text), expected, text)


class AddressCase(PagesCase):
    automatic = True

    def setUp(self):
        super().setUp()
        for name, value in (("HDHR_ADVERTISE_HOST_SET", not self.automatic), ("HDHR_ADVERTISE_HOST", "127.0.0.1"),
                            ("ADVERTISED_BASE_URL", "http://127.0.0.1:5005"), ("HDHR_ADVERTISE_PORT", 5005)):
            patch = mock.patch.object(config, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def saved(self):
        with models.SessionLocal() as db:
            return models.get_app_config(db, network_address.SETTING)

    def remove_providers(self):
        with models.SessionLocal() as db:
            db.query(models.Item).delete()
            db.commit()

    def open(self, host, page="/"):
        reply = self.client.get(page, headers={"host": host})
        self.assertEqual(reply.status_code, 200)
        return reply.text


class NewInstall(AddressCase):
    def setUp(self):
        super().setUp()
        self.remove_providers()
        network_address.load()
        patch = mock.patch.object(setup_routes, "next_page", return_value=None)     # setup is done
        patch.start()
        self.addCleanup(patch.stop)

    def test_first_home_visit_settles_it(self):
        self.assertIn("Which address do your players use?", self.open("localhost:5005"))
        self.assertIsNone(self.saved())
        self.assertNotIn('id="address"', self.open("192.168.1.50:5005"))
        self.assertEqual(config.ADVERTISED_BASE_URL, "http://192.168.1.50:5005")
        self.assertEqual(self.saved(), "192.168.1.50")
        # Another address is a question, not a change.
        self.assertIn("Did this computer's address change?", self.open("192.168.1.77:5005"))
        self.assertEqual(self.saved(), "192.168.1.50")
        self.assertNotIn('id="address"', self.open("localhost:5005"))

    def test_learned_on_the_way_to_setup(self):
        with mock.patch.object(setup_routes, "next_page", return_value="/setup"):
            self.client.get("/", headers={"host": "192.168.1.50:5005"}, follow_redirects=False)
        self.assertEqual(self.saved(), "192.168.1.50")

    def test_kept_after_a_restart(self):
        self.open("192.168.1.50:5005")
        config.set_advertised_host("127.0.0.1")
        network_address.load()
        self.assertEqual(config.HDHR_ADVERTISE_HOST, "192.168.1.50")

    def test_typed_address(self):
        reply = self.client.post("/network_address", data={"host": "nonsense here"}, follow_redirects=False)
        self.assertIn("error=", reply.headers["location"])
        self.assertIsNone(self.saved())
        self.client.post("/network_address", data={"host": "192.168.1.60"}, follow_redirects=False)
        self.assertEqual(config.ADVERTISED_BASE_URL, "http://192.168.1.60:5005")
        self.assertIn("http://192.168.1.60:5005", self.open("localhost:5005", "/tools"))

    def test_chosen_loopback_stays(self):
        self.client.post("/network_address", data={"host": "127.0.0.1"}, follow_redirects=False)
        self.assertNotIn('id="address"', self.open("192.168.1.50:5005"))
        self.assertEqual(config.HDHR_ADVERTISE_HOST, "127.0.0.1")


class OlderInstall(AddressCase):
    def test_nothing_changes(self):
        network_address.load()
        self.assertNotIn('id="address"', self.open("192.168.1.50:5005"))
        self.assertEqual(config.ADVERTISED_BASE_URL, "http://127.0.0.1:5005")


class AddressInEnv(AddressCase):
    automatic = False

    def test_env_wins(self):
        self.remove_providers()
        network_address.load()
        with mock.patch.object(setup_routes, "next_page", return_value=None):
            self.assertNotIn('id="address"', self.open("192.168.1.50:5005"))
        self.assertNotIn('action="/network_address"', self.open("192.168.1.50:5005", "/tools"))
        reply = self.client.post("/network_address", data={"host": "192.168.1.60"}, follow_redirects=False)
        self.assertIn("error=", reply.headers["location"])
        self.assertEqual(config.ADVERTISED_BASE_URL, "http://127.0.0.1:5005")
        self.assertIsNone(self.saved())


class InstallFiles(unittest.TestCase):
    def read(self, name):
        with open(os.path.join(ROOT, name)) as f:
            return f.read()

    def test_the_compose_files_differ_only_in_vpn_rights(self):
        rights = "    cap_add:\n      - NET_ADMIN\n    devices:\n      - /dev/net/tun:/dev/net/tun\n"
        full, plain = self.read("docker-compose.yml"), self.read("docker-compose.no-vpn.yml")
        self.assertIn(rights, full)
        without_heading = "".join(line for line in plain.splitlines(True) if not line.startswith("# "))
        self.assertEqual(without_heading, "".join(
            line for line in full.replace(rights, "").splitlines(True) if not line.startswith("# ")))

    def test_sample_settings(self):
        lines = self.read("sample.env").splitlines()
        for line in ("COMPOSE_FILE=docker-compose.no-vpn.yml", "STREAM_ENGINE=engine", "HDHR_ADVERTISE_HOST="):
            self.assertIn(line, lines)

    def restart(self, env):
        """The compose file each docker command sees. A stand-in docker writes it down."""
        with tempfile.TemporaryDirectory() as folder:
            for name, text in (("restart_container.sh", self.read("restart_container.sh")), (".env", env),
                               ("docker", '#!/bin/sh\necho "${COMPOSE_FILE:-from .env}" >> "$SEEN"\n')):
                with open(os.path.join(folder, name), "w") as f:
                    f.write(text)
                os.chmod(os.path.join(folder, name), 0o755)
            seen = os.path.join(folder, "seen")
            subprocess.run(["bash", os.path.join(folder, "restart_container.sh")], check=True, capture_output=True,
                           env={"PATH": f"{folder}:{os.environ['PATH']}", "SEEN": seen, "HOME": folder})
            with open(seen) as f:
                return set(f.read().split("\n")) - {""}

    def test_restart_uses_the_chosen_file(self):
        self.assertEqual(self.restart("CONTAINER_NAME=x\n"), {"docker-compose.yml"})
        self.assertEqual(self.restart("COMPOSE_FILE=docker-compose.no-vpn.yml\n"), {"from .env"})


if __name__ == "__main__":
    unittest.main()
