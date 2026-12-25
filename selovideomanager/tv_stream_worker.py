"""Standalone TV HLS worker, also distributed to authenticated balance agents."""
import json
import os
import re
import sys
import re
import signal
import shutil
import subprocess
import time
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


class Supervisor:
    """Manage one isolated FFmpeg process per assigned channel."""
    def __init__(self, root, worker):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.root.chmod(0o700)
        self.worker = str(worker)
        self.processes = {}
        self.retry = {}

    def stop(self, cid):
        entry = self.processes.pop(cid, None)
        if not entry:
            return
        process, log, _revision, _started = entry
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
        wanted = {int(r["id"]): r for r in rows if r["enabled"]}
        for cid in list(self.processes):
            if cid not in wanted or self.processes[cid][2] != wanted[cid]["revision"]:
                self.stop(cid)
        for row in rows:
            cid, revision = int(row["id"]), int(row["revision"])
            if not row["enabled"]:
                report(cid, revision, "stopped", "")
                continue
            out = self.root / f"{cid}_{revision}"
            entry = self.processes.get(cid)
            if entry:
                process, log, _, started = entry
                try:
                    age = time.time() - (out / "index.m3u8").stat().st_mtime
                except OSError:
                    age = None
                if process.poll() is None and (age is None or age <= 35) and (
                        age is not None or time.monotonic() - started < 60):
                    report(cid, revision, "live" if age is not None else "starting", "")
                    continue
                self.stop(cid)
                self.retry[cid] = time.monotonic() + 15
                report(cid, revision, "error", "FFmpeg durdu veya HLS güncellenmiyor. Sunucudaki TV günlüğünü kontrol edin.")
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
                report(cid, revision, "starting", "")
            except (OSError, ValueError):
                self.retry[cid] = time.monotonic() + 30
                report(cid, revision, "error", "TV yayını başlatılamadı.")


if __name__ == "__main__":
    with open(sys.argv[1], encoding="utf-8") as handle:
        args = command(json.load(handle))
    os.execvp(args[0], args)
