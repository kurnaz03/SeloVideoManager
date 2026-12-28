import ast
import json
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

root = Path(__file__).resolve().parents[1]


def helpers(filename):
    tree = ast.parse((root / "selovideomanager" / filename).read_text(encoding="utf-8"))
    nodes = [n for n in tree.body if isinstance(n, ast.FunctionDef)
             and n.name in ("youtube_format", "verify_youtube_quality")]
    scope = {"subprocess": subprocess, "json": json}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), filename, "exec"), scope)
    return scope


class YoutubeQualityTests(unittest.TestCase):
    def test_selectors_match_and_do_not_allow_lower_resolution(self):
        main, agent = helpers("downloader.py"), helpers("balance_agent.py")
        for quality in ("1080", "720", "480", "best"):
            fmt = main["youtube_format"](quality)
            self.assertEqual(fmt, agent["youtube_format"](quality))
            if quality != "best":
                self.assertIn("[height=" + quality + "]", fmt)
                self.assertNotIn("<=", fmt)
        with self.assertRaises(ValueError):
            main["youtube_format"]("360")

    def test_rejects_low_resolution_on_both_workers(self):
        for filename in ("downloader.py", "balance_agent.py"):
            verify = helpers(filename)["verify_youtube_quality"]
            output = subprocess.CompletedProcess([], 0, '{"streams":[{"width":640,"height":360}]}')
            with patch.object(subprocess, "run", return_value=output):
                with self.assertRaises(ValueError):
                    verify("video.mp4", "1080")
                verify("video.mp4", "best")
            output.stdout = '{"streams":[{"width":1920,"height":1080}]}'
            with patch.object(subprocess, "run", return_value=output):
                verify("video.mp4", "1080")


if __name__ == "__main__":
    unittest.main()
