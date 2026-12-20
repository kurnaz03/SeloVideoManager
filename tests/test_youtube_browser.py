import importlib.util
import os
from pathlib import Path
import unittest
from unittest.mock import patch

MODULE = Path(__file__).resolve().parents[1] / "selovideomanager/youtube_browser.py"
spec = importlib.util.spec_from_file_location("youtube_browser", MODULE)
browser = importlib.util.module_from_spec(spec)
spec.loader.exec_module(browser)


class BrowserTests(unittest.TestCase):
    def test_allowed_pages_are_limited_to_expected_origins(self):
        for url in ("about:blank", "https://www.youtube.com/", "https://accounts.google.com/signin"):
            self.assertTrue(browser.allowed_page({"type": "page", "url": url}))
        for url in ("http://www.youtube.com/", "https://youtube.com.evil.example/",
                    "https://youtube.com@evil.example/", "https://youtube.com:444/", "https://[bad"):
            self.assertFalse(browser.allowed_page({"type": "page", "url": url}))
        self.assertFalse(browser.allowed_page({"type": "worker", "url": "https://youtube.com/"}))

    def test_pages_prefer_visible_tab_after_sync(self):
        blank = {"type": "page", "url": "about:blank"}
        video = {"type": "page", "url": "https://www.youtube.com/"}
        with patch.object(browser, "_request", return_value=[blank, video]):
            self.assertEqual(browser.pages(), [video, blank])

    def test_blank_tab_opens_youtube(self):
        with patch.object(browser, "pages", return_value=[{"url": "about:blank"}]), \
             patch.object(browser, "_request", return_value={}) as request, \
             patch.object(browser, "_launch") as launch:
            self.assertFalse(browser.start(Path("/unused"))["ready"])
            request.assert_called_once_with("/json/new?https://www.youtube.com/", method="PUT")
            launch.assert_not_called()

    def test_failed_tab_creation_keeps_browser_running(self):
        with patch.object(browser, "pages", return_value=[]), \
             patch.object(browser, "_request", side_effect=OSError()), \
             patch.object(browser, "_launch") as launch:
            with self.assertRaises(browser.BrowserError):
                browser.start(Path("/unused"))
            launch.assert_not_called()

    def test_stopped_browser_starts_as_panel_user(self):
        directory = Path("/unused")
        with patch.object(browser, "pages", side_effect=OSError()), \
             patch.object(browser, "_running", return_value=False), \
             patch.object(browser, "_unit_state", return_value="inactive"), \
             patch.object(browser, "_launch") as launch:
            self.assertEqual(browser.start(directory)["state"], "starting")
            launch.assert_called_once_with(directory)

    def test_running_service_is_not_duplicated(self):
        with patch.object(browser, "pages", side_effect=OSError()), \
             patch.object(browser, "_running", return_value=False), \
             patch.object(browser, "_unit_state", return_value="active"), \
             patch.object(browser, "_launch") as launch:
            self.assertEqual(browser.start(Path("/unused"))["state"], "starting")
            launch.assert_not_called()

    def test_local_launch_is_not_duplicated(self):
        with patch.object(browser, "pages", side_effect=OSError()), \
             patch.object(browser, "_running", return_value=True), \
             patch.object(browser, "_launch") as launch:
            self.assertEqual(browser.status(Path("/unused"))["state"], "starting")
            browser.start(Path("/unused"))
            launch.assert_not_called()

    @unittest.skipUnless(os.name == "posix", "Linux process launch")
    def test_launch_uses_loopback_and_existing_profile(self):
        with patch.object(browser.os, "geteuid", return_value=1001), \
             patch.object(browser.os, "access", return_value=True), \
             patch.object(browser, "_private_file", side_effect=[10, 11]), \
             patch.object(browser, "_private_directory", side_effect=lambda path: path), \
             patch("fcntl.flock"), patch.object(browser.os, "ftruncate"), \
             patch.object(browser.os, "close"), patch.object(browser.subprocess, "Popen") as launch:
            browser._launch(Path("/var/lib/selovideomanager"))
            command = launch.call_args.args[0]
            self.assertIn("--user-data-dir=/var/lib/selovideomanager/youtube-browser", command)
            self.assertIn("--remote-debugging-address=127.0.0.1", command)
            self.assertNotIn("--no-sandbox", command)
            self.assertEqual(launch.call_args.kwargs["pass_fds"], (10,))


if __name__ == "__main__":
    unittest.main()
