import importlib.util
import sqlite3
import shutil
import unittest
import uuid
from pathlib import Path

spec = importlib.util.spec_from_file_location(
    "series_library_storage",
    Path(__file__).resolve().parents[1] / "selovideomanager" / "series_library_storage.py",
)
storage = importlib.util.module_from_spec(spec)
spec.loader.exec_module(storage)


class LibraryStorageTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(__file__).resolve().parent / (".test-library-" + uuid.uuid4().hex)
        self.root.mkdir()
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE tv_series(id INTEGER PRIMARY KEY, name TEXT, poster_path TEXT, created_at TEXT);
            CREATE TABLE series_season(id INTEGER PRIMARY KEY, season_number INTEGER);
            CREATE TABLE series_episode(id INTEGER PRIMARY KEY, series_id INTEGER, season_id INTEGER,
              episode_number INTEGER, relative_path TEXT, duration_seconds REAL);
            CREATE TABLE movie(id INTEGER PRIMARY KEY, relative_path TEXT, category_id INTEGER, present INTEGER);
            CREATE TABLE vod_channel_category_video(movie_id INTEGER);
            CREATE TABLE transcode_job(status TEXT, source_path TEXT, output_path TEXT);
            CREATE TABLE media_user_stream_session(media_type TEXT, media_id INTEGER, client_key TEXT, last_seen_at TEXT);
            INSERT INTO tv_series VALUES (1,'Dizi','','2026-01-01');
            INSERT INTO series_season VALUES (1,1);
            INSERT INTO series_episode VALUES (1,1,1,1,'episode.mp4',120);
            INSERT INTO movie VALUES (1,'episode.mp4',NULL,1);
        """)
        (self.root / "episode.mp4").write_bytes(b"test")

    def tearDown(self):
        self.db.close()
        if self.root.parent == Path(__file__).resolve().parent and self.root.name.startswith(".test-library-"):
            shutil.rmtree(self.root)

    def test_listing_and_delete(self):
        entries, total = storage.library_entries(self.db, self.root)
        self.assertEqual((total, entries[0]["ready_count"], entries[0]["duration"]), (1, 1, 120))
        self.assertEqual(storage.delete_series_media(self.db, self.root, 1), 1)
        self.assertFalse((self.root / "episode.mp4").exists())
        self.assertEqual(self.db.execute("SELECT present FROM movie").fetchone()[0], 0)

    def test_shared_file_is_protected(self):
        self.db.execute("UPDATE movie SET category_id=1")
        self.db.commit()
        with self.assertRaises(ValueError):
            storage.delete_series_media(self.db, self.root, 1)
        self.assertTrue((self.root / "episode.mp4").exists())

    def test_active_stream_is_protected(self):
        self.db.execute("INSERT INTO media_user_stream_session VALUES ('episode',1,'client',?)",
                        (storage.active_cutoff(),))
        self.db.commit()
        with self.assertRaises(ValueError):
            storage.delete_series_media(self.db, self.root, 1)
        self.assertTrue((self.root / "episode.mp4").exists())

    def test_episode_table_and_single_delete(self):
        self.db.execute("ALTER TABLE series_season ADD COLUMN name TEXT DEFAULT 'Sezon 1'")
        self.db.execute("ALTER TABLE series_episode ADD COLUMN name TEXT DEFAULT 'Bölüm'")
        self.db.execute("INSERT INTO series_episode (id,series_id,season_id,episode_number,relative_path,duration_seconds) VALUES (2,1,1,2,'other.mp4',60)")
        self.db.commit()
        entries, total = storage.episode_table(self.db, self.root, status="ready", size=10)
        self.assertEqual((total, entries[0]["id"]), (1, 1))
        self.assertEqual(storage.delete_series_media(self.db, self.root, 1, 1), 1)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM tv_series").fetchone()[0], 1)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM series_episode").fetchone()[0], 1)

    def test_path_escape_is_rejected(self):
        with self.assertRaises(ValueError):
            storage.media_file(self.root, "../outside.mp4")


if __name__ == "__main__":
    unittest.main()