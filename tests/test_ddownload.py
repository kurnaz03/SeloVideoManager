import unittest
from unittest.mock import patch
from selovideomanager import ddownload


class DdownloadTests(unittest.TestCase):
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
