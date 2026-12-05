import os
import tempfile
import unittest

import logos


class LogoOverrideTest(unittest.TestCase):
    def test_missing_file_leaves_the_playlist_logo_and_the_stream_url(self):
        with tempfile.TemporaryDirectory() as directory:
            channels = [{
                "GuideNumber": "15",
                "GuideName": "Sports",
                "URL": "http://192.168.86.220:5102/auto/v15",
                "ImageURL": "http://example.test/old.png",
            }]
            changed = logos.apply_overrides(channels, "http://192.168.86.220:5102", directory)
            self.assertEqual(changed, 0)
            self.assertEqual(channels[0]["URL"], "http://192.168.86.220:5102/auto/v15")
            self.assertEqual(channels[0]["ImageURL"], "http://example.test/old.png")

    def test_numbered_file_replaces_only_the_image_url(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "15.jpg")
            with open(path, "wb") as handle:
                handle.write(b"\xff\xd8\xff\xd9")
            channels = [{
                "GuideNumber": "15",
                "URL": "http://192.168.86.220:5102/auto/v15",
                "ImageURL": "http://example.test/old.png",
            }]
            changed = logos.apply_overrides(channels, "http://192.168.86.220:5102/", directory)
            self.assertEqual(changed, 1)
            self.assertEqual(channels[0]["URL"], "http://192.168.86.220:5102/auto/v15")
            self.assertTrue(channels[0]["ImageURL"].startswith(
                "http://192.168.86.220:5102/logos/15.jpg?v="
            ))

    def test_save_replaces_a_different_extension_and_rejects_a_non_image(self):
        with tempfile.TemporaryDirectory() as directory:
            logos.save_override("18", b"\x89PNG\r\n\x1a\n" + b"x" * 20, directory)
            logos.save_override("18", b"\xff\xd8\xff" + b"y" * 20, directory)
            self.assertFalse(os.path.exists(os.path.join(directory, "18.png")))
            self.assertTrue(os.path.isfile(os.path.join(directory, "18.jpg")))
            with self.assertRaises(ValueError):
                logos.save_override("18", b"not-an-image", directory)
            with self.assertRaises(ValueError):
                logos.save_override("../etc", b"\xff\xd8\xff", directory)

    def test_safe_file_rejects_a_path(self):
        with tempfile.TemporaryDirectory() as directory:
            self.assertIsNone(logos.safe_file("../15.jpg", directory))
            self.assertIsNone(logos.safe_file("15.jpg", directory))
            with open(os.path.join(directory, "6.png"), "wb") as handle:
                handle.write(b"x")
            self.assertTrue(logos.safe_file("6.png", directory).endswith("/6.png"))
