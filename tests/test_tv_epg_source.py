import importlib.util
import sqlite3
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch

root = Path(__file__).resolve().parents[1] / "selovideomanager"
if not root.is_dir():
    root = Path(__file__).resolve().parent / "selovideomanager"
pkg = types.ModuleType("_epg_test_package")
pkg.__path__ = [str(root)]
pkg.get_db = lambda: None
sys.modules[pkg.__name__] = pkg
for name in ("tv_epg", "tv_epg_source"):
    spec = importlib.util.spec_from_file_location(pkg.__name__ + "." + name, root / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    setattr(pkg, name, module)
    spec.loader.exec_module(module)
source = pkg.tv_epg_source
epg = pkg.tv_epg
XML = b'<tv><channel id="a"><display-name>A</display-name></channel><programme channel="a" start="20261225120000 +0000" stop="20261225130000 +0000"><title>Show</title></programme></tv>'

class SourceTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        epg.init_db(self.db)
        source.init_db(self.db)

    def tearDown(self):
        self.db.close()

    def test_url_validation(self):
        self.assertEqual(source.parse_url("https://example.com/guide.xml")[1], "example.com")
        for url in ("file:///etc/passwd", "http://127.0.0.1/x", "http://[::1]/x", "https://user:pass@example.com/x", "http://example.com:8080/x"):
            with self.assertRaises(ValueError):
                source.parse_url(url)

    def test_dns_private_rejected(self):
        answers = [(2, 1, 6, "", ("127.0.0.1", 80))]
        with patch.object(source.socket, "getaddrinfo", return_value=answers):
            with self.assertRaises(ValueError):
                source.resolve_public("example.com", 80)

    def test_success_and_failure_preserves_guide(self):
        source.save(self.db, "https://example.com/guide.xml", 6)
        with patch.object(source, "download", return_value=XML):
            source.tick(self.db)
        self.assertEqual(self.db.execute("SELECT title FROM tv_epg_programme").fetchone()[0], "Show")
        self.assertIsNotNone(self.db.execute("SELECT last_success FROM tv_epg_source").fetchone()[0])
        source.refresh(self.db)
        with patch.object(source, "download", side_effect=ValueError("EPG unavailable")):
            source.tick(self.db)
        self.assertEqual(self.db.execute("SELECT title FROM tv_epg_programme").fetchone()[0], "Show")
        self.assertTrue(self.db.execute("SELECT error FROM tv_epg_source").fetchone()[0])

    def test_changed_source_during_download(self):
        source.save(self.db, "https://example.com/old", 6)
        def changed(url):
            source.save(self.db, "https://example.com/new", 12)
            return XML
        with patch.object(source, "download", side_effect=changed):
            source.tick(self.db)
        self.assertEqual(self.db.execute("SELECT count(*) FROM tv_epg_programme").fetchone()[0], 0)
        self.assertEqual(self.db.execute("SELECT hours FROM tv_epg_source").fetchone()[0], 12)

if __name__ == "__main__":
    unittest.main()
