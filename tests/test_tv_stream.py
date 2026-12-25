import importlib.util
import os
import unittest
from pathlib import Path

root = Path(__file__).resolve().parent
if root.name == "tests":
    root = root.parent
path = root / "selovideomanager" / "tv_stream_worker.py"
spec = importlib.util.spec_from_file_location("tv_stream_worker", path)
worker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(worker)


class CommandTests(unittest.TestCase):
    def test_copy_does_not_encode(self):
        args = worker.command({"source": "https://example.org/live.m3u8", "output": "/tmp/tv"})
        self.assertEqual(args[args.index("-c") + 1], "copy")
        self.assertIn("delete_segments+temp_file+omit_endlist", args)
        self.assertEqual(args[-1], os.path.join("/tmp/tv", "index.m3u8"))

    def test_encode_gpu(self):
        args = worker.command({"source": "https://example.org/live", "output": "/tmp/tv",
            "mode": "encode", "encoder": "hevc_nvenc", "height": 1080, "fps": 25,
            "bitrate": 4000, "audio": "aac"})
        self.assertIn("hevc_nvenc", args)
        self.assertIn("scale=-2:1080", args)
        self.assertIn("4000k", args)
        self.assertIn("-ac", args)

    def test_rejects_bad_source_and_encoder(self):
        for source in ("file:///etc/passwd", "https://user:pass@example.org/live"):
            with self.assertRaises(ValueError):
                worker.command({"source": source, "output": "/tmp/tv"})
        with self.assertRaises(ValueError):
            worker.command({"source": "https://example.org/live", "output": "/tmp/tv",
                            "mode": "encode", "encoder": "invalid"})


if __name__ == "__main__":
    unittest.main()
