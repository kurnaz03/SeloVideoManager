import importlib.util
import pathlib
import sqlite3
import unittest

spec = importlib.util.spec_from_file_location("public_ports", pathlib.Path(__file__).parent / "selovideomanager/public_ports.py")
p = importlib.util.module_from_spec(spec)
spec.loader.exec_module(p)


class PublicM3UTest(unittest.TestCase):
    def test_base_validation(self):
        self.assertEqual(p.validate_m3u_base(" https://M3U.example.com/ "), "https://m3u.example.com")
        self.assertEqual(p.validate_m3u_base(""), "")
        for value in ("http://example.com", "https://user@example.com", "https://example.com/path",
                      "https://example.com?x=1", "https://example.com:99999", "https://example.com/#fragment"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                p.validate_m3u_base(value)

    def test_links(self):
        url = "http://192.0.2.1:8081/get.php?username=a&password=b&type=m3u_plus"
        self.assertEqual(p.with_m3u_base(url, "8081", "https://m3u.example.com"),
                         "https://m3u.example.com/get.php?username=a&password=b&type=m3u_plus")
        self.assertEqual(p.with_m3u_base(url, "8081", ""), url)
        self.assertEqual(p.with_m3u_base("http://example.com/live/a/b/1.ts", "8081", "https://m3u.example.com"),
                         "https://m3u.example.com/live/a/b/1.ts")

    def test_setting(self):
        db = sqlite3.connect(":memory:")
        db.row_factory = sqlite3.Row
        db.execute("CREATE TABLE app_setting (key TEXT, value TEXT)")
        self.assertEqual(p.get_m3u_base(db), "")
        db.execute("INSERT INTO app_setting VALUES (?, ?)", ("public_m3u_base_url", "https://m3u.example.com"))
        self.assertEqual(p.get_m3u_base(db), "https://m3u.example.com")
        db.close()


if __name__ == "__main__":
    unittest.main()


