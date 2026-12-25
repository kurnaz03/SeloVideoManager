import importlib.util
import unittest
from pathlib import Path
from unittest.mock import patch

root = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("tv_worker_failover", root / "selovideomanager" / "tv_stream_worker.py")
worker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(worker)


class FailoverTests(unittest.TestCase):
    def setUp(self):
        self.supervisor = worker.Supervisor.__new__(worker.Supervisor)
        self.supervisor.source_state = {}
        self.supervisor.retry = {}

    def test_backup_then_primary_with_backoff(self):
        s = self.supervisor
        with patch.object(worker.time, "monotonic", return_value=100):
            self.assertEqual(s.source_index(1, 2), 0)
            s.failed(1, 2, True)
            self.assertEqual(s.source_index(1, 2), 1)
            self.assertEqual(s.retry[1], 103)
            s.failed(1, 2, True)
            self.assertEqual(s.source_index(1, 2), 0)
            self.assertEqual(s.retry[1], 106)

    def test_no_backup_and_new_revision(self):
        s = self.supervisor
        s.failed(1, 2, False)
        self.assertEqual(s.source_index(1, 2), 0)
        s.failed(1, 2, True)
        self.assertEqual(s.source_index(1, 3), 0)
        self.assertEqual(s.source_state[1][2], 0)


if __name__ == "__main__":
    unittest.main()
