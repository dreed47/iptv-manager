"""With the VPN on, everything at home still reaches the app directly."""
import os
import subprocess
import tempfile
import unittest
from unittest import mock

import config
import vpn_manager


class VpnTest(unittest.TestCase):
    def start(self, ready=True):
        done = subprocess.CompletedProcess([], 0, "", "")
        with tempfile.TemporaryDirectory() as folder, \
                mock.patch.multiple(vpn_manager, _VPN_DIR=folder, _OVPN_PATH=os.path.join(folder, "a.ovpn"),
                                    _AUTH_PATH=os.path.join(folder, "auth"), _PID_PATH=os.path.join(folder, "pid"),
                                    _LOG_PATH=os.path.join(folder, "log")), \
                mock.patch.object(vpn_manager, "device_ready", return_value=ready), \
                mock.patch.object(vpn_manager, "_find_openvpn", return_value="/usr/sbin/openvpn"), \
                mock.patch.object(vpn_manager, "_get_default_gw", return_value=("172.20.0.1", "eth0")), \
                mock.patch.object(vpn_manager, "_get_iface_network", return_value="172.20.0.0/16"), \
                mock.patch.object(vpn_manager, "_tun_is_up", return_value=True), \
                mock.patch.object(vpn_manager.time, "sleep"), \
                mock.patch.object(vpn_manager.subprocess, "run", return_value=done) as run:
            result = vpn_manager.start_vpn("client\n", "person", "secret")
        return result, [" ".join(call.args[0]) for call in run.call_args_list]

    def test_the_container_next_door_is_reached_directly(self):
        result, commands = self.start()
        self.assertEqual(result, (True, "Connected"))
        self.assertIn("ip route replace 172.20.0.0/16 dev eth0 table 100", commands)
        self.assertIn("ip route replace default via 172.20.0.1 dev eth0 table 100", commands)

    def test_a_missing_device_names_the_right_guide(self):
        for url, guide in (("", "docker-compose.yml"), ("http://iptv-me.test", "docs/easy-install.md")):
            with mock.patch.object(config, "IPTV_ME_URL", url):
                (ok, message), commands = self.start(ready=False)
            self.assertFalse(ok)
            self.assertIn(guide, message)
            self.assertEqual(commands, [])


if __name__ == "__main__":
    unittest.main()
