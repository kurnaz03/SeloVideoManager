import importlib.util
import io
import json
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch

root = Path(__file__).resolve().parents[1]
package = types.ModuleType("torrent_test_package")
package.__path__ = [str(root / "selovideomanager")]
package.get_db = lambda: None
sys.modules[package.__name__] = package
spec = importlib.util.spec_from_file_location(
    "torrent_test_package.download_torrent", root / "selovideomanager/download_torrent.py"
)
torrent = importlib.util.module_from_spec(spec)
spec.loader.exec_module(torrent)


class TorrentTests(unittest.TestCase):
    def test_magnet_hashes(self):
        for value in ("a" * 40, "A" * 32):
            self.assertTrue(torrent.valid_magnet("magnet:?xt=urn:btih:" + value))

    def test_invalid_magnets(self):
        for url in ("magnet:?dn=test", "magnet:?xt=urn:btih:bad", "file:///tmp/x",
                    "https://example.com/a.torrent", "magnet:?xt=urn:btih:" + "a" * 40 + "\n"):
            self.assertFalse(torrent.valid_magnet(url))

    def test_rejects_non_torrent_urls(self):
        for url in ("https://example.com/video.mp4", "file:///tmp/test.torrent"):
            with self.assertRaises(ValueError):
                torrent.validate(url)

    def test_upload_size_and_format(self):
        class Upload:
            filename = "sample.torrent"

            def __init__(self, data):
                self.stream = io.BytesIO(data)

        fake_lt = types.SimpleNamespace(bdecode=lambda data: data, torrent_info=lambda data: data)
        with patch.dict(sys.modules, {"libtorrent": fake_lt}):
            self.assertEqual(torrent.read_upload(Upload(b"torrent")), b"torrent")
            for data in (b"", b"x" * (8 * 1024 * 1024 + 1)):
                with self.assertRaises(ValueError):
                    torrent.read_upload(Upload(data))

    def test_public_torrent_validation(self):
        downloader = types.ModuleType("torrent_test_package.downloader")
        downloader._validate_public_url = lambda url: None
        with patch.dict(sys.modules, {downloader.__name__: downloader}):
            torrent.validate("https://example.com/test.torrent?token=abc")



    def test_selects_video_instead_of_cover_and_invalid_mjpeg(self):
        streams = [
            {"index": 0, "codec_type": "video", "codec_name": "mjpeg",
             "width": 600, "height": 900, "disposition": {"attached_pic": 1}},
            {"index": 1, "codec_type": "video", "codec_name": "h264",
             "width": 1920, "height": 1080},
            {"index": 2, "codec_type": "video", "codec_name": "mjpeg", "width": 0, "height": 0},
            {"index": 3, "codec_type": "audio", "codec_name": "aac"},
            {"index": 4, "codec_type": "subtitle", "codec_name": "subrip"},
        ]
        result = types.SimpleNamespace(stdout=json.dumps({"streams": streams, "format": {"duration": "42"}}))
        with patch("subprocess.run", return_value=result):
            video, audio, subtitles, info = torrent._compatibility_streams("sample.mkv")
        self.assertEqual(video["index"], 1)
        self.assertEqual([s["index"] for s in audio], [3])
        self.assertEqual([s["index"] for s in subtitles], [4])
        self.assertEqual(info["duration"], "42")

    def test_rejects_cover_only(self):
        streams = [{"index": 0, "codec_type": "video", "codec_name": "mjpeg",
                    "width": 100, "height": 100, "disposition": {"attached_pic": 1}}]
        result = types.SimpleNamespace(stdout=json.dumps({"streams": streams}))
        with patch("subprocess.run", return_value=result), self.assertRaises(ValueError):
            torrent._compatibility_streams("sample.mkv")


if __name__ == "__main__":
    unittest.main()
