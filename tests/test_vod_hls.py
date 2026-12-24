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
            "-t", "9", "-c:v", "libx264", "-threads", "2", "-g", "50", "-keyint_min", "50", "-sc_threshold", "0", "-c:a", "aac", str(self.source)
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

    def test_prepares_and_serves_live_hls(self):
        vod._start_process(self.app, self.channel)
        deadline = time.monotonic() + 60
        output = self.media / "_vod_channels" / str(self.channel)
        while time.monotonic() < deadline:
            if (output / "ready_0" / "schedule.json").exists():
                break
            vod._reconcile(self.app, self._db(), {self.channel: 0})
            time.sleep(0.2)
        from selovideomanager import vod_hls
        schedule = vod_hls.load_schedule(output, 0)
        self.assertIsNotNone(schedule)
        playlist, segment = vod_hls.live_playlist(schedule)
        self.assertIn("#EXT-X-MEDIA-SEQUENCE:", playlist)
        self.assertIn("#EXTINF:", playlist)
        probe = subprocess.run(["ffprobe", "-v", "error", "-show_streams", "-of", "json",
                                str(output / "ready_0" / segment)],
                               capture_output=True, text=True, check=True)
        streams = json.loads(probe.stdout)["streams"]
        self.assertTrue(any(s.get("codec_name") == "h264" for s in streams))
        self.assertTrue(any(s.get("codec_name") == "aac" for s in streams))
        client = self.app.test_client()
        self.assertEqual(client.get("/vod-channels/stream/test-token/index.m3u8").status_code, 200)
        self.assertEqual(client.get("/vod-channels/stream/test-token/" + segment).status_code, 200)
        alias = segment[:-3] + "_seq_123.ts"
        response = client.get("/vod-channels/stream/test-token/" + alias)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, "video/mp2t")
        self.assertEqual(client.get("/vod-channels/stream/test-token/ffmpeg.log").status_code, 404)

    def _db(self):
        import sqlite3
        db = sqlite3.connect(self.root / "app.db")
        db.row_factory = sqlite3.Row
        self.addCleanup(db.close)
        return db

    def test_customer_playlist_proxies_authorized_live_segments(self):
        from unittest.mock import patch
        from selovideomanager import customers
        with self.app.app_context():
            db = get_db()
            category = db.execute("SELECT id FROM live_channel_category LIMIT 1").fetchone()[0]
            db.execute("UPDATE vod_live_channel SET live_category_id=? WHERE id=?", (category, self.channel))
            db.commit()
        output = self.media / "_vod_channels" / str(self.channel) / "ready_0"
        output.mkdir(parents=True)
        segment = "segment_0_0_000000.ts"
        (output / segment).write_bytes(b"test-segment")
        (output / "schedule.json").write_text(json.dumps({
            "revision": 0, "start_at": time.time() - 1,
            "segments": [{"file": segment, "duration": 6, "boundary": True}]
        }), encoding="utf-8")
        user = {"id": 1, "username": "alice", "max_connections": 1}
        client = self.app.test_client()
        with patch.object(customers, "_active_xtream_user", return_value=user), \
             patch.object(customers, "_allowed_categories", return_value=(set(), set(), {category})), \
             patch.object(customers, "_reserve_stream_slot", return_value="session"), \
             patch.object(customers, "_finish_live_request"):
            listing = client.get("/get.php?username=alice&password=secret&type=m3u_plus")
            self.assertIn(f"/live/alice/secret/{self.channel}.m3u8", listing.text)
            self.assertNotIn("/stream/test-token/", listing.text)
            playlist = client.get(f"/live/alice/secret/{self.channel}.m3u8")
            self.assertEqual(playlist.status_code, 200)
            self.assertIn(f"/live/alice/secret/{self.channel}/", playlist.text)
            response = client.get(f"/live/alice/secret/{self.channel}/segment_0_0_000000_seq_0.ts")
            self.assertEqual(response.data, b"test-segment")
            response.close()
        with patch.object(customers, "_active_xtream_user", return_value=None):
            self.assertEqual(client.get(f"/live/alice/wrong/{self.channel}.m3u8").status_code, 404)
        with patch.object(customers, "_active_xtream_user", return_value=user), \
             patch.object(customers, "_allowed_categories", return_value=(set(), set(), set())):
            self.assertEqual(client.get(f"/live/alice/secret/{self.channel}.m3u8").status_code, 404)

    def test_clock_loops_with_discontinuity(self):
        from selovideomanager.vod_hls import live_playlist
        schedule = {"start_at": 100, "segments": [
            {"file": "a.ts", "duration": 6, "boundary": True},
            {"file": "b.ts", "duration": 6, "boundary": False}]}
        before, _ = live_playlist(schedule, now=105)
        after, _ = live_playlist(schedule, now=125)
        self.assertIn("#EXT-X-DISCONTINUITY\n", after)
        self.assertNotEqual(before, after)

    def test_segment_urls_are_unique_across_loops(self):
        from selovideomanager.vod_hls import live_playlist
        schedule = {"start_at": 100, "segments": [{"file": "segment_0_0_000000.ts", "duration": 6, "boundary": True}]}
        playlist, _ = live_playlist(schedule, now=125)
        urls = [line for line in playlist.splitlines() if line.startswith("segment_")]
        self.assertEqual(len(urls), len(set(urls)))
        self.assertTrue(all("_seq_" in url and url.endswith(".ts") for url in urls))

    def test_hls_uses_stream_copy_and_preserves_frames(self):
        video, audio = vod._probe_source(self.source)
        stage = self.root / "copy"
        stage.mkdir()
        command = vod._copy_hls_command(self.source, video, audio, stage, 0, 0, self.root)
        self.assertEqual(command[command.index("-c") + 1], "copy")
        self.assertNotIn("-vf", command)
        self.assertNotIn("libx264", command)
        subprocess.run(command, capture_output=True, check=True, timeout=30)
        from selovideomanager import vod_hls
        parts = vod_hls.read_part(stage, 0, 0)
        def hashes(path):
            result = subprocess.run(
                ["ffmpeg", "-v", "error", "-i", str(path), "-map", "0:v:0",
                 "-frames:v", "10", "-an", "-f", "framemd5", "-"],
                capture_output=True, text=True, check=True, timeout=30)
            return [line.rsplit(",", 1)[-1].strip() for line in result.stdout.splitlines()
                    if line and not line.startswith("#")]
        self.assertEqual(hashes(self.source), hashes(stage / parts[0]["file"]))
        self.assertEqual(len(hashes(self.source)), 10)

    def test_timestamps_continue_across_videos_and_loops(self):
        from selovideomanager import vod_hls
        video, audio = vod._probe_source(self.source)
        stage = self.root / "timeline"
        stage.mkdir()
        segments = []
        for position in range(2):
            command = vod._copy_hls_command(self.source, video, audio, stage, 0, position, self.root)
            subprocess.run(command, capture_output=True, check=True, timeout=30)
            segments.extend(vod_hls.read_part(stage, 0, position))
        schedule = {"start_at": 100, "segments": segments}
        index = next(i for i, part in enumerate(segments) if i and part["boundary"])
        name = segments[index]["file"][:-3] + "_seq_" + str(index) + ".ts"
        ticks = vod_hls.segment_timestamp_offset(schedule, name)
        expected = round(sum(float(s["duration"]) for s in segments[:index]) * 90000)
        self.assertEqual(ticks, expected)
        shifted = self.root / "shifted.ts"
        shifted.write_bytes(b"".join(vod_hls.shifted_segment(stage / segments[index]["file"], ticks)))
        def first_pts(path):
            result = subprocess.run(
                ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_packets",
                 "-show_entries", "packet=pts_time", "-of", "json", str(path)],
                capture_output=True, text=True, check=True, timeout=30)
            return float(json.loads(result.stdout)["packets"][0]["pts_time"])
        original = first_pts(stage / segments[index]["file"])
        self.assertAlmostEqual(first_pts(shifted) - original, ticks / 90000, places=3)
        loop_name = segments[0]["file"][:-3] + "_seq_" + str(len(segments)) + ".ts"
        self.assertEqual(vod_hls.segment_timestamp_offset(schedule, loop_name),
                         round(sum(float(s["duration"]) for s in segments) * 90000) % (1 << 33))

    def test_rejects_unsupported_codec_without_encoding(self):
        other = self.root / "mpeg4.mp4"
        subprocess.run(["ffmpeg", "-v", "error", "-i", str(self.source), "-t", "1",
                        "-c:v", "mpeg4", "-an", str(other)], check=True, timeout=30)
        with self.assertRaisesRegex(ValueError, "H.264"):
            vod._probe_source(other)

    def test_rejects_short_video_before_packaging(self):
        from unittest.mock import patch, MagicMock
        result = MagicMock()
        result.stdout = json.dumps({"streams": [
            {"codec_type": "video", "codec_name": "h264", "index": 0, "duration": "0.04", "nb_frames": "1"},
            {"codec_type": "audio", "codec_name": "aac", "index": 1, "duration": "9000"}]})
        with patch.object(vod.subprocess, "run", return_value=result):
            with self.assertRaisesRegex(ValueError, "Video izi eksik"):
                vod._probe_source(self.source)

    def test_rejects_audio_only_tail(self):
        from selovideomanager import transcodes
        self.assertIn("erken bitiyor", transcodes._short_video_message({"video": 0.04, "audio": 9000}))
        self.assertFalse(transcodes._short_video_message({"video": 9000, "audio": 9001}))

    def test_logo_keeps_video_for_full_duration(self):
        from selovideomanager import transcodes
        logo = self.root / "logo.png"
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                        "color=red:size=64x32", "-frames:v", "1", "-threads", "1", str(logo)],
                       check=True, timeout=30)
        profile = transcodes._default_profile(next(iter(transcodes.PROFILES)))
        profile.update(width=320, height=180, acceleration="cpu", video_codec="h264",
                       speed="fast", video_kbps=0, logo_path=str(logo))
        output = self.root / "logo-output.mp4"
        subprocess.run(transcodes._ffmpeg_command(self.source, output, profile),
                       capture_output=True, check=True, timeout=90)
        coverage = transcodes._video_coverage(output)
        self.assertGreater(coverage["video"], 8)
        self.assertGreater(coverage["audio"], 8)
        stage = self.root / "logo-hls"
        stage.mkdir()
        command = transcodes._ffmpeg_hls_command(
            self.source, stage / "part_0.m3u8", profile,
            stage / "segment_0_0_%06d.ts", stage / "progress.txt")
        subprocess.run(command, capture_output=True, check=True, timeout=90)
        from selovideomanager import vod_hls
        parts = vod_hls.read_part(stage, 0, 0)
        self.assertGreater(sum(part["duration"] for part in parts), 8)
        self.assertGreater((stage / parts[0]["file"]).stat().st_size, 0)

    def test_partial_build_is_playable_and_preserves_clock(self):
        from selovideomanager import vod_hls
        output = self.root / "partial"
        stage = output / ".build_0"
        stage.mkdir(parents=True)
        lines = ["#EXTM3U"]
        for index in range(3):
            name = "segment_0_0_" + str(index).zfill(6) + ".ts"
            (stage / name).write_bytes(b"test")
            lines.extend(["#EXTINF:6.0,", name])
        (stage / "part_0.m3u8").write_text("\n".join(lines) + "\n")
        schedule = vod_hls.available_schedule(output, 0)
        self.assertTrue(schedule["building"])
        playlist, segment = vod_hls.playlist_for_schedule(schedule, now=time.time() + 100)
        self.assertIn("_seq_", playlist)
        self.assertEqual(vod_hls.available_segment_directory(output, segment, 0), stage)
        start = schedule["start_at"]
        vod_hls.write_schedule(stage, output, 0, schedule["segments"])
        self.assertAlmostEqual(vod_hls.load_schedule(output, 0)["start_at"], start, places=2)

    def test_oversized_segments_require_normalization(self):
        from selovideomanager import vod_hls
        output = self.root / "output"
        directory = vod_hls.ready_dir(output, 0)
        directory.mkdir(parents=True)
        (directory / "segment_0_0_000000.ts").write_bytes(b"test")
        segment = {"file": "segment_0_0_000000.ts", "duration": 6}
        self.assertFalse(vod_hls.schedule_needs_normalization(output, 0, {"segments": [segment]}))
        segment["duration"] = 60
        self.assertTrue(vod_hls.schedule_needs_normalization(output, 0, {"segments": [segment]}))

    def test_source_validation_detects_truncation(self):
        self.assertTrue(vod._validate_source(self.source)["ok"])
        broken = self.root / "broken.mp4"
        broken.write_bytes(self.source.read_bytes()[:1024])
        self.assertFalse(vod._validate_source(broken)["ok"])


class ReleaseSourceTests(unittest.TestCase):
    def test_release_web_fallback_validates_origin(self):
        from unittest.mock import MagicMock, patch
        from selovideomanager import release_source
        response = MagicMock()
        response.__enter__.return_value = response
        response.geturl.return_value = "https://github.com/kurnaz03/SeloVideoManager/releases/tag/v1.9.69"
        with patch.object(release_source, "urlopen", side_effect=[OSError("rate limit"), response]):
            self.assertEqual(release_source._fetch_latest_version(), "1.9.69")
        response.geturl.return_value = "https://example.com/kurnaz03/SeloVideoManager/releases/tag/v1.9.69"
        with patch.object(release_source, "urlopen", side_effect=[OSError("rate limit"), response]):
            with self.assertRaises(ValueError):
                release_source._fetch_latest_version()


if __name__ == "__main__":
    unittest.main()
