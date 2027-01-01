"""Loopback HLS relay. Validate every upstream URL and rewrite playlist references."""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import re
import secrets
import threading
import urllib.request
from urllib.parse import urljoin, urlsplit

URI = re.compile(r'URI="([^"]*)"')


@contextmanager
def relay(urls, validate, redirect_handler, info=None):
    targets = {}
    video_playlists = {urls[0]}
    keys = {}
    lock = threading.Lock()

    def register(url):
        validate(url)
        with lock:
            key = keys.get(url)
            if key is None:
                if len(targets) >= 100000:
                    raise ValueError("Too many HLS resources")
                key = secrets.token_urlsafe(24)
                targets[key] = url
                keys[url] = key
        path = urlsplit(url).path.lower()
        suffix = next((ext for ext in (".m3u8", ".m4s", ".mp4", ".aac", ".ts", ".vtt", ".key") if path.endswith(ext)), ".ts")
        return f"http://127.0.0.1:{server.server_port}/{key}/resource{suffix}"

    def rewrite(data, base, target):
        text = data.decode("utf-8-sig")
        with lock:
            video = target in video_playlists
        if info is not None and video and "#EXT-X-ENDLIST" in text:
            durations = re.findall(r"^#EXTINF:([0-9]+(?:\.[0-9]+)?)", text, re.M)
            if durations:
                info["duration_seconds"] = sum(float(value) for value in durations)
        lines = []
        variant = False
        for line in text.splitlines():
            line = line.strip()
            if "{$" in line or line.startswith("#EXT-X-DEFINE"):
                raise ValueError("HLS variables are unsupported")
            if line.startswith(("#EXT-X-KEY:", "#EXT-X-SESSION-KEY:")):
                method = re.search(r"(?:[:,])METHOD=([^,]+)", line)
                keyformat = re.search(r'(?:[:,])KEYFORMAT="([^"]+)"', line)
                if (method and method.group(1) not in {"NONE", "AES-128"}) or (keyformat and keyformat.group(1) != "identity"):
                    raise ValueError("DRM HLS is unsupported")
            if line.startswith("#EXT-X-STREAM-INF:"):
                variant = True
            if line and not line.startswith("#"):
                absolute = urljoin(base, line)
                if video and variant:
                    with lock:
                        video_playlists.add(absolute)
                variant = False
                line = register(absolute)
            elif 'URI="' in line:
                line = URI.sub(lambda match: 'URI="' + register(urljoin(base, match.group(1))) + '"', line)
                if len(re.findall(r"URI=", line)) != len(URI.findall(line)):
                    raise ValueError("Invalid HLS URI")
            elif re.search(r"(?:[:,])(?:[A-Z0-9-]*URI|URL)=", line):
                raise ValueError("Unsupported HLS URI")
            lines.append(line)
        return ("\n".join(lines) + "\n").encode()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            with lock:
                target = targets.get(self.path.split("/")[1] if self.path.startswith("/") else "")
            if not target:
                self.send_error(404)
                return
            try:
                validate(target)
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), redirect_handler())
                headers = {"User-Agent": "SeloVideoManager"}
                if self.headers.get("Range"):
                    headers["Range"] = self.headers["Range"]
                with opener.open(urllib.request.Request(target, headers=headers), timeout=30) as response:
                    first = response.read(4096)
                    if first.lstrip(b"\xef\xbb\xbf \r\n").startswith(b"#EXTM3U"):
                        body = first + response.read(4 * 1024 * 1024 + 1)
                        if len(body) > 4 * 1024 * 1024:
                            raise ValueError("Playlist too large")
                        body = rewrite(body, response.geturl(), target)
                        self.send_response(200)
                        self.send_header("Content-Type", "application/vnd.apple.mpegurl")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                        self.wfile.flush()
                    else:
                        self.send_response(response.status)
                        for name in ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges"):
                            if response.headers.get(name):
                                self.send_header(name, response.headers[name])
                        self.end_headers()
                        self.wfile.write(first)
                        self.wfile.flush()
                        while chunk := response.read(1024 * 1024):
                            self.wfile.write(chunk)
                            self.wfile.flush()
            except (OSError, ValueError, UnicodeError):
                try:
                    self.send_error(502)
                except OSError:
                    pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield [register(url) for url in urls]
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
