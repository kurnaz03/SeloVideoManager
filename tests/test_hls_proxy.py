import http.client
import importlib.util
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import threading
import unittest
import urllib.request
from urllib.parse import urlsplit

spec = importlib.util.spec_from_file_location(
    "hls_proxy", Path(__file__).resolve().parents[1] / "selovideomanager" / "hls_proxy.py"
)
proxy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(proxy)


class Fixture(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        if self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "http://blocked.invalid/private")
            self.end_headers()
            return
        bodies = {
            "/video.m3u8": b'#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI="key.key"\nseg.ts\n#EXT-X-ENDLIST\n',
            "/bad.m3u8": b"#EXTM3U\nhttp://blocked.invalid/seg.ts\n",
            "/drm.m3u8": b'#EXTM3U\n#EXT-X-KEY:METHOD=SAMPLE-AES,URI="key.key"\n',
            "/seg.ts": b"segment",
            "/key.key": b"key",
        }
        body = bodies.get(self.path, b"")
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class RelayTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Fixture)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()

    def validate(self, url):
        if not url.startswith(self.base + "/"):
            raise ValueError("blocked")

    def handler(self):
        validate = self.validate

        class Redirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, response, code, msg, headers, new_url):
                validate(new_url)
                return super().redirect_request(req, response, code, msg, headers, new_url)

        return Redirect()

    def get(self, url):
        parts = urlsplit(url)
        conn = http.client.HTTPConnection(parts.hostname, parts.port, timeout=5)
        try:
            conn.request("GET", parts.path)
            response = conn.getresponse()
            return response.status, response.read()
        finally:
            conn.close()

    def test_rewrites_and_fetches_resources(self):
        with proxy.relay([self.base + "/video.m3u8"], self.validate, self.handler) as urls:
            status, body = self.get(urls[0])
            self.assertEqual(status, 200)
            lines = body.decode().splitlines()
            key = lines[1].split('URI="')[1].split('"')[0]
            self.assertEqual(self.get(key), (200, b"key"))
            self.assertEqual(self.get(lines[2]), (200, b"segment"))

    def test_blocks_nested_urls_redirects_and_drm(self):
        urls = [self.base + path for path in ("/bad.m3u8", "/redirect", "/drm.m3u8")]
        with proxy.relay(urls, self.validate, self.handler) as local:
            for url in local:
                self.assertEqual(self.get(url)[0], 502)


if __name__ == "__main__":
    unittest.main()
