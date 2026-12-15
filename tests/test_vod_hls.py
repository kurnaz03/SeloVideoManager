import fcntl
import json
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path

from selovideomanager import create_app, get_db
from selovideomanager import vod_channels as vod


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg required")
class VodHlsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.app = create_app({"TESTING": True, "DATABASE_PATH": str(self.root / "app.db")})
        self.media = self.root / "media"
        self.media.mkdir()
        self.source = self.media / "source.mp4"
        subprocess.run([
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
            "-t", "9", "-c:v", "mpeg4", "-c:a", "aac", str(self.source)
        ], check=True, timeout=30)
        with self.app.app_context():
            db = get_db()
            profile = db.execute("INSERT INTO transcode_profile(name) VALUES('Test')").lastrowid
            category = db.execute(
                "INSERT INTO vod_channel_category(name, transcode_profile_id) VALUES('Test',?)",
                (profile,)
            ).lastrowid
            movie = db.execute(
                "INSERT INTO movie(title, relative_path) VALUES('Test', 'source.mp4')"
            ).lastrowid
            db.execute("INSERT INTO vod_channel_category_video(category_id,movie_id) VALUES(?,?)",
                       (category, movie))
            self.channel = db.execute(
                "INSERT INTO vod_live_channel(name,profile_id,access_token,is_enabled) VALUES('Test',?,'test-token',1)",
                (profile,)
            ).lastrowid
            db.execute("INSERT INTO vod_live_channel_item(channel_id,movie_id) VALUES(?,?)",
                       (self.channel, movie))
            db.commit()

    def tearDown(self):
        vod._stop_process(self.channel)
        self.temp.cleanup()

    def test_incompatible_source_becomes_video_and_audio_hls(self):
        self.assertEqual(vod._video_rate(self.source), "25")
        vod._start_process(self.app, self.channel)
        manifest = self.media / "_vod_channels" / str(self.channel) / "index.m3u8"
        deadline = time.monotonic() + 35
        while time.monotonic() < deadline:
            if manifest.exists() and "#EXTINF:" in manifest.read_text():
                break
            time.sleep(0.5)
        self.assertTrue(manifest.exists(), "HLS manifest was not produced")
        content = manifest.read_text()
        segments = [line for line in content.splitlines() if line.endswith(".ts")]
        self.assertTrue(segments, content)
        result = subprocess.run([
            "ffprobe", "-v", "error", "-show_streams", "-of", "json",
            str(manifest.parent / segments[-1])
        ], capture_output=True, text=True, check=True, timeout=15)
        streams = json.loads(result.stdout)["streams"]
        self.assertTrue(any(s.get("codec_name") == "h264" and s.get("pix_fmt") == "yuv420p"
                            for s in streams if s.get("codec_type") == "video"))
        self.assertTrue(any(s.get("codec_name") == "aac" for s in streams if s.get("codec_type") == "audio"))

    def test_timestamp_gap_does_not_stall_hls(self):
        subprocess.run([
            "ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
            "testsrc2=size=320x180:rate=25", "-frames:v", "225",
            "-vf", r"setpts=PTS+gte(N\,1)*3600/TB", "-fps_mode", "vfr",
            "-c:v", "mpeg4", str(self.source)
        ], check=True, timeout=30)
        vod._start_process(self.app, self.channel)
        manifest = self.media / "_vod_channels" / str(self.channel) / "index.m3u8"
        deadline = time.monotonic() + 35
        while time.monotonic() < deadline and not manifest.exists():
            time.sleep(0.5)
        self.assertTrue(manifest.exists(), "Timestamp gap stalled HLS")

    def test_monitor_starts_and_stops_channel(self):
        stop = threading.Event()
        thread = threading.Thread(target=vod._monitor, args=(self.app, stop), daemon=True)
        thread.start()
        manifest = self.media / "_vod_channels" / str(self.channel) / "index.m3u8"
        try:
            deadline = time.monotonic() + 40
            while time.monotonic() < deadline and not manifest.exists():
                time.sleep(0.5)
            self.assertTrue(manifest.exists(), str(vod._monitor_state))
            with self.app.app_context():
                db = get_db()
                db.execute("UPDATE vod_live_channel SET is_enabled=0 WHERE id=?", (self.channel,))
                db.commit()
            deadline = time.monotonic() + 10
            while self.channel in vod._processes and time.monotonic() < deadline:
                time.sleep(0.5)
            self.assertNotIn(self.channel, vod._processes)
        finally:
            stop.set()
            thread.join(timeout=15)

    def test_source_validation_detects_truncation(self):
        self.assertTrue(vod._validate_source(self.source)["ok"])
        broken = self.root / "broken.mp4"
        broken.write_bytes(self.source.read_bytes()[:1024])
        self.assertFalse(vod._validate_source(broken)["ok"])

    def test_only_one_monitor_can_hold_lease(self):
        path = self.root / ".vod-monitor.lock"
        with path.open("a") as first, path.open("a") as second:
            fcntl.flock(first.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(BlockingIOError):
                fcntl.flock(second.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_internal_files_are_not_public(self):
        client = self.app.test_client()
        self.assertEqual(client.get("/vod-channels/stream/test-token/ffmpeg.log").status_code, 404)
        self.assertEqual(client.get("/vod-channels/stream/test-token/input.ffconcat").status_code, 404)


if __name__ == "__main__":
    unittest.main()
