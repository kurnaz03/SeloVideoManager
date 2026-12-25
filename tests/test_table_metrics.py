import ast
import json
import sqlite3
import unittest
from pathlib import Path

root = Path(__file__).resolve().parent
if root.name == "tests":
    root = root.parent
source = (root / "selovideomanager" / "tv_channels.py").read_text(encoding="utf-8")
tree = ast.parse(source)
fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_table_metrics")
fn.body = [node for node in fn.body if not isinstance(node, ast.ImportFrom)]
scope = {"TV_ID_BASE": 2_000_000_000, "json": json, "now_next": lambda db, ids: {}}
exec(compile(ast.Module(body=[fn], type_ignores=[]), "<metrics>", "exec"), scope)


class TableTests(unittest.TestCase):
    def test_metrics_and_stale_state(self):
        db = sqlite3.connect(":memory:")
        db.row_factory = sqlite3.Row
        db.executescript("""
          CREATE TABLE tv_channel(id INTEGER,enabled INTEGER,revision INTEGER,use_main INTEGER,runtime_json TEXT DEFAULT '{}',epg_id TEXT DEFAULT '');
          CREATE TABLE tv_channel_server(channel_id INTEGER,server_id INTEGER);
          CREATE TABLE balance_server(id INTEGER,name TEXT);
          CREATE TABLE tv_stream_state(channel_id INTEGER,server_id INTEGER,revision INTEGER,
             state TEXT,error TEXT,live_since TEXT,seen_at TEXT,info_json TEXT DEFAULT '{}');
          CREATE TABLE media_user_stream_session(media_type TEXT,media_id INTEGER,last_seen_at TEXT);
          INSERT INTO tv_channel(id,enabled,revision,use_main) VALUES(1,1,2,1),(2,0,0,0);
          INSERT INTO balance_server VALUES(3,'GPU');
          INSERT INTO tv_channel_server VALUES(1,3),(2,3);
          INSERT INTO tv_stream_state(channel_id,server_id,revision,state,error,live_since,seen_at) VALUES(1,3,2,'live','','2020-01-01',CURRENT_TIMESTAMP);
          INSERT INTO media_user_stream_session VALUES('live',2000000001,CURRENT_TIMESTAMP);
        """)
        result = scope["_table_metrics"](db)
        self.assertEqual(result[1]["state"], "live")
        self.assertEqual(result[1]["clients"], 1)
        self.assertEqual(result[2]["state"], "off")
        db.execute("UPDATE tv_stream_state SET seen_at='2020-01-01'")
        self.assertEqual(scope["_table_metrics"](db)[1]["state"], "error")


if __name__ == "__main__":
    unittest.main()
