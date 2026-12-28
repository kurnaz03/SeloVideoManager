import importlib.util
import json
import unittest
from pathlib import Path
from unittest.mock import patch

root = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("youtube_pot", root / "selovideomanager" / "youtube_pot.py")
pot = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pot)


class PotTests(unittest.TestCase):
    def test_pinned_versions(self):
        requirements = (root / "requirements.txt").read_text(encoding="utf-8")
        self.assertIn("yt-dlp[default]==" + pot.YTDLP_VERSION, requirements)
        self.assertIn(pot.PLUGIN_PACKAGE + "==" + pot.PROVIDER_VERSION, requirements)

    def test_install_rejects_mismatched_packages(self):
        # No network or provider installation is performed by these tests.
        with patch.object(pot, "package_versions", return_value={"yt_dlp": "old", "plugin": None}):
            with self.assertRaises(RuntimeError):
                pot.check_packages()

    def test_ping_rejects_other_versions(self):
        class Reply:
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False
            def read(self, size):
                return json.dumps({"version": "other"}).encode()
        with patch.object(pot.urllib.request, "build_opener") as opener:
            opener.return_value.open.return_value = Reply()
            self.assertFalse(pot.ping())


if __name__ == "__main__":
    unittest.main()
