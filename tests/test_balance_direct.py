import importlib.util
import io
import unittest
import uuid
import shutil
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("balance_agent_test", ROOT / "selovideomanager" / "balance_agent.py")
agent = importlib.util.module_from_spec(spec)
spec.loader.exec_module(agent)


class Response(io.BytesIO):
    class Headers(dict):
        def get_content_type(self):
            return "video/mp4"

    headers = Headers({"Content-Length": "5", "Content-Disposition": 'attachment; filename="sample.mp4"'})

    def geturl(self):
        return "https://example.com/video"


class DirectDownloadTests(unittest.TestCase):
    def test_direct_download_with_content_disposition(self):
        folder = ROOT / (".test-direct-" + uuid.uuid4().hex)
        folder.mkdir()
        try:
            with patch.object(agent, "_validate_public_url"), \
                 patch.object(agent, "_wait_for_upload_control"), \
                 patch.object(agent.urllib.request, "build_opener") as opener:
                opener.return_value.open.return_value = Response(b"video")
                path = agent._download_direct({"id": 42, "url": "https://example.com/video"}, folder)
            self.assertEqual(path.read_bytes(), b"video")
            self.assertEqual(path.name, "sample [job42].mp4")
        finally:
            shutil.rmtree(folder)


if __name__ == "__main__":
    unittest.main()
