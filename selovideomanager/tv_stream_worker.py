"""Standalone TV HLS worker, also distributed to authenticated balance agents."""
import json
import hashlib
import inspect
import os
import re
import sys
import signal
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from fractions import Fraction
from pathlib import Path
from urllib.parse import urlsplit


def command(config):
    source = config["source"]
    url = urlsplit(source)
    if url.scheme not in ("http", "https") or not url.hostname or url.username or url.password:
        raise ValueError("Invalid source")
    out = config["output"]
    args = ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "warning",
            "-rw_timeout", "15000000", "-reconnect", "1",
            "-reconnect_streamed", "1", "-reconnect_delay_max", "5",
            "-i", source, "-map", "0:v:0", "-map", "0:a:0?", "-sn", "-dn"]
    mode = config.get("mode", "copy")
    if mode == "copy":
        args += ["-c", "copy"]
    elif mode == "encode":
        encoder = config["encoder"]
        if encoder in ("auto_h264", "auto_hevc"):
            codec = encoder.removeprefix("auto_")
            try:
                subprocess.run(["nvidia-smi", "-L"], stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, timeout=5, check=True)
                encoders = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"],
                    capture_output=True, text=True, timeout=10, check=True).stdout
                gpu = "h264_nvenc" if codec == "h264" else "hevc_nvenc"
                if gpu not in encoders:
                    raise ValueError("GPU encoder unavailable")
                encoder = gpu
            except (OSError, ValueError, subprocess.SubprocessError):
                encoder = "libx264" if codec == "h264" else "libx265"
        if encoder not in ("libx264", "libx265", "h264_nvenc", "hevc_nvenc", "h264_qsv", "hevc_qsv"):
            raise ValueError("Invalid encoder")
        args += ["-c:v", encoder]
        height = int(config.get("height", 0))
        if height in (480, 720, 1080, 2160):
            args += ["-vf", f"scale=-2:{height}"]
        fps = int(config.get("fps", 0))
        if fps in (25, 30, 50, 60):
            args += ["-r", str(fps)]
        bitrate = int(config.get("bitrate", 0))
        if 0 < bitrate <= 100000:
            args += ["-b:v", f"{bitrate}k"]
        audio = config.get("audio", "aac")
        args += ["-c:a", "copy"] if audio == "copy" else ["-c:a", "aac", "-ac", "2", "-b:a", "160k"]
        args += ["-force_key_frames", "expr:gte(t,n_forced*4)"]
    else:
        raise ValueError("Invalid mode")
    args += ["-f", "hls", "-hls_time", "4", "-hls_list_size", "6",
             "-hls_flags", "delete_segments+temp_file+omit_endlist",
             "-hls_segment_filename", os.path.join(out, "seg_%d.ts"),
             os.path.join(out, "index.m3u8")]
    return args


def probe_playlist(directory):
    """Inspect generated local HLS only. Never return source URLs or ffprobe logs."""
    directory = Path(directory)
    playlist = directory / "index.m3u8"
    try:
        output = subprocess.run(
            ["ffprobe", "-v", "error", "-analyzeduration", "3000000", "-probesize", "2000000",
             "-show_entries", "stream=codec_type,codec_name,width,height,avg_frame_rate,r_frame_rate,bit_rate",
             "-of", "json", str(playlist)], capture_output=True, timeout=15, check=True)
        if len(output.stdout) > 65536:
            return {}
        streams = json.loads(output.stdout).get("streams", [])
        video = next((s for s in streams if s.get("codec_type") == "video"), {})
        audio = next((s for s in streams if s.get("codec_type") == "audio"), {})
        def fps(value):
            try:
                n = float(Fraction(str(value)))
                return round(n, 2) if 0 < n <= 240 else 0
            except (ValueError, ZeroDivisionError, TypeError):
                return 0
        duration, size, seconds = 0, 0, None
        for line in playlist.read_text(encoding="utf-8").splitlines():
            if line.startswith("#EXTINF:"):
                seconds = float(line.split(":", 1)[1].split(",", 1)[0])
            elif seconds is not None and re.fullmatch(r"seg_\d+\.ts", line):
                try:
                    size += (directory / line).stat().st_size
                    duration += seconds
                except OSError:
                    pass
                seconds = None
        return {"video": str(video.get("codec_name", ""))[:24],
                "audio": str(audio.get("codec_name", ""))[:24],
                "width": int(video.get("width") or 0), "height": int(video.get("height") or 0),
                "fps": fps(video.get("avg_frame_rate")) or fps(video.get("r_frame_rate")),
                "kbps": round(size * 8 / duration / 1000) if duration > 0 else 0}
    except (OSError, ValueError, TypeError, subprocess.SubprocessError):
        return {}


