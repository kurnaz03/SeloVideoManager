import base64
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch, MagicMock

from flask import Flask
from selovideomanager import download_dlc as dlc, download_archive as archive, ddownload


class DLCTests(unittest.TestCase):
    def setUp(self):
        self.app = Flask(__name__)
        self.app.secret_key = "test-key"

    def test_group_and_signature(self):
        parts = [{"url": "https://ddownload.com/Abc123456789", "name": "Film.part01.rar"},
                 {"url": "https://ddownload.com/Def123456789", "name": "Film.part02.rar"}]
        group = dlc.groups(list(reversed(parts)))[0]
        self.assertEqual(group["parts"], parts)
        self.assertIn("error", dlc.groups(parts[:1])[0])
        with self.app.app_context():
            token = dlc.signer().dumps(parts)
            self.assertEqual(dlc.selection(token), parts)
            with self.assertRaises(ValueError):
                dlc.selection(token + "bad")

    def test_dlc_api(self):
        raw = base64.b64encode(b"payload") + base64.b64encode(b"x" * 64)
        response = {"items": [{"status": 200, "file_code": "Abc123456789", "name": "Film.zip"}]}
        with patch.object(ddownload, "get_secret", return_value="key"), patch.object(ddownload, "call", return_value=response) as call:
            groups = dlc.resolve(raw)
            self.assertEqual(groups[0]["parts"][0]["name"], "Film.zip")
            self.assertEqual(call.call_args.args[0], "dlc/container")
        with self.assertRaises(ValueError):
            dlc.resolve(b"invalid")

    def test_public_links_only(self):
        opener = MagicMock()
        opener.open.return_value = io.BytesIO(b'<a href="https://ddownload.com/Abc123456789">download</a>')
        info = [{"file_code": "Abc123456789", "status": 200, "name": "Film.zip"}]
        with patch("urllib.request.build_opener", return_value=opener), patch.object(ddownload, "get_secret", return_value="key"), patch.object(ddownload, "call", return_value=info):
            self.assertEqual(dlc.public_container("https://hide.cx/container/12345678-1234-1234-1234-123456789abc")[0]["title"], "Film.zip")
        with self.assertRaises(ValueError):
            dlc.public_container("https://hide.cx.evil.example/container/12345678-1234-1234-1234-123456789abc")

    def test_multipart_download_order(self):
        parts = [{"url": "https://ddownload.com/Abc123456789", "name": "Film.part01.rar"},
                 {"url": "https://ddownload.com/Def123456789", "name": "Film.part02.rar"}]
        with tempfile.TemporaryDirectory() as directory, self.app.app_context():
            root = Path(directory)
            def download(app, row, url, name, expected, index, count, completed, identity):
                path = root / f"source.part{index:04d}.rar"
                path.write_bytes(b"data")
                return path
            with patch.object(dlc, "load_parts", return_value=parts), patch.object(archive, "workspace", return_value=root), \
                 patch.object(ddownload, "resolve", side_effect=[("url", p["name"], 4) for p in parts]), \
                 patch.object(archive, "download_source", side_effect=download) as transfer, \
                 patch.object(archive, "import_archive", return_value=["ok"]) as extract:
                self.assertEqual(archive.run(self.app, {"id": 1, "url": parts[0]["url"]}, root), ["ok"])
                self.assertEqual(transfer.call_count, 2)
                self.assertEqual(extract.call_args.args[2].name, "source.part0001.rar")
