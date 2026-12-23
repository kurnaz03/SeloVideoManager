import importlib.util
import unittest
from pathlib import Path
from unittest.mock import patch

spec = importlib.util.spec_from_file_location(
    "release_source", Path(__file__).resolve().parents[1] / "selovideomanager/release_source.py"
)
source = importlib.util.module_from_spec(spec)
spec.loader.exec_module(source)


class ReleaseSourceTest(unittest.TestCase):
    def test_caches_and_refreshes(self):
        with patch.object(source, "_cached_version", None), patch.object(source, "_next_check", 0), \
             patch.object(source, "_fetch_latest_version", side_effect=["1.10.1", "1.10.2"]) as fetch, \
             patch.object(source.time, "monotonic", return_value=100) as clock:
            self.assertEqual(source.latest_version(), "1.10.1")
            self.assertEqual(source.latest_version(), "1.10.1")
            clock.return_value = 161
            self.assertEqual(source.latest_version(), "1.10.2")
            self.assertEqual(fetch.call_count, 2)

    def test_failed_checks_are_rate_limited(self):
        with patch.object(source, "_cached_version", None), patch.object(source, "_next_check", 0), \
             patch.object(source, "_fetch_latest_version", side_effect=OSError("offline")) as fetch, \
             patch.object(source.time, "monotonic", return_value=100):
            for _ in range(2):
                with self.assertRaises(ValueError):
                    source.latest_version()
            self.assertEqual(fetch.call_count, 1)


if __name__ == "__main__":
    unittest.main()