class Supervisor:
    """Manage one isolated FFmpeg process per assigned channel."""
    def __init__(self, root, worker):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.root.chmod(0o700)
        self.worker = str(worker)
        self.processes = {}
        self.retry = {}
        self.source_state = {}
        self.playlists = {}
        self.probes = {}
        self.last_probe = {}
        self.info = {}
        self.pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="tv-probe")

    def failed(self, cid, revision, has_backup):
        rev, index, failures = self.source_state.get(cid, (revision, 0, 0))
        if rev != revision:
            index, failures = 0, 0
        failures += 1
        index = (index + 1) % (2 if has_backup else 1)
        self.source_state[cid] = (revision, index, failures)
        self.retry[cid] = time.monotonic() + min(60, 3 * 2 ** min(failures - 1, 5))

    def source_index(self, cid, revision):
        rev, index, failures = self.source_state.get(cid, (revision, 0, 0))
        if rev != revision:
            index, failures = 0, 0
        self.source_state[cid] = (revision, index, failures)
        return index

    def telemetry(self, cid, revision, out):
        key = (cid, revision)
        now = time.monotonic()
        try:
            digest = hashlib.sha256((out / "index.m3u8").read_bytes()).digest()
        except OSError:
            return False, {}
        previous = self.playlists.get(key)
        if not previous or previous[0] != digest:
            self.playlists[key] = (digest, now)
        healthy = now - self.playlists[key][1] <= 35
        future = self.probes.get(key)
        if future and future.done():
            self.probes.pop(key, None)
            try:
                self.info[key] = future.result()
            except Exception:
                self.info[key] = {}
        if healthy and key not in self.probes and len(self.probes) < 2 and now - self.last_probe.get(key, -1000) >= 60:
            self.probes[key] = self.pool.submit(probe_playlist, out)
            self.last_probe[key] = now
        return healthy, self.info.get(key, {})

    def stop(self, cid):
        entry = self.processes.pop(cid, None)
        if not entry:
            return
        process, log, _revision, _started = entry
        key = (cid, _revision)
        self.playlists.pop(key, None)
        self.info.pop(key, None)
        self.last_probe.pop(key, None)
        future = self.probes.pop(key, None)
        if future:
            future.cancel()
        if process.poll() is None:
            try:
                os.killpg(process.pid, signal.SIGTERM)
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()
            except ProcessLookupError:
                pass
        log.close()

    def sync(self, rows, report):
        # Older agents accept four status arguments.
        try:
            inspect.signature(report).bind(0, 0, "live", "", {})
            emit = report
        except TypeError:
            emit = lambda cid, rev, state, error, info: report(cid, rev, state, error)
        wanted = {int(r["id"]): r for r in rows if r["enabled"]}
        for cid in list(self.source_state):
            if cid not in wanted or self.source_state[cid][0] != wanted[cid]["revision"]:
                self.source_state.pop(cid, None)
                self.retry.pop(cid, None)
        for cid in list(self.processes):
            if cid not in wanted or self.processes[cid][2] != wanted[cid]["revision"]:
                self.stop(cid)
        for row in rows:
            cid, revision = int(row["id"]), int(row["revision"])
            if not row["enabled"]:
                emit(cid, revision, "stopped", "", {})
                continue
            out = self.root / f"{cid}_{revision}"
            has_backup = bool(row["config"].get("backup"))
            index = self.source_index(cid, revision)
            if index and not has_backup:
                self.source_state[cid] = (revision, 0, 0)
                index = 0
            role = "backup" if index else "primary"
            entry = self.processes.get(cid)
            if entry:
                process, log, _, started = entry
                try:
                    age = time.time() - (out / "index.m3u8").stat().st_mtime
                except OSError:
                    age = None
                if process.poll() is None and (age is None or age <= 35) and (
                        age is not None or time.monotonic() - started < 60):
                    healthy, info = self.telemetry(cid, revision, out) if age is not None else (True, {})
                    if healthy:
                        if age is not None and time.monotonic() - started >= 60:
                            self.source_state[cid] = (revision, index, 0)
                        info = dict(info, source_role=role)
                        emit(cid, revision, "live" if age is not None else "starting", "", info)
                        continue
                self.stop(cid)
                self.failed(cid, revision, has_backup)
                emit(cid, revision, "error", "FFmpeg durdu veya HLS güncellenmiyor. Sunucudaki TV günlüğünü kontrol edin.", {})
                continue
            if time.monotonic() < self.retry.get(cid, 0):
                continue
            try:
                out.mkdir(parents=True, exist_ok=True)
                for path in out.iterdir():
                    if re.fullmatch(r"seg_\d+\.ts(?:\.tmp)?|index\.m3u8(?:\.tmp)?", path.name):
                        path.unlink(missing_ok=True)
                config = self.root / f"{cid}_{revision}.json"
                data = dict(row["config"], output=str(out))
                if index:
                    data["source"] = data["backup"]
                data.pop("backup", None)
                fd = os.open(config, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    json.dump(data, handle)
                log = (self.root / f"{cid}_{revision}.log").open("wb", buffering=0)
                try:
                    process = subprocess.Popen([sys.executable, self.worker, str(config)],
                        stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                        start_new_session=True)
                except Exception:
                    log.close()
                    raise
                self.processes[cid] = (process, log, revision, time.monotonic())
                emit(cid, revision, "starting", "", {})
            except (OSError, ValueError):
                self.failed(cid, revision, has_backup)
                emit(cid, revision, "error", "TV yayını başlatılamadı.", {})


if __name__ == "__main__":
    with open(sys.argv[1], encoding="utf-8") as handle:
        args = command(json.load(handle))
    os.execvp(args[0], args)

