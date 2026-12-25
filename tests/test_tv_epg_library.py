import importlib.util
import sqlite3
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch

root = Path(__file__).resolve().parents[1] / "selovideomanager"
pkg = types.ModuleType("_epg_library_tests")
pkg.__path__ = [str(root)]
pkg.get_db = lambda: None
sys.modules[pkg.__name__] = pkg
for name in ("tv_epg", "tv_epg_source", "tv_epg_library"):
    spec = importlib.util.spec_from_file_location(pkg.__name__ + "." + name, root / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    setattr(pkg, name, module)
    spec.loader.exec_module(module)
lib = pkg.tv_epg_library


def xml(title):
    return ('<tv><channel id="same"><display-name>TV</display-name></channel>'
            '<programme channel="same" start="20261225120000 +0000" stop="20261225130000 +0000">'
            '<title>' + title + '</title></programme></tv>').encode()


class LibraryTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.execute("CREATE TABLE tv_channel(id INTEGER PRIMARY KEY, epg_id TEXT NOT NULL DEFAULT '')")
        pkg.tv_epg.init_db(self.db)
        pkg.tv_epg_source.init_db(self.db)

    def tearDown(self):
        self.db.close()

    def test_legacy_migration_is_idempotent(self):
        pkg.tv_epg.replace(self.db, xml("Old"), "legacy.xml")
        self.db.execute("INSERT INTO tv_channel(id,epg_id) VALUES(1,'same')")
        self.db.commit()
        lib.init_db(self.db)
        lib.init_db(self.db)
        self.assertEqual(self.db.execute("SELECT epg_feed_id FROM tv_channel").fetchone()[0], 1)
        self.assertEqual(len(lib.feeds(self.db)), 1)
        self.assertEqual(lib.search(self.db, 1)[0]["epg_id"], "same")

    def test_scoped_ids_and_failed_refresh(self):
        lib.init_db(self.db)
        lib.save(self.db, "A", "https://example.com/a", 6)
        lib.save(self.db, "B", "https://example.com/b", 6)
        with patch.object(lib.transport, "download", side_effect=[xml("A"), xml("B")]):
            lib.tick(self.db)
        import datetime
        now = int(datetime.datetime(2026, 12, 25, 12, 30, tzinfo=datetime.timezone.utc).timestamp())
        result = lib.now_next(self.db, [(1, "same"), (2, "same")], now)
        self.assertEqual(result[(1, "same")]["current"]["title"], "A")
        self.assertEqual(result[(2, "same")]["current"]["title"], "B")
        lib.refresh(self.db, 1)
        with patch.object(lib.transport, "download", side_effect=ValueError("EPG unavailable")):
            lib.tick(self.db)
        self.assertEqual(lib.now_next(self.db, [(1, "same")], now)[(1, "same")]["current"]["title"], "A")
        self.db.execute("INSERT INTO tv_channel(id,epg_id,epg_feed_id) VALUES(1,'same',1)")
        with self.assertRaises(ValueError):
            lib.delete(self.db, 1)


if __name__ == "__main__":
    unittest.main()
