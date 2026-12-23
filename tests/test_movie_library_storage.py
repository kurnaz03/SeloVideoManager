import importlib.util
import shutil
import sqlite3
import sys
import types
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

root = Path(__file__).resolve().parents[1]
package = types.ModuleType("movie_test_package")
package.__path__ = [str(root / "selovideomanager")]
sys.modules[package.__name__] = package
spec = importlib.util.spec_from_file_location(
    "movie_test_package.movie_library_storage", root / "selovideomanager/movie_library_storage.py"
)
storage = importlib.util.module_from_spec(spec)
spec.loader.exec_module(storage)


class MovieDeletionTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(__file__).resolve().parent / (".test-movie-" + uuid.uuid4().hex)
        self.root.mkdir()
        self.file = self.root / "film.mkv"
        self.file.write_bytes(b"video")
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE movie(id INTEGER PRIMARY KEY, relative_path TEXT, present INTEGER);
            CREATE TABLE series_episode(relative_path TEXT);
            CREATE TABLE vod_channel_category_video(movie_id INTEGER);
            CREATE TABLE media_user_stream_session(media_type TEXT, media_id INTEGER, last_seen_at TEXT);
            CREATE TABLE transcode_job(status TEXT, source_path TEXT, output_path TEXT);
            INSERT INTO movie VALUES (1,'film.mkv',1);
        """)

    def tearDown(self):
        self.db.close()
        if self.root.parent == Path(__file__).resolve().parent and self.root.name.startswith(".test-movie-"):
            shutil.rmtree(self.root)

    def test_removes_file_and_record(self):
        self.assertTrue(storage.delete_movie_media(self.db, self.root, 1))
        self.assertFalse(self.file.exists())
        self.assertIsNone(self.db.execute("SELECT 1 FROM movie").fetchone())

    def test_missing_file_removes_record(self):
        self.file.unlink()
        self.assertFalse(storage.delete_movie_media(self.db, self.root, 1))
        self.assertIsNone(self.db.execute("SELECT 1 FROM movie").fetchone())

    def test_shared_or_active_files_are_protected(self):
        statements = [
            ("INSERT INTO series_episode VALUES ('film.mkv')", ()),
            ("INSERT INTO vod_channel_category_video VALUES (1)", ()),
            ("INSERT INTO media_user_stream_session VALUES ('movie',1,?)", (storage.active_cutoff(),)),
            ("INSERT INTO transcode_job VALUES ('queued','film.mkv','')", ()),
        ]
        for sql, params in statements:
            with self.subTest(sql=sql):
                self.db.execute(sql, params)
                self.db.commit()
                with self.assertRaises(ValueError):
                    storage.delete_movie_media(self.db, self.root, 1)
                self.assertTrue(self.file.is_file())
                self.assertIsNotNone(self.db.execute("SELECT 1 FROM movie").fetchone())
                for table in ("series_episode", "vod_channel_category_video", "media_user_stream_session", "transcode_job"):
                    self.db.execute("DELETE FROM " + table)
                self.db.commit()

    def test_invalid_path_and_unlink_failure_preserve_record(self):
        self.db.execute("UPDATE movie SET relative_path='../outside.mkv'")
        self.db.commit()
        with self.assertRaises(ValueError):
            storage.delete_movie_media(self.db, self.root, 1)
        self.db.execute("UPDATE movie SET relative_path='film.mkv'")
        self.db.commit()
        with patch.object(Path, "unlink", side_effect=PermissionError("denied")):
            with self.assertRaises(PermissionError):
                storage.delete_movie_media(self.db, self.root, 1)
        self.assertTrue(self.file.is_file())
        self.assertIsNotNone(self.db.execute("SELECT 1 FROM movie").fetchone())


if __name__ == "__main__":
    unittest.main()
