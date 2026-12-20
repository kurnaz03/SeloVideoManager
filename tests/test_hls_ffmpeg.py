import functools
import importlib.util
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import shutil
import subprocess
import threading
import unittest
import urllib.request
import uuid
from contextlib import contextmanager

spec = importlib.util.spec_from_file_location(
    "hls_proxy", Path(__file__).resolve().parents[1] / "selovideomanager" / "hls_proxy.py"
)
proxy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(proxy)
FFMPEG = os.environ.get("FFMPEG_TEST_BINARY") or shutil.which("ffmpeg")


@contextmanager
def test_directory():
    root = Path(__file__).resolve().parent / ("hls-test-" + uuid.uuid4().hex)
    root.mkdir()
    try:
        yield root
    finally:
        shutil.rmtree(root)


@unittest.skipUnless(FFMPEG, "FFmpeg is not installed")
class FFmpegTest(unittest.TestCase):
    def test_separate_video_and_audio(self):
        with test_directory() as root:
            for name, source, codec in (
                ("video", "color=c=blue:s=320x180:r=25", ["-an", "-c:v", "libx264", "-pix_fmt", "yuv420p"]),
                ("audio", "sine=frequency=440:sample_rate=44100", ["-vn", "-c:a", "aac"]),
            ):
                cmd = [FFMPEG, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", source,
                       "-t", "2", *codec, "-f", "hls", "-hls_time", "1",
                       "-hls_playlist_type", "vod", "-hls_segment_type", "fmp4",
                       "-hls_fmp4_init_filename", name + "-init.mp4",
                       "-hls_segment_filename", name + "%d.m4s", name + ".m3u8"]
                result = subprocess.run(cmd, cwd=root, capture_output=True)
                self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))

            class Quiet(SimpleHTTPRequestHandler):
                def log_message(self, *_):
                    pass

            server = ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Quiet, directory=str(root)))
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{server.server_port}/"

            def validate(url):
                if not url.startswith(base):
                    raise ValueError("blocked")

            try:
                with proxy.relay([base + "video.m3u8", base + "audio.m3u8"], validate,
                                 urllib.request.HTTPRedirectHandler) as urls:
                    cmd = [FFMPEG, "-nostdin", "-hide_banner", "-loglevel", "error", "-y"]
                    for url in urls:
                        cmd += ["-protocol_whitelist", "http,tcp,crypto", "-f", "hls",
                                "-allowed_extensions", "ALL", "-i", url]
                    output = root / "merged.mp4"
                    cmd += ["-map", "0:v:0", "-map", "1:a:0", "-c", "copy", "-movflags",
                            "+faststart", str(output)]
                    result = subprocess.run(cmd, capture_output=True, timeout=60)
                    self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
                    info = subprocess.run([FFMPEG, "-hide_banner", "-i", str(output)], capture_output=True)
                    self.assertIn(b"Video:", info.stderr)
                    self.assertIn(b"Audio:", info.stderr)
            finally:
                server.shutdown()
                server.server_close()
                thread.join()
