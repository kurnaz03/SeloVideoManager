import importlib.util
import ast
import json
import re
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

root = Path(__file__).resolve().parent
if root.name == "tests":
    root = root.parent
spec = importlib.util.spec_from_file_location("tv_stream_worker", root / "selovideomanager" / "tv_stream_worker.py")
worker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(worker)


class HealthTests(unittest.TestCase):
    def test_report_sanitizes_and_preserves_live_since(self):
        source = (root / "selovideomanager" / "tv_runtime.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_report")
        db = sqlite3.connect(":memory:")
        db.row_factory = sqlite3.Row
        db.executescript("""
          CREATE TABLE tv_channel(id INTEGER,revision INTEGER,use_main INTEGER,enabled INTEGER);
          CREATE TABLE tv_channel_server(channel_id INTEGER,server_id INTEGER);
          CREATE TABLE tv_stream_state(channel_id INTEGER,server_id INTEGER,revision INTEGER,state TEXT,
             error TEXT,live_since TEXT,info_json TEXT,seen_at TEXT DEFAULT CURRENT_TIMESTAMP,
             PRIMARY KEY(channel_id,server_id));
          INSERT INTO tv_channel VALUES(1,2,1,1);
        """)
        scope = {"get_db": lambda: db, "re": re, "json": json}
        exec(compile(ast.Module(body=[fn], type_ignores=[]), "<report>", "exec"), scope)
        report = scope["_report"]
        self.assertTrue(report(0, 1, 2, "live", "", {"video": "h264", "width": 1920, "audio": "bad/url"}))
        db.execute("UPDATE tv_stream_state SET live_since='2020-01-01'")
        self.assertTrue(report(0, 1, 2, "live", "", {"fps": 25}))
        row = db.execute("SELECT * FROM tv_stream_state").fetchone()
        self.assertEqual(row["live_since"], "2020-01-01")
        self.assertEqual(json.loads(row["info_json"])["fps"], 25)
        self.assertFalse(report(5, 1, 2, "live", "", {}))
        db.close()

    def test_probe_reads_real_stream_fields_and_segment_rate(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            (p / "index.m3u8").write_text("#EXTM3U\n#EXTINF:4,\nseg_1.ts\n", encoding="utf-8")
            (p / "seg_1.ts").write_bytes(b"x" * 500000)
            output = json.dumps({"streams": [
                {"codec_type": "video", "codec_name": "h264", "width": 1920, "height": 1080,
                 "avg_frame_rate": "30000/1001"},
                {"codec_type": "audio", "codec_name": "aac"}]}).encode()
            with patch.object(worker.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, output)):
                info = worker.probe_playlist(p)
            self.assertEqual((info["video"], info["audio"], info["kbps"]), ("h264", "aac", 1000))
            self.assertAlmostEqual(info["fps"], 29.97)

    def test_frozen_playlist_is_unhealthy(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            (p / "index.m3u8").write_text("#EXTM3U\nseg_1.ts", encoding="utf-8")
            supervisor = worker.Supervisor(p / "work", "worker.py")
            try:
                with patch.object(worker, "probe_playlist", return_value={}), patch.object(worker.time, "monotonic", side_effect=[100, 136]):
                    self.assertTrue(supervisor.telemetry(1, 1, p)[0])
                    self.assertFalse(supervisor.telemetry(1, 1, p)[0])
            finally:
                supervisor.pool.shutdown(wait=True)


if __name__ == "__main__":
    unittest.main()
