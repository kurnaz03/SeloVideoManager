import ast
import json
import subprocess
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch

root = Path(__file__).resolve().parents[1]
tree = ast.parse((root / "selovideomanager/downloader.py").read_text(encoding="utf-8"))
node = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "youtube_format_diagnostic")
package = types.ModuleType("_yt_diag")
package.__path__ = []
package.youtube_pot = types.SimpleNamespace(ping=lambda: False)
sys.modules[package.__name__] = package
scope = {"__package__": package.__name__, "subprocess": subprocess, "sys": sys, "json": json,
         "youtube_runtime_args": lambda app: []}
exec(compile(ast.Module(body=[node], type_ignores=[]), "<diagnostic>", "exec"), scope)


class DiagnosticTests(unittest.TestCase):
    def test_formats_and_403_without_signed_urls(self):
        output = json.dumps({"formats": [
            {"height": 720, "vcodec": "avc1", "url": "https://example.test/secret"},
            {"height": 1080, "vcodec": "vp9"},
            {"height": None, "vcodec": "none"}]})
        with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, output)):
            message = scope["youtube_format_diagnostic"](None, "https://example.test/video", None, "http error 403")
        self.assertIn("1080p, 720p", message)
        self.assertIn("403", message)
        self.assertNotIn("secret", message)

    def test_timeout_is_actionable(self):
        with patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired("yt_dlp", 45)):
            message = scope["youtube_format_diagnostic"](None, "https://example.test/video", None, "")
        self.assertIn("PO Token", message)


if __name__ == "__main__":
    unittest.main()
