import importlib.util
import io
import shutil
import subprocess
import threading
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

STAGE = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("balance_agent_test", STAGE / "selovideomanager" / "balance_agent.py")
agent = importlib.util.module_from_spec(spec)
spec.loader.exec_module(agent)


class Response(io.BytesIO):
    status = 206
    def __init__(self, data, start, end, size):
        super().__init__(data)
        self.headers = {"Content-Range": f"bytes {start}-{end}/{size}", "ETag": '"source"'}


class TransferTests(unittest.TestCase):
    def setUp(self):
        self.root = STAGE / ("transfer-test-" + uuid.uuid4().hex)
        self.root.mkdir()
        def cleanup():
            if self.root.parent == STAGE and self.root.name.startswith("transfer-test-"):
                shutil.rmtree(self.root)
        self.addCleanup(cleanup)

    def test_range_retry_and_complete(self):
        source = b"abcdefghij"
        requested = []
        def fetch(request, timeout):
            start = int(request.get_header("Range").split("=")[1].split("-")[0])
            requested.append(start)
            if len(requested) == 2:
                raise TimeoutError("temporary")
            end = min(start + 3, len(source) - 1)
            return Response(source[start:end + 1], start, end, len(source))
        with patch.object(agent, "INPUT_CHUNK_SIZE", 4), \
             patch.object(agent, "load_config", return_value=("https://panel.example", "token")), \
             patch.object(agent, "urlopen", side_effect=fetch), \
             patch.object(agent, "_wait_for_transcode_control"), \
             patch.object(agent, "api_request"), patch.object(agent.time, "sleep"):
            result = agent._download_transcode_input({"id": 1}, self.root / "source.mp4")
        self.assertEqual(result.read_bytes(), source)
        self.assertEqual(requested, [0, 4, 4, 8])

    def test_changed_source_is_rejected(self):
        responses = [Response(b"abcd", 0, 3, 8), Response(b"efgh", 4, 7, 9)]
        with patch.object(agent, "INPUT_CHUNK_SIZE", 4), \
             patch.object(agent, "load_config", return_value=("https://panel.example", "token")), \
             patch.object(agent, "urlopen", side_effect=responses), \
             patch.object(agent, "_wait_for_transcode_control"), patch.object(agent, "api_request"):
            with self.assertRaises(ValueError):
                agent._download_transcode_input({"id": 1}, self.root / "source.mp4")
        self.assertFalse(list(self.root.iterdir()))

    def test_explicit_nvidia_never_uses_cpu(self):
        with patch.object(agent, "_available_ffmpeg_encoders", return_value={"h264_nvenc", "libx264"}), \
             patch.object(agent.subprocess, "run", side_effect=FileNotFoundError()):
            with self.assertRaises(RuntimeError):
                agent._select_transcode_encoder({"video_codec": "h264", "acceleration": "nvidia"})

    def test_retry_exhaustion(self):
        with patch.object(agent.time, "sleep"):
            with self.assertRaises(agent.PanelConnectionError):
                agent._retry_transfer(lambda: (_ for _ in ()).throw(TimeoutError()), attempts=2)

    def test_progress_reporting_does_not_block_ffmpeg_reader(self):
        started, release = threading.Event(), threading.Event()
        def slow_request(*args, **kwargs):
            started.set()
            release.wait(2)
        with patch.object(agent, "api_request", side_effect=slow_request):
            reporter = agent.TranscodeProgressReporter(1)
            try:
                reporter.report(12)
                self.assertTrue(started.wait(1))
                reporter.report(13)
                self.assertFalse(release.is_set())
            finally:
                release.set()
                reporter.close()
            self.assertFalse(reporter.thread.is_alive())


if __name__ == "__main__":
    unittest.main()

