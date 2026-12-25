import gzip
import importlib.util
import sqlite3
import unittest
from pathlib import Path

root = Path(__file__).resolve().parent
if root.name == "tests":
    root = root.parent
spec = importlib.util.spec_from_file_location("tv_epg", root / "selovideomanager" / "tv_epg.py")
epg = importlib.util.module_from_spec(spec)
spec.loader.exec_module(epg)

XML = b"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE tv SYSTEM "xmltv.dtd">
<tv><channel id="trt1"><display-name>TRT 1</display-name></channel>
<programme channel="trt1" start="20261225200000 +0300">
<title lang="en">News</title><title lang="tr">Haber</title></programme>
<programme channel="trt1" start="20261225210000 +0300" stop="20261225220000 +0300">
<title>Film</title></programme></tv>"""


class EpgTests(unittest.TestCase):
    def test_import_and_now_next(self):
        db = sqlite3.connect(":memory:")
        db.row_factory = sqlite3.Row
        epg.init_db(db)
        self.assertEqual(epg.replace(db, gzip.compress(XML), "guide.xml.gz"), (1, 2))
        now = epg.timestamp("20261225203000 +0300")
        guide = epg.now_next(db, ["trt1"], now)["trt1"]
        self.assertEqual(guide["current"]["title"], "Haber")
        self.assertEqual(guide["next"]["title"], "Film")
        self.assertEqual(guide["current"]["time"], "20:00")
        with self.assertRaises(ValueError):
            epg.replace(db, b"<tv/>", "invalid.xml")
        self.assertEqual(db.execute("SELECT COUNT(*) FROM tv_epg_programme").fetchone()[0], 2)
        db.close()

    def test_rejects_entities_and_bad_time(self):
        with self.assertRaises(ValueError):
            epg.parse(b'<!DOCTYPE tv [<!ENTITY x "x">]><tv/>')
        with self.assertRaises(ValueError):
            epg.timestamp("20261325200000 +0300")


if __name__ == "__main__":
    unittest.main()
