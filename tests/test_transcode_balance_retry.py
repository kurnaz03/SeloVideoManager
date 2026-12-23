import ast
import sqlite3
import sys
import types
import unittest
import uuid
import shutil
from pathlib import Path
from types import SimpleNamespace

STAGE = Path(__file__).resolve().parents[1]


class PanelTests(unittest.TestCase):
    def setUp(self):
        self.root = STAGE / ("panel-test-" + uuid.uuid4().hex)
        self.root.mkdir()
        def cleanup():
            if self.root.parent == STAGE and self.root.name.startswith("panel-test-"):
                shutil.rmtree(self.root)
        self.addCleanup(cleanup)
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE transcode_job(id, output_path, status, worker_server_id,
                output_size, progress, error, error_report, completed_at, updated_at,
                cancel_requested, pause_requested);
            INSERT INTO transcode_job(id,output_path,status,worker_server_id)
            VALUES(1,'out.mp4','processing',3);
        """)
        balance = types.ModuleType("testpkg.balance")
        balance._agent_from_request = lambda: {"id": 3}
        balance.MAX_CHUNK_BYTES = 8 * 1024 * 1024
        sys.modules["testpkg.balance"] = balance
        self.addCleanup(sys.modules.pop, "testpkg.balance", None)
        self.request = SimpleNamespace(
            content_length=0, headers={}, get_data=lambda **kw: b"",
            get_json=lambda **kw: {"error": "timeout"})
        ns = {"__package__": "testpkg", "get_db": lambda: self.db,
              "request": self.request, "jsonify": lambda **kw: kw,
              "_media_paths": lambda path: (self.root, self.root / path)}
        tree = ast.parse((STAGE / "selovideomanager" / "transcodes.py").read_text(encoding="utf-8"))
        names = {"agent_chunk", "agent_fail", "start_job"}
        nodes = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in names]
        for node in nodes:
            node.decorator_list = []
        exec(compile(ast.Module(body=nodes, type_ignores=[]), "transcodes.py", "exec"), ns)
        self.ns = ns

    def test_remote_failure_keeps_server_for_retry(self):
        self.ns["agent_fail"](1)
        row = self.db.execute("SELECT status,worker_server_id FROM transcode_job").fetchone()
        self.assertEqual(tuple(row), ("failed", 3))
        self.ns["start_job"](1)
        row = self.db.execute("SELECT status,worker_server_id FROM transcode_job").fetchone()
        self.assertEqual(tuple(row), ("queued", 3))

    def test_repeated_chunk_is_safe(self):
        def send(offset, data):
            self.request.content_length = len(data)
            self.request.headers = {"X-Chunk-Offset": str(offset), "X-Chunk-Total": "8"}
            self.request.get_data = lambda **kw: data
            return self.ns["agent_chunk"](1)
        self.assertTrue(send(0, b"abcd")["ok"])
        self.assertTrue(send(4, b"efgh")["ok"])
        self.assertTrue(send(4, b"efgh")["ok"])
        self.assertEqual((self.root / ".selo-transcode-1.part").read_bytes(), b"abcdefgh")


if __name__ == "__main__":
    unittest.main()
