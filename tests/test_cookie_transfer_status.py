import ast
import contextlib
import json
import sqlite3
import unittest
from pathlib import Path

root = Path(__file__).resolve().parents[1]
tree = ast.parse((root / "selovideomanager/youtube_session.py").read_text(encoding="utf-8"))
names = {"_sync_state", "_set_sync_state", "_last_sync", "_current_sync_state"}
nodes = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in names]


class TransferStatusTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.execute("CREATE TABLE app_setting(key TEXT PRIMARY KEY,value TEXT,updated_at TEXT)")
        self.scope = {"get_db": lambda: self.db, "json": json, "_sync_lock": contextlib.nullcontext}
        exec(compile(ast.Module(body=nodes, type_ignores=[]), "<status>", "exec"), self.scope)

    def tearDown(self):
        self.db.close()

    def test_last_success_survives_failed_transfer(self):
        self.db.execute("""INSERT INTO app_setting VALUES
            ('youtube_cookies_encrypted','encrypted','2026-12-29 12:34:56')""")
        self.scope["_set_sync_state"]("error", 0, "Aktarım başarısız.")
        self.assertEqual(self.scope["_last_sync"](), "2026-12-29T12:34:56Z")
        self.assertEqual(self.scope["_sync_state"]()["state"], "error")

    def test_interrupted_transfer_is_not_left_running(self):
        self.scope["_set_sync_state"]("running", 55, "Doğrulanıyor")
        state = self.scope["_current_sync_state"]()
        self.assertEqual(state["state"], "error")
        self.assertEqual(state["progress"], 0)


if __name__ == "__main__":
    unittest.main()
