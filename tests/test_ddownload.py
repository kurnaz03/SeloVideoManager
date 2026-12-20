import unittest
from unittest.mock import patch
from selovideomanager import ddownload
from selovideomanager import download_transport


class DdownloadTests(unittest.TestCase):
    def test_secure_download_port(self):
        with patch.object(download_transport, "addresses") as addresses:
            download_transport.validate("https://storage.example:183/file", https_only=True)
            addresses.assert_called_once_with("storage.example", 183)
            for url in ("http://storage.example/file", "https://storage.example:22/file",
                        "https://user@storage.example/file", "https://storage.example:bad/file"):
                with self.assertRaises(ValueError):
                    download_transport.validate(url, https_only=True)

    def test_identify(self):
        self.assertEqual(ddownload.identify("https://ddownload.com/Abc123456789/file.zip"), "Abc123456789")
        self.assertEqual(ddownload.identify("https://ddl.to/Abc123456789"), "Abc123456789")
        self.assertIsNone(ddownload.identify("https://ddownload.com.evil.example/Abc123456789"))
        with self.assertRaises(ValueError):
            ddownload.identify("https://ddownload.com/api/account")

    def test_resolve(self):
        responses = [[{"file_code": "Abc123456789", "status": 200, "name": "film.zip", "size": 42}],
                     {"url": "https://cdn.example/film.zip"}]
        with patch.object(ddownload, "get_secret", return_value="test-key"), patch.object(ddownload, "call", side_effect=responses):
            self.assertEqual(ddownload.resolve("https://ddownload.com/Abc123456789"),
                             ("https://cdn.example/film.zip", "film.zip", 42))
