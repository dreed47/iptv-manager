import os
import tempfile
import unittest

import logo_publish


class EpgIconPatchTest(unittest.TestCase):
    def test_replaces_only_the_named_channel(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "guide.xml")
            open(path, "w", encoding="utf-8").write(
                '<lcn>15</lcn>\n    <icon src="http://old.example/15.png" />\n'
                '<lcn>18</lcn>\n    <icon src="http://old.example/18.png" />\n'
            )
            self.assertTrue(logo_publish.patch_epg_icon(
                "15", "http://192.168.86.220:5102/logos/15.jpg?v=1", path
            ))
            text = open(path, encoding="utf-8").read()
            self.assertIn("/logos/15.jpg", text)
            self.assertIn("old.example/18.png", text)
