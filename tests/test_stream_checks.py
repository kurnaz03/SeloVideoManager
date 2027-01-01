import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from flask import Flask
from selovideomanager import get_db
from selovideomanager import stream_checks as checks


class StreamChecksTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.app = Flask(__name__)
        self.app.config.update(TESTING=True, LOGIN_DISABLED=True,
                               SECRET_KEY="test", DATABASE_PATH=str(self.root / "test.db"))
        self.app.register_blueprint(checks.bp)
        with self.app.app_context():
            db = get_db()
            db.executescript("""
                CREATE TABLE app_setting(key TEXT, value TEXT);
                CREATE TABLE movie(id INTEGER PRIMARY KEY, title TEXT, relative_path TEXT, present INTEGER);
                CREATE TABLE tv_series(id INTEGER PRIMARY KEY, name TEXT);
                CREATE TABLE series_episode(id INTEGER PRIMARY KEY, series_id INTEGER, name TEXT, relative_path TEXT);
                CREATE TABLE tv_channel(id INTEGER PRIMARY KEY, name TEXT, enabled INTEGER, revision INTEGER, use_main INTEGER);
                CREATE TABLE radio_live_channel(id INTEGER PRIMARY KEY, name TEXT, enabled INTEGER, stream_server_id INTEGER);
                CREATE TABLE vod_live_channel(id INTEGER PRIMARY KEY, name TEXT, is_enabled INTEGER, stream_server_id INTEGER, stream_revision INTEGER);
                INSERT INTO movie VALUES(1,'Film','film.mp4',1);
                INSERT INTO movie VALUES(2,'Eksik','missing.mp4',0);
                INSERT INTO tv_series VALUES(1,'Dizi');
                INSERT INTO series_episode VALUES(1,1,'Bölüm','episode.mp4');
                INSERT INTO tv_channel VALUES(1,'TV',1,1,0);
                INSERT INTO radio_live_channel VALUES(1,'Radyo',1,NULL);
                INSERT INTO vod_live_channel VALUES(1,'VOD',1,NULL,1);
            """)
        checks.init_db(self.app)
        self.client = self.app.test_client()

    def test_inventory_and_filters(self):
        data = self.client.get("/stream-checks/status").get_json()
        self.assertEqual(data["total"], 5)
        self.assertEqual(self.client.get("/stream-checks/status?kind=movie").get_json()["total"], 1)
        self.assertEqual(self.client.get("/stream-checks/status?q=Film").get_json()["total"], 1)
        self.assertEqual(self.client.get("/stream-checks/status?kind=bad").status_code, 400)

    def test_queue_deduplicates_and_runs(self):
        for _ in range(2):
            self.assertEqual(self.client.post("/stream-checks/queue", data={"kind":"movie", "item_id":"1"}).status_code, 302)
        self.assertEqual(self.client.get("/stream-checks/status").get_json()["counts"]["pending"], 1)
        with patch.object(checks, "check", return_value=("healthy", "OK")):
            self.assertTrue(checks.run_one(self.app))
            self.assertFalse(checks.run_one(self.app))
        data = self.client.get("/stream-checks/status?kind=movie").get_json()
        self.assertEqual(data["items"][0]["state"], "healthy")

    def test_invalid_selection(self):
        self.assertEqual(self.client.post("/stream-checks/queue", data={"kind":"bad"}).status_code, 400)
        self.assertEqual(self.client.post("/stream-checks/queue", data={"item_id":"1"}).status_code, 400)
        self.assertEqual(self.client.get("/stream-checks/status").get_json()["counts"], {})

    def test_safe_paths(self):
        (self.root / "film.mp4").write_bytes(b"test")
        self.assertEqual(checks._inside(self.root, "film.mp4"), self.root / "film.mp4")
        with self.assertRaises(ValueError):
            checks._inside(self.root, "../outside")

    def test_remote_is_not_claimed_healthy(self):
        with self.app.app_context():
            self.assertEqual(checks.check("tv", 1)[0], "unknown")
