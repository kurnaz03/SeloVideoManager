#!/usr/bin/env python3
"""Outbound-only worker agent for SeloVideoManager balance nodes."""

import csv
import email.message
import base64
import hashlib
import hmac
import tarfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import tempfile
import json
import math
import os
import platform
import signal
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path
from http.client import IncompleteRead
from urllib.error import HTTPError, URLError
import urllib.request
import ipaddress
from urllib.parse import urlsplit, unquote
from urllib.request import Request, urlopen

AGENT_SOFTWARE_VERSION = 28

CONFIG_PATH = Path(os.environ.get("SELO_AGENT_CONFIG", "/etc/selovideomanager-agent.env"))
DATA_DIR = Path(os.environ.get("SELO_AGENT_DATA", "/var/lib/selovideomanager-agent"))
CHUNK_SIZE = 8 * 1024 * 1024
INPUT_CHUNK_SIZE = 32 * 1024 * 1024
MAX_REMOTE_FILE_BYTES = 100 * 1024 * 1024 * 1024
PROGRESS_RE = re.compile(r"\[download\]\s+([0-9.]+)%")
SPEED_RE = re.compile(r"\bat\s+([0-9.]+\s*[KMGTP]?i?B/s)\s+ETA\s+([0-9:]+)", re.I)
def youtube_format(quality):
    if quality == "best":
        return "bv+ba/b"
    if quality not in {"1080", "720", "480"}:
        raise ValueError("Video kalite seçimini kontrol edin.")
    return (f"bv[height={quality}][ext=mp4]+ba[ext=m4a]/"
            f"bv[height={quality}]+ba/b[height={quality}]")


def verify_youtube_quality(path, quality):
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
             "stream=width,height", "-of", "json", str(path)],
            capture_output=True, text=True, timeout=30, check=True,
        )
        streams = json.loads(result.stdout).get("streams", [])
        height = int(streams[0]["height"]) if streams else 0
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        raise ValueError("İndirilen videonun çözünürlüğü doğrulanamadı. FFprobe kurulumunu kontrol edin.") from None
    if height <= 0 or (quality != "best" and height != int(quality)):
        raise ValueError(f"Seçilen {quality}p kalite elde edilemedi (indirilen: {height}p). "
                         "Videonun bu kalitede mevcut olduğunu kontrol edin.")
ACTIVE = {"job_id": None, "lock": threading.Lock()}
GPU_CHECK = {"lock": threading.Lock(), "key": None, "checked_at": 0, "running": False, "result": None}


def load_config():
    values = {}
    for line in CONFIG_PATH.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip()
    panel_url = values.get("PANEL_URL", "").rstrip("/")
    token = values.get("AGENT_TOKEN", "")
    if not panel_url.startswith("https://") or not token:
        raise RuntimeError("HTTPS panel adresi veya ajan anahtarı yapılandırılmamış.")
    return panel_url, token


class PanelConnectionError(RuntimeError):
    """A temporary connection failure that may be retried."""


def _retry_transfer(operation, attempts=4):
    for attempt in range(attempts):
        try:
            return operation()
        except (PanelConnectionError, OSError, IncompleteRead) as error:
            if attempt == attempts - 1:
                raise PanelConnectionError(f"Bağlantı {attempts} denemeden sonra başarısız: {error}") from error
            time.sleep(min(2 ** attempt, 8))


class TranscodeProgressReporter:
    """Keep panel requests off the FFmpeg output-reading thread."""
    def __init__(self, job_id):
        self.job_id = job_id
        self.lock = threading.Lock()
        self.wake = threading.Event()
        self.stopped = False
        self.pending = None
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def report(self, payload):
        with self.lock:
            if not self.stopped:
                self.pending = payload
                self.wake.set()

    def _run(self):
        while True:
            self.wake.wait()
            with self.lock:
                if self.stopped:
                    return
                progress = self.pending
                self.pending = None
                self.wake.clear()
            if progress is not None:
                try:
                    api_request(f"/transcodes/api/agent/transcodes/{self.job_id}/progress",
                                payload=progress, timeout=3)
                except RuntimeError:
                    pass

    def close(self):
        with self.lock:
            self.stopped = True
            self.wake.set()
        self.thread.join(timeout=4)


def api_request(path, payload=None, data=None, method=None, content_type="application/json", headers=None, timeout=30):
    panel_url, token = load_config()
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else data
    request_headers = {
        "Accept": "application/json",
        "Authorization": f"Bearer {token}",
        "User-Agent": "SeloVideoManager-BalanceAgent/1",
    }
    if body is not None:
        request_headers["Content-Type"] = content_type
    if headers:
        request_headers.update(headers)
    request = Request(panel_url + path, data=body, headers=request_headers, method=method)
    try:
        with urlopen(request, timeout=timeout) as response:
            raw = response.read(2 * 1024 * 1024)
        return json.loads(raw.decode("utf-8")) if raw else {}
    except HTTPError as error:
        detail = error.read(2048).decode("utf-8", errors="replace")
        if error.code in {408, 429, 502, 503, 504}:
            raise PanelConnectionError(f"Panel geçici HTTP {error.code} hatası.") from error
        raise RuntimeError(f"Panel isteği reddedildi ({error.code}): {detail[:500]}") from error
    except (OSError, URLError, TimeoutError, json.JSONDecodeError) as error:
        raise PanelConnectionError(f"Panel bağlantısı başarısız: {str(error)[:300]}") from error


def _memory_metrics():
    values = {}
    try:
        for line in Path("/proc/meminfo").read_text(encoding="ascii").splitlines():
            key, raw = line.split(":", 1)
            values[key] = int(raw.strip().split()[0])
    except (OSError, ValueError, IndexError):
        return None, None
    total, available = values.get("MemTotal", 0), values.get("MemAvailable", 0)
    if not total:
        return None, None
    return round(total / 1024 / 1024, 1), round((total - available) * 100 / total)



def _network_interface_counters():
    virtual_prefixes = ("lo", "veth", "docker", "br-", "virbr", "tun", "tap", "wg")
    try:
        lines = Path("/proc/net/dev").read_text(encoding="ascii").splitlines()[2:]
    except OSError:
        return None
    physical = []
    fallback = []
    for line in lines:
        if ":" not in line:
            continue
        name, raw = line.split(":", 1)
        name = name.strip()
        try:
            values = [int(value) for value in raw.split()]
            received, sent = values[0], values[8]
        except (ValueError, IndexError):
            continue
        if name != "lo":
            fallback.append((received, sent))
        if name and not name.startswith(virtual_prefixes):
            physical.append((received, sent))
    selected = physical or fallback
    if not selected:
        return None
    return sum(item[0] for item in selected), sum(item[1] for item in selected)


def _network_io_metrics(sample_seconds=0.25):
    before = _network_interface_counters()
    if before is None:
        return None, None
    started = time.monotonic()
    time.sleep(sample_seconds)
    after = _network_interface_counters()
    elapsed = time.monotonic() - started
    if after is None or elapsed <= 0 or after[0] < before[0] or after[1] < before[1]:
        return None, None
    return (
        round((after[0] - before[0]) * 8 / elapsed / 1_000_000, 2),
        round((after[1] - before[1]) * 8 / elapsed / 1_000_000, 2),
    )


def _parse_gpu_devices(lines):
    devices = []
    for line in lines.splitlines():
        if not re.search(r"VGA compatible controller|3D controller|Display controller", line, re.I):
            continue
        vendor = next((name for pattern, name in (
            (r"NVIDIA|\[10de:", "NVIDIA"),
            (r"\bAMD\b|\bATI\b|\[1002:", "AMD"),
            (r"Intel|\[8086:", "Intel"),
        ) if re.search(pattern, line, re.I)), None)
        if vendor:
            devices.append((vendor, line.partition(": ")[2].strip() or vendor))
    return devices


def _verify_gpu_encoders(devices, nvidia, render_devices):
    """Check a single frame on each detected GPU using the agent's permissions."""
    expected = {vendor: sum(item[0] == vendor for item in devices)
                for vendor in ("NVIDIA", "AMD", "Intel")}

    def encode(args):
        try:
            result = subprocess.run(
                ["ffmpeg", "-hide_banner", "-loglevel", "error", *args],
                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
                errors="replace", timeout=15, check=False,
            )
        except subprocess.TimeoutExpired as error:
            stderr = error.stderr or ""
            if isinstance(stderr, bytes):
                stderr = stderr.decode("utf-8", "replace")
            return False, ("FFmpeg zaman aşımı.\n" + stderr)[-4000:]
        except OSError as error:
            return False, f"FFmpeg başlatılamadı: {error}"[:4000]
        if result.returncode:
            detail = (result.stderr or "").strip()
            detail = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", detail)
            return False, f"FFmpeg çıkış kodu: {result.returncode}\n{detail[-3900:] or 'Hata çıktısı yok.'}"
        return True, ""

    source = ["-f", "lavfi", "-i", "color=c=black:s=128x128:r=1", "-frames:v", "1"]
    if len(nvidia) < expected["NVIDIA"]:
        return False, "NVIDIA sürücüsü hazır değil"
    for index, _name, _driver in nvidia:
        ok, detail = encode([*source, "-c:v", "h264_nvenc", "-gpu", index, "-f", "null", "-"])
        if not ok:
            return False, f"NVENC testi başarısız (GPU {index})\n{detail}"
    for vendor in ("AMD", "Intel"):
        paths = [path for kind, path in render_devices if kind == vendor]
        if len(paths) < expected[vendor]:
            return False, vendor + " render aygıtı yok"
        for path in paths:
            ok, detail = encode(["-vaapi_device", path, *source, "-vf", "format=nv12,hwupload",
                                 "-c:v", "h264_vaapi", "-f", "null", "-"])
            if not ok:
                return False, f"{vendor} VA-API testi başarısız ({path})\n{detail}"
    tested = (["NVENC"] if nvidia else []) + (["VA-API"] if expected["AMD"] or expected["Intel"] else [])
    return True, " / ".join(tested) + " testi başarılı"


def _gpu_metrics():
    try:
        pci = subprocess.run(["lspci", "-nn"], capture_output=True, text=True,
                             timeout=5, check=True).stdout
    except (OSError, subprocess.SubprocessError):
        return "", "PCI bilgisi alınamadı", "unknown", ""
    devices = _parse_gpu_devices(pci)
    if not devices:
        return "", "", "none", ""
    nvidia = []
    if any(vendor == "NVIDIA" for vendor, _ in devices):
        try:
            output = subprocess.run(
                ["nvidia-smi", "--query-gpu=index,name,driver_version", "--format=csv,noheader,nounits"],
                capture_output=True, text=True, timeout=5, check=True,
            ).stdout
            nvidia = [tuple(part.strip() for part in row) for row in csv.reader(output.splitlines())
                      if len(row) == 3]
        except (OSError, subprocess.SubprocessError):
            pass
    render_devices = []
    for node in sorted(Path("/sys/class/drm").glob("renderD*")):
        try:
            vendor = {"0x1002": "AMD", "0x8086": "Intel"}.get(
                (node / "device/vendor").read_text(encoding="ascii").strip())
            if vendor:
                render_devices.append((vendor, "/dev/dri/" + node.name))
        except OSError:
            pass
    name = " / ".join(item[1] for item in sorted(devices, key=lambda item: item[0] != "NVIDIA"))[:160]
    if any(vendor == "NVIDIA" for vendor, _ in devices) and not nvidia:
        try:
            state = (DATA_DIR / "gpu-driver-state").read_text(encoding="utf-8")
        except OSError:
            state = ""
        if "install_failed" in state:
            return name, "Sürücü kurulumu başarısız", "install_failed", ""
        if "installed_reboot_recommended" in state:
            return name, "Yeniden başlatma gerekli", "reboot_required", ""
        return name, "NVIDIA sürücüsü bekleniyor", "detected_driver_pending", ""

    key = (tuple(devices), tuple(nvidia), tuple(render_devices))
    with ACTIVE["lock"]:
        busy = bool(ACTIVE["job_id"])
    with GPU_CHECK["lock"]:
        if GPU_CHECK["key"] == key and GPU_CHECK["result"] is not None:
            ok, detail = GPU_CHECK["result"]
            if time.monotonic() - GPU_CHECK["checked_at"] < 600 or busy:
                version = nvidia[0][2] + " · " if nvidia else ""
                return name, (version + detail.split("\n", 1)[0])[:40], "ready" if ok else "test_failed", "" if ok else detail[:4000]
        if not GPU_CHECK["running"] and not busy:
            GPU_CHECK.update(key=key, result=None, running=True)

            def check():
                try:
                    result = _verify_gpu_encoders(devices, nvidia, render_devices)
                except Exception as error:
                    result = False, f"GPU testi tamamlanamadı: {error}"[:4000]
                with GPU_CHECK["lock"]:
                    GPU_CHECK.update(result=result, checked_at=time.monotonic(), running=False)

            threading.Thread(target=check, name="selo-gpu-check", daemon=True).start()
    return name, "GPU kodlama testi bekleniyor", "testing", ""


_gpu_metrics_cached = None
_gpu_metrics_cached_at = 0


def _cached_gpu_metrics():
    global _gpu_metrics_cached, _gpu_metrics_cached_at
    now = time.monotonic()
    if _gpu_metrics_cached is None or now - _gpu_metrics_cached_at >= 60:
        _gpu_metrics_cached = _gpu_metrics()
        _gpu_metrics_cached_at = now
    return _gpu_metrics_cached


def collect_metrics():
    try:
        load_1m = os.getloadavg()[0]
    except (AttributeError, OSError):
        load_1m = None
    cores = os.cpu_count() or 1
    ram_total, ram_percent = _memory_metrics()
    try:
        disk = shutil.disk_usage(DATA_DIR)
        disk_total = round(disk.total / 1024**3, 1)
        disk_free = round(disk.free / 1024**3, 1)
    except OSError:
        disk_total = disk_free = None
    gpu_name, gpu_driver, gpu_status, gpu_test_detail = _cached_gpu_metrics()
    network_rx_mbps, network_tx_mbps = _network_io_metrics()
    with ACTIVE["lock"]:
        active_jobs = 1 if ACTIVE["job_id"] else 0
        active_job_id = ACTIVE["job_id"]
    return {
        "hostname": socket.gethostname()[:120],
        "platform": platform.platform()[:200],
        "agent_version": str(AGENT_SOFTWARE_VERSION),
        "cpu_cores": cores,
        "load_1m": round(load_1m, 2) if load_1m is not None else None,
        "ram_total_gib": ram_total,
        "ram_used_percent": ram_percent,
        "disk_total_gib": disk_total,
        "disk_free_gib": disk_free,
        "ffmpeg_available": bool(shutil.which("ffmpeg")),
        "gpu_name": gpu_name,
        "gpu_driver": gpu_driver,
        "gpu_status": gpu_status,
        "gpu_test_detail": gpu_test_detail,
        "network_rx_mbps": network_rx_mbps,
        "network_tx_mbps": network_tx_mbps,
        "active_jobs": active_jobs,
        "active_job_id": active_job_id,
    }


def heartbeat_loop():
    while True:
        try:
            api_request("/api/balance/agent/heartbeat", payload=collect_metrics(), timeout=12)
        except Exception as error:
            print(f"Heartbeat failed: {error}", file=sys.stderr, flush=True)
        time.sleep(5)


def _eta_seconds(value):
    try:
        parts = [int(part) for part in value.split(":")]
    except (AttributeError, ValueError):
        return None
    if len(parts) == 2:
        return parts[0] * 60 + parts[1]
    if len(parts) == 3:
        return parts[0] * 3600 + parts[1] * 60 + parts[2]
    return None


class AgentCancelled(Exception):
    pass


def _monitor_control(job_id, process, stop_event, state):
    paused = False
    while not stop_event.wait(2):
        try:
            control = api_request(f"/api/balance/agent/jobs/{job_id}/control", timeout=10)
        except Exception:
            continue
        if not control.get("active") or control.get("cancel_requested") or control.get("status") in {"cancelling", "cancelled", "reassigned"}:
            state["cancelled"] = True
            if process.poll() is None:
                try:
                    if paused:
                        os.killpg(process.pid, signal.SIGCONT)
                    os.killpg(process.pid, signal.SIGTERM)
                    process.wait(timeout=5)
                except Exception:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except OSError:
                        pass
            return
        should_pause = control.get("pause_requested") or control.get("status") == "paused"
        if should_pause and not paused and process.poll() is None:
            try:
                os.killpg(process.pid, signal.SIGSTOP)
                paused = True
            except OSError:
                pass
        elif not should_pause and paused and process.poll() is None:
            try:
                os.killpg(process.pid, signal.SIGCONT)
                paused = False
            except OSError:
                pass


def _wait_for_upload_control(job_id):
    while True:
        control = api_request(f"/api/balance/agent/jobs/{job_id}/control", timeout=10)
        if not control.get("active") or control.get("cancel_requested") or control.get("status") in {"cancelling", "cancelled", "reassigned"}:
            raise AgentCancelled("İndirme kullanıcı tarafından iptal edildi.")
        if control.get("pause_requested") or control.get("status") == "paused":
            time.sleep(2)
            continue
        return



def _validate_public_url(value):
    if not isinstance(value, str) or not 1 <= len(value) <= 4096:
        raise ValueError("Doğrudan video adresi geçersiz.")
    try:
        parsed = urlsplit(value.strip())
        if (
            parsed.scheme not in {"http", "https"} or not parsed.hostname
            or parsed.username is not None or parsed.password is not None
            or (parsed.port is not None and not 1 <= parsed.port <= 65535)
        ):
            raise ValueError("Doğrudan video adresi geçersiz.")
        addresses = {
            item[4][0] for item in socket.getaddrinfo(
                parsed.hostname, None, type=socket.SOCK_STREAM
            )
        }
        if not addresses or any(
            not ipaddress.ip_address(address.split("%", 1)[0]).is_global
            for address in addresses
        ):
            raise ValueError("Yerel veya özel ağ adreslerine indirme yapılamaz.")
    except (OSError, ValueError) as error:
        if isinstance(error, ValueError):
            raise
        raise ValueError("İndirme adresinin sunucu tarafından çözümlenemedi.") from error


class _PublicRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, new_url):
        _validate_public_url(new_url)
        return super().redirect_request(request, response, code, message, headers, new_url)


def _safe_component(value):
    value = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", str(value or ""))
    value = value.strip(" .")[:120]
    return value or "video"


def _download_direct(job, job_dir):
    _validate_public_url(job["url"])
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}), _PublicRedirectHandler()
    )
    request = urllib.request.Request(
        job["url"], headers={"User-Agent": "SeloVideoManager-BalanceAgent/1"}
    )
    temporary = None
    try:
        with opener.open(request, timeout=30) as response:
            content_type = response.headers.get_content_type().lower()
            disposition = response.headers.get("Content-Disposition", "")
            message = email.message.Message()
            message["content-disposition"] = disposition
            filename = message.get_filename() or Path(unquote(urlsplit(response.geturl()).path)).name
            filename = _safe_component(filename)
            extension = Path(filename).suffix.lower()
            type_extensions = {
                "video/mp4": ".mp4", "video/x-matroska": ".mkv",
                "video/webm": ".webm", "video/quicktime": ".mov",
                "video/x-msvideo": ".avi", "video/mp2t": ".ts",
                "video/mpeg": ".mpeg", "video/x-ms-wmv": ".wmv",
                "video/x-m4v": ".m4v",
            }
            if extension not in {".mp4", ".mkv", ".webm", ".mov", ".avi", ".ts", ".mpeg", ".mpg", ".wmv", ".m4v"}:
                extension = type_extensions.get(content_type, "")
            if not extension:
                raise ValueError("Bağlantı desteklenen bir video dosyası döndürmedi.")
            stem = Path(filename).stem or "video"
            destination = job_dir / f"{stem} [job{int(job['id'])}]{extension}"
            temporary = destination.with_name("." + destination.name + ".part")
            try:
                total = int(response.headers.get("Content-Length", "0"))
            except (TypeError, ValueError):
                total = 0
            downloaded = 0
            started = time.monotonic()
            last_report = started
            last_control = 0.0
            with temporary.open("wb") as output:
                while True:
                    now = time.monotonic()
                    if now - last_control >= 2:
                        _wait_for_upload_control(int(job["id"]))
                        last_control = time.monotonic()
                    chunk = response.read(1024 * 1024)
                    if not chunk:
                        break
                    downloaded += len(chunk)
                    if downloaded > MAX_REMOTE_FILE_BYTES:
                        raise ValueError("İndirilen dosya 100 GiB sınırını aştı.")
                    output.write(chunk)
                    now = time.monotonic()
                    if now - last_report >= 1:
                        progress = min(89.0, downloaded * 89 / total) if total else 0
                        elapsed = max(now - started, 0.001)
                        speed = downloaded / elapsed
                        if speed >= 1024**2:
                            speed_text = f"{speed / 1024**2:.1f} MiB/s"
                        elif speed >= 1024:
                            speed_text = f"{speed / 1024:.1f} KiB/s"
                        else:
                            speed_text = f"{speed:.1f} B/s"
                        try:
                            api_request(
                                f"/api/balance/agent/jobs/{int(job['id'])}/progress",
                                payload={"progress": progress, "speed": speed_text, "eta_seconds": None},
                                timeout=10,
                            )
                        except Exception:
                            pass
                        last_report = now
            if downloaded == 0 or (total and downloaded != total):
                raise ValueError("İndirilen video boş veya eksik.")
            temporary.replace(destination)
            return destination
    except Exception:
        if temporary:
            temporary.unlink(missing_ok=True)
        raise



def _download_torrent_bundle(job, job_dir):
    """Fetch selected videos without keeping a seeding session."""
    import zipfile

    try:
        import libtorrent as lt
    except ImportError:
        # Debian's python3-libtorrent is installed for the system interpreter.
        sys.path.append("/usr/lib/python3/dist-packages")
        try:
            import libtorrent as lt
        except ImportError:
            raise RuntimeError("Balance ajanında python3-libtorrent eksik. Ajan kurulumunu güncelleyin.") from None

    job_id = int(job["id"])
    url = job["url"]
    params = lt.add_torrent_params()
    metadata = job.get("torrent_metadata_b64")
    if metadata:
        raw = base64.b64decode(metadata, validate=True)
        if len(raw) > 8 * 1024 * 1024:
            raise ValueError("Torrent metadata sınırı aşıldı.")
        params.ti = lt.torrent_info(lt.bdecode(raw))
    elif url.startswith("magnet:?"):
        params = lt.parse_magnet_uri(url)
    else:
        _validate_public_url(url)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _PublicRedirectHandler())
        with opener.open(url, timeout=30) as response:
            raw = response.read(8 * 1024 * 1024 + 1)
        if len(raw) > 8 * 1024 * 1024:
            raise ValueError("Torrent metadata sınırı aşıldı.")
        params.ti = lt.torrent_info(lt.bdecode(raw))

    def check_tracker(value):
        parsed = urlsplit(value)
        if parsed.scheme not in {"http", "https", "udp"} or not parsed.hostname:
            raise ValueError("Torrent takipçi adresi geçersiz.")
        # Validate DNS for UDP trackers as well.
        addresses = socket.getaddrinfo(parsed.hostname, None, type=socket.SOCK_STREAM)
        if not addresses or any(not ipaddress.ip_address(a[4][0].split("%")[0]).is_global for a in addresses):
            raise ValueError("Özel ağ torrent takipçilerine izin verilmiyor.")

    for tracker in params.trackers:
        check_tracker(tracker)
    if params.ti:
        for tracker in params.ti.trackers():
            check_tracker(tracker.url)
    # Do not use web seeds from untrusted metadata.
    if params.ti:
        params.ti = lt.torrent_info(params.ti)
    params.url_seeds = []
    params.http_seeds = []
    stage = job_dir / "torrent-data"
    stage.mkdir(exist_ok=True)
    params.save_path = str(stage.resolve())
    params.flags &= ~lt.torrent_flags.auto_managed
    params.flags &= ~lt.torrent_flags.paused
    params.flags &= ~lt.torrent_flags.default_dont_download
    extensions = {".mp4", ".mkv", ".webm", ".mov", ".avi", ".ts", ".mpeg", ".mpg", ".wmv", ".m4v"}

    def select_files(info):
        files = info.files()
        selected_files = []
        priorities = [0] * files.num_files()
        for index in range(files.num_files()):
            rel = Path(files.file_path(index))
            if rel.suffix.lower() not in extensions:
                continue
            if re.search(r"(?i)(?:^|[ /_.-])(?:sample|trailer|fragman)(?:[ /_.-]|$)", rel.as_posix()):
                continue
            path = (stage / rel).resolve()
            size = files.file_size(index)
            if rel.is_absolute() or ".." in rel.parts or not path.is_relative_to(stage.resolve()) or size <= 0:
                raise ValueError("Güvensiz torrent dosya yolu.")
            selected_files.append((path, size))
            priorities[index] = 4
        if not selected_files or len(selected_files) > 200:
            raise ValueError("Torrentte uygun video yok veya 200 video sınırı aşıldı.")
        if len(selected_files) > 1 and job.get("target_type") != "series":
            raise ValueError("Çoklu video için dizi ve sezon seçin.")
        if sum(size for _, size in selected_files) > MAX_REMOTE_FILE_BYTES - 1024 * 1024:
            raise ValueError("Torrent toplam boyutu aktarım sınırını aşıyor.")
        return selected_files, priorities

    selected = None
    if params.ti is not None:
        selected, priorities = select_files(params.ti)
        params.file_priorities = priorities
        params.flags &= ~lt.torrent_flags.upload_mode
    else:
        params.flags |= lt.torrent_flags.upload_mode
    session = lt.session({
        "listen_interfaces": "0.0.0.0:0,[::]:0",
        "enable_upnp": False, "enable_natpmp": False, "enable_lsd": False,
        "choking_algorithm": 0, "unchoke_slots_limit": 0,
        "num_optimistic_unchoke_slots": 0,
        "alert_mask": int(lt.alert.category_t.tracker_notification),
    })
    filt = lt.ip_filter()
    for first, last in (
        ("0.0.0.0", "0.255.255.255"), ("10.0.0.0", "10.255.255.255"),
        ("127.0.0.0", "127.255.255.255"), ("169.254.0.0", "169.254.255.255"),
        ("172.16.0.0", "172.31.255.255"), ("192.168.0.0", "192.168.255.255"),
        ("::", "::1"), ("fc00::", "fdff:ffff:ffff:ffff:ffff:ffff:ffff:ffff"),
        ("fe80::", "febf:ffff:ffff:ffff:ffff:ffff:ffff:ffff"),
    ):
        filt.add_rule(first, last, 1)
    session.set_ip_filter(filt)
    handle = None
    tracker_peers = None
    tracker_error = ""
    started = time.monotonic()
    last_report = last_control = 0.0
    paused = False
    try:
        handle = session.add_torrent(params)
        while True:
            now = time.monotonic()
            if now - last_control >= 2:
                control = api_request(f"/api/balance/agent/jobs/{job_id}/control", timeout=10)
                if not control.get("active") or control.get("cancel_requested") or control.get("status") in {"cancelling", "cancelled", "reassigned"}:
                    raise AgentCancelled("İndirme kullanıcı tarafından iptal edildi.")
                want_pause = bool(control.get("pause_requested") or control.get("status") == "paused")
                if want_pause != paused:
                    handle.pause() if want_pause else handle.resume()
                    paused = want_pause
                last_control = time.monotonic()
            if paused:
                time.sleep(.3)
                continue
            status = handle.status()
            if status.errc.value():
                raise RuntimeError("Torrent hatası: " + status.errc.message())
            # Fail closed if a peer receives payload despite the configured choker.
            if status.total_payload_upload:
                raise RuntimeError("Torrent paylaşımı algılandı; indirme güvenlik için durduruldu.")
            for alert in session.pop_alerts():
                if isinstance(alert, lt.tracker_reply_alert):
                    tracker_peers = alert.num_peers
                    tracker_error = ""
                elif isinstance(alert, lt.tracker_error_alert):
                    tracker_error = (f"HTTP {alert.status_code}" if alert.status_code > 0
                                     else f"kod {alert.error.value()}")
            if selected is None and status.has_metadata:
                selected, priorities = select_files(handle.torrent_file())
                handle.prioritize_files(priorities)
                handle.set_upload_mode(False)
                continue
            if selected and status.is_finished and status.total_wanted > 0:
                break
            if selected is None and now - started > 600:
                raise RuntimeError("Torrent metadata alınamadı. Seed ve takipçileri kontrol edin.")
            if now - last_report >= 2:
                api_request(f"/api/balance/agent/jobs/{job_id}/progress", payload={
                    "progress": min(89.9, status.progress * 89),
                    "speed": (f"{status.download_rate / 1024**2:.2f} MiB/s · Eş: {status.num_peers} · "
                              + (f"Tracker: {tracker_error}" if tracker_error else
                                 f"Tracker eş: {tracker_peers}" if tracker_peers is not None else
                                 "Metadata bekleniyor" if selected is None else "Tracker bekleniyor"))[:80],
                    "eta_seconds": None,
                }, timeout=10)
                last_report = now
            time.sleep(.3)
    finally:
        session.pause()
        if handle is not None:
            session.remove_torrent(handle)
        session = None

    # Store only selected videos in an uncompressed bundle. Closing the session
    # releases peers before transferring to the panel.
    bundle = job_dir / "torrent-bundle.zip"
    used = set()
    with zipfile.ZipFile(bundle, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as archive:
        for path, size in selected:
            if not path.is_file() or path.is_symlink() or path.stat().st_size != size:
                raise RuntimeError("Torrent video dosyası eksik.")
            name = _safe_component(path.stem)[:100] + path.suffix.lower()
            if name in used:
                raise ValueError("Torrentte aynı adlı videolar var.")
            used.add(name)
            archive.write(path, name)
    if bundle.stat().st_size > MAX_REMOTE_FILE_BYTES:
        raise ValueError("Torrent paketi aktarım sınırını aşıyor.")
    return bundle


def _download(job, job_dir):
    if job.get("source_type") == "torrent":
        return _download_torrent_bundle(job, job_dir)
    if job.get("source_type") == "direct":
        return _download_direct(job, job_dir)
    quality = job.get("quality", "best")
    format_value = youtube_format(quality)
    job_id = int(job["id"])
    quality_tag = "best" if quality == "best" else f"{quality}p"
    output = str(job_dir / f"%(title).180B [%(id)s] [{quality_tag}] [job{job_id}].%(ext)s")
    command = [
        sys.executable, "-m", "yt_dlp", "--no-playlist", "--newline", "--progress",
        "--format", format_value, "--format-sort", "res,fps,codec:avc:m4a",
        "--merge-output-format", "mp4", "--output", output, "--print", "after_move:filepath",
        "--remote-components", "ejs:github",
    ]
    deno = Path("/opt/selovideomanager-agent/.local/bin/deno")
    if deno.is_file() and os.access(deno, os.X_OK):
        command.extend(["--js-runtimes", f"deno:{deno}"])
    command.append(job["url"])
    process = subprocess.Popen(
        command, cwd=job_dir, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace", bufsize=1,
        start_new_session=True,
    )
    stop_event = threading.Event()
    monitor_state = {"cancelled": False}
    monitor = threading.Thread(
        target=_monitor_control, args=(job_id, process, stop_event, monitor_state),
        name=f"selo-agent-control-{job_id}", daemon=True,
    )
    monitor.start()
    result_path = ""
    last_report = 0.0
    report_lines = []
    assert process.stdout is not None
    for line in process.stdout:
        report_lines.append(line.rstrip()[:500])
        match = PROGRESS_RE.search(line)
        if match and time.monotonic() - last_report >= 1:
            progress = min(99.0, max(0.0, float(match.group(1))))
            speed_eta = SPEED_RE.search(line)
            try:
                api_request(
                    f"/api/balance/agent/jobs/{job_id}/progress",
                    payload={
                        "progress": progress,
                        "speed": speed_eta.group(1).strip() if speed_eta else "",
                        "eta_seconds": _eta_seconds(speed_eta.group(2)) if speed_eta else None,
                    },
                    timeout=10,
                )
            except Exception:
                pass
            last_report = time.monotonic()
        candidate = line.strip()
        if candidate.startswith(str(job_dir) + os.sep) and Path(candidate).is_file():
            result_path = candidate
    code = process.wait()
    stop_event.set()
    monitor.join(timeout=3)
    if monitor_state["cancelled"]:
        raise AgentCancelled("İndirme kullanıcı tarafından iptal edildi.")
    if code != 0 or not result_path or not Path(result_path).is_file():
        safe_lines = [re.sub(r"https?://\S+", "[URL gizlendi]", item) for item in report_lines[-8:]]
        raise RuntimeError("İndirme başarısız oldu. " + " | ".join(safe_lines)[:1200])
    verify_youtube_quality(result_path, quality)
    return Path(result_path)


def _upload(job_id, path):
    total = path.stat().st_size
    if total <= 0:
        raise RuntimeError("İndirilen dosya boş.")
    offset = 0
    with path.open("rb") as source:
        while True:
            _wait_for_upload_control(job_id)
            chunk = source.read(CHUNK_SIZE)
            if not chunk:
                break
            api_request(
                f"/api/balance/agent/jobs/{job_id}/chunks",
                data=chunk,
                method="PUT",
                content_type="application/octet-stream",
                headers={"X-Chunk-Offset": str(offset), "X-Chunk-Total": str(total)},
                timeout=120,
            )
            offset += len(chunk)
            progress = min(99.0, 90 + offset * 9 / total)
            try:
                api_request(
                    f"/api/balance/agent/jobs/{job_id}/progress",
                    payload={"progress": progress, "speed": "Dosya panele aktarılıyor", "eta_seconds": None},
                    timeout=10,
                )
            except Exception:
                pass
    _wait_for_upload_control(job_id)
    api_request(
        f"/api/balance/agent/jobs/{job_id}/finish",
        payload={"size": total, "filename": path.name},
        timeout=120,
    )


def process_job(job):
    job_id = int(job["id"])
    job_dir = DATA_DIR / "jobs" / str(job_id)
    job_dir.mkdir(parents=True, exist_ok=True)
    with ACTIVE["lock"]:
        ACTIVE["job_id"] = job_id
    try:
        path = _download(job, job_dir)
        _upload(job_id, path)
    except AgentCancelled:
        try:
            api_request(f"/api/balance/agent/jobs/{job_id}/cancelled", payload={}, timeout=15)
        except Exception as report_error:
            print(f"Could not report job cancellation: {report_error}", file=sys.stderr, flush=True)
    except Exception as error:
        try:
            api_request(
                f"/api/balance/agent/jobs/{job_id}/fail",
                payload={"error": re.sub(r"https?://\S+", "[URL gizlendi]", str(error))[-8000:]},
                timeout=15,
            )
        except Exception as report_error:
            print(f"Could not report job failure: {report_error}", file=sys.stderr, flush=True)
    finally:
        with ACTIVE["lock"]:
            ACTIVE["job_id"] = None
        shutil.rmtree(job_dir, ignore_errors=True)




def _transcode_control(job_id):
    return _retry_transfer(lambda: api_request(
        f"/transcodes/api/agent/transcodes/{job_id}/control", timeout=10))


def _wait_for_transcode_control(job_id):
    while True:
        control = _transcode_control(job_id)
        if not control.get("active") or control.get("cancel_requested") or control.get("status") in {"cancelled", "reassigned"}:
            raise AgentCancelled("Dönüştürme işi kullanıcı tarafından iptal edildi.")
        if control.get("pause_requested") or control.get("status") == "paused":
            time.sleep(2)
            continue
        return


def _download_transcode_input(job, destination):
    job_id = int(job["id"])
    panel_url, token = load_config()
    temporary = destination.with_name("." + destination.name + ".part")
    offset, total, etag, last_report, last_control = 0, None, None, 0.0, 0.0

    def read_part():
        headers = {"Authorization": f"Bearer {token}",
                   "User-Agent": "SeloVideoManager-BalanceAgent/1",
                   "Range": f"bytes={offset}-{offset + INPUT_CHUNK_SIZE - 1}"}
        if etag:
            headers["If-Range"] = etag
        request = Request(f"{panel_url}/transcodes/api/agent/transcodes/{job_id}/input", headers=headers)
        try:
            with urlopen(request, timeout=60) as response:
                match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", response.headers.get("Content-Range", ""))
                if response.status != 206 or not match:
                    raise ValueError("Panel aralıklı video aktarımını desteklemiyor veya kaynak değişti.")
                first, last, size = map(int, match.groups())
                if first != offset or last < first or size > MAX_REMOTE_FILE_BYTES or last >= size:
                    raise ValueError("Kaynak video aralığı geçersiz.")
                if total is not None and size != total:
                    raise ValueError("Aktarım sırasında kaynak video boyutu değişti.")
                data = response.read(last - first + 1)
                if len(data) != last - first + 1:
                    raise PanelConnectionError("Video parçası eksik alındı.")
                return data, size, response.headers.get("ETag")
        except HTTPError as error:
            if error.code in {408, 429, 502, 503, 504}:
                raise PanelConnectionError(f"Video aktarımı HTTP {error.code}.") from error
            raise ValueError(f"Video aktarımı HTTP {error.code} ile reddedildi.") from error

    try:
        with temporary.open("wb") as output:
            while total is None or offset < total:
                if time.monotonic() - last_control >= 10 or offset == 0:
                    _wait_for_transcode_control(job_id)
                    last_control = time.monotonic()
                data, size, received_etag = _retry_transfer(read_part)
                if etag and received_etag != etag:
                    raise ValueError("Aktarım sırasında kaynak video değişti.")
                total, etag = size, received_etag
                output.write(data)
                offset += len(data)
                if time.monotonic() - last_report >= 5:
                    try:
                        api_request(f"/transcodes/api/agent/transcodes/{job_id}/progress",
                                    payload={"progress": min(10, offset * 10 / total)}, timeout=5)
                    except RuntimeError:
                        pass
                    last_report = time.monotonic()
        if not total or offset != total:
            raise RuntimeError("Panelden alınan kaynak video boş veya eksik.")
        temporary.replace(destination)
        return destination
    except Exception:
        temporary.unlink(missing_ok=True)
        raise


def _download_transcode_logo(job, destination):
    job_id = int(job["id"])
    panel_url, token = load_config()
    request = Request(
        f"{panel_url}/transcodes/api/agent/transcodes/{job_id}/logo",
        headers={"Authorization": f"Bearer {token}", "User-Agent": "SeloVideoManager-BalanceAgent/1"},
    )
    temporary = destination.with_name("." + destination.name + ".part")
    try:
        with urlopen(request, timeout=30) as response, temporary.open("wb") as output:
            total_header = response.headers.get("Content-Length")
            total = int(total_header) if total_header else 0
            if total > 5 * 1024 * 1024:
                raise ValueError("Kanal logosu 5 MiB sınırını aştı.")
            downloaded = 0
            while True:
                chunk = response.read(64 * 1024)
                if not chunk:
                    break
                downloaded += len(chunk)
                if downloaded > 5 * 1024 * 1024:
                    raise ValueError("Kanal logosu 5 MiB sınırını aştı.")
                output.write(chunk)
        if downloaded <= 0 or (total and downloaded != total):
            raise RuntimeError("Profil logosu panelden eksik indirildi.")
        temporary.replace(destination)
        return destination
    except Exception:
        temporary.unlink(missing_ok=True)
        raise


def _available_ffmpeg_encoders():
    result = subprocess.run(
        ["ffmpeg", "-hide_banner", "-encoders"], capture_output=True,
        text=True, timeout=15, check=True,
    )
    return result.stdout


def _select_transcode_encoder(profile):
    codec = profile.get("video_codec", "h264")
    acceleration = profile.get("acceleration", "auto")
    mapping = {
        "h264": {"cpu": "libx264", "nvidia": "h264_nvenc", "intel": "h264_qsv", "amd": "h264_vaapi"},
        "h265": {"cpu": "libx265", "nvidia": "hevc_nvenc", "intel": "hevc_qsv", "amd": "hevc_vaapi"},
        "av1": {"cpu": "libsvtav1", "nvidia": "av1_nvenc", "intel": "av1_qsv", "amd": "av1_vaapi"},
    }
    encoders = _available_ffmpeg_encoders()
    choices = mapping.get(codec)
    if not choices:
        raise ValueError("Video codec profilde geçersiz.")
    order = ["nvidia", "intel", "amd", "cpu"] if acceleration == "auto" else [acceleration]
    for backend in order:
        encoder = choices.get(backend)
        if backend == "cpu" and codec == "av1":
            encoder = next((name for name in ("libsvtav1", "libaom-av1") if name in encoders), None)
        if not encoder or encoder not in encoders:
            continue
        if backend == "nvidia":
            try:
                subprocess.run(["nvidia-smi", "-L"], stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, timeout=5, check=True)
                if codec == "av1":
                    names = subprocess.run(
                        ["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"],
                        capture_output=True, text=True, timeout=5, check=True,
                    ).stdout.lower()
                    if not any(token in names for token in ("rtx 40", "rtx 50", "l40", "l4", "rtx pro 6000")):
                        continue
            except (OSError, subprocess.SubprocessError):
                continue
        if backend in {"intel", "amd"} and not Path("/dev/dri/renderD128").exists():
            continue
        return backend, encoder
    if acceleration == "auto":
        raise RuntimeError("FFmpeg uygun CPU veya GPU kodlayıcısı bulamadı.")
    raise RuntimeError(f"Seçilen {acceleration} kodlayıcısı sunucuda hazır değil. Otomatik veya CPU seçin.")


def _title_overlay_filter(profile, output):
    title = str(profile.get("overlay_title_text") or "").replace("\r", " ").replace("\n", " ").strip()[:240]
    if not profile.get("overlay_title_enabled") or not title:
        return ""
    overlay_file = Path(str(output) + ".title.txt")
    overlay_file.write_text(title, encoding="utf-8")
    path = str(overlay_file.resolve())
    path = path.replace("\\", "\\\\").replace(":", "\\:").replace("'", "\\'").replace(",", "\\,")
    positions = {
        "top_left": ("24", "24"),
        "top_center": ("(w-text_w)/2", "24"),
        "top_right": ("w-text_w-24", "24"),
        "middle_left": ("24", "(h-text_h)/2"),
        "center": ("(w-text_w)/2", "(h-text_h)/2"),
        "middle_right": ("w-text_w-24", "(h-text_h)/2"),
        "bottom_left": ("24", "h-text_h-24"),
        "bottom_center": ("(w-text_w)/2", "h-text_h-24"),
        "bottom_right": ("w-text_w-24", "h-text_h-24"),
    }
    x, y = positions.get(profile.get("overlay_title_position"), positions["bottom_right"])
    font_size = max(16, min(96, int(profile.get("overlay_title_font_size", 36))))
    def safe_color(value, fallback):
        value = str(value or fallback).lower()
        if len(value) == 7 and value.startswith("#") and all(char in "0123456789abcdef" for char in value[1:]):
            return value
        return fallback
    font_color = safe_color(profile.get("overlay_title_color"), "#ffffff")
    background_color = safe_color(profile.get("overlay_title_background_color"), "#000000")
    opacity = max(0, min(100, int(profile.get("overlay_title_background_opacity", 65)))) / 100
    box = (f"box=1:boxcolor={background_color}@{opacity:.2f}:boxborderw=12"
           if profile.get("overlay_title_background_enabled", 1) else "box=0")
    return (f"drawtext=textfile='{path}':expansion=none:fontcolor={font_color}:"
            f"fontsize={font_size}:x={x}:y={y}:{box}")


def _selected_stream_maps(profile, key, fallback):
    selected = profile.get(key)
    if not isinstance(selected, list):
        return ["-map", f"0:{fallback}"]
    result, seen = [], set()
    for value in selected:
        try:
            index = int(value)
        except (TypeError, ValueError):
            continue
        if index < 0 or index in seen:
            continue
        seen.add(index)
        result.extend(["-map", f"0:{index}"])
    return result


def _aac_layout_options(source, profile):
    """Specify a standard layout only when the source has a channel count but no layout."""
    if profile.get("audio_codec", "aac") != "aac":
        return []
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries",
             "stream=index,channels,channel_layout", "-of", "json", str(source)],
            capture_output=True, text=True, timeout=30, check=True,
        )
        streams = json.loads(result.stdout).get("streams", [])
        selected = profile.get("_selected_audio_streams")
        if isinstance(selected, list):
            by_index = {int(stream["index"]): stream for stream in streams}
            indexes = list(dict.fromkeys(int(index) for index in selected))
            streams = [by_index[index] for index in indexes if index in by_index]
        layouts = {1: "mono", 2: "stereo", 3: "3.0", 4: "4.0", 5: "5.0", 6: "5.1", 7: "6.1", 8: "7.1"}
        options = []
        for output_index, stream in enumerate(streams):
            layout = str(stream.get("channel_layout") or "").strip().lower()
            channels = int(stream.get("channels") or 0)
            if layout in {"", "unknown", "unspecified"} and channels in layouts:
                options += [f"-ch_layout:a:{output_index}", layouts[channels]]
        return options
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError):
        return []


def _transcode_command(source, output, profile):
    backend, encoder = _select_transcode_encoder(profile)
    width, height = int(profile.get("width", 1920)), int(profile.get("height", 1080))
    aspect = profile.get("aspect", "fit")
    if aspect == "crop":
        scale = f"scale={width}:{height}:force_original_aspect_ratio=increase:force_divisible_by=2"
    else:
        scale = f"scale=w='min({width},iw)':h='min({height},ih)':force_original_aspect_ratio=decrease:force_divisible_by=2"
    filters = []
    if profile.get("deinterlace"):
        filters.append("yadif=mode=send_frame")
    if profile.get("fps") not in {None, "", "source"}:
        filters.append(f"fps={int(profile['fps'])}")
    filters.append(scale)
    if aspect == "crop":
        filters.append(f"crop={width}:{height}")
    if backend in {"intel", "amd"}:
        filters.append("format=nv12")
    else:
        filters.append("format=yuv420p")

    audio_maps = _selected_stream_maps(profile, "_selected_audio_streams", "a?")
    logo = str(profile.get("logo_path") or "")
    title_filter = _title_overlay_filter(profile, output)
    command = ["ffmpeg", "-hide_banner", "-nostdin", "-y", "-loglevel", "error"]
    if backend == "intel":
        command += ["-init_hw_device", "qsv=hw:/dev/dri/renderD128", "-filter_hw_device", "hw"]
    elif backend == "amd":
        command += ["-vaapi_device", "/dev/dri/renderD128"]
    command += ["-i", str(source)]
    if logo:
        logo_path = Path(logo)
        if not logo_path.is_file():
            raise FileNotFoundError("Profil logosu denge sunucusuna alınamadı.")
        command += ["-i", str(logo_path)]
        position = profile.get("logo_position", "top_left")
        margin = int(profile.get("logo_margin", 24))
        x = {"top_left": str(margin), "bottom_left": str(margin), "top_right": "W-w-" + str(margin),
             "bottom_right": "W-w-" + str(margin), "center": "(W-w)/2"}.get(position, str(margin))
        y = {"top_left": str(margin), "top_right": str(margin), "bottom_left": "H-h-" + str(margin),
             "bottom_right": "H-h-" + str(margin), "center": "(H-h)/2"}.get(position, str(margin))
        if profile.get("logo_width_px"):
            logo_width = str(max(1, min(3840, int(profile["logo_width_px"]))))
            logo_height = str(max(0, min(2160, int(profile.get("logo_height_px") or 0))) or -1)
        else:
            ratio = max(5, min(50, int(profile.get("logo_width", 18)))) / 100
            logo_width, logo_height = f"main_w*{ratio:.2f}", "-1"
        opacity = max(10, min(100, int(profile.get("logo_opacity", 85)))) / 100
        graph = (
            f"[0:V]{','.join(filters)}[base];"
            f"[1:v]format=rgba,colorchannelmixer=aa={opacity:.2f}[logo0];"
            f"[logo0][base]scale2ref=w={logo_width}:h={logo_height}[logo][base2];"
            f"[base2][logo]overlay=x={x}:y={y}:eof_action=repeat:repeatlast=1:shortest=0"
        )
        if title_filter:
            graph += "," + title_filter
        graph += ",format=nv12,hwupload" if backend == "amd" else ",format=nv12" if backend == "intel" else ",format=yuv420p"
        command += ["-filter_complex", graph + "[vout]", "-map", "[vout]", *audio_maps]
    else:
        if title_filter:
            filters.append(title_filter)
        command += ["-map", "0:V:0", *audio_maps, "-vf", ",".join(filters)]

    command += ["-c:v", encoder]
    speed = profile.get("speed", "balanced")
    quality = max(0, min(51, int(profile.get("quality", 23))))
    if backend == "nvidia":
        command += ["-preset", {"fast": "p2", "balanced": "p4", "quality": "p7"}.get(speed, "p4"),
                    "-rc", "vbr", "-cq", str(quality)]
        command += ["-b:v", f"{int(profile.get('video_kbps') or 0)}k" if int(profile.get("video_kbps") or 0) else "0"]
    elif backend == "intel":
        command += ["-preset", {"fast": "faster", "balanced": "medium", "quality": "slower"}.get(speed, "medium")]
        if int(profile.get("video_kbps") or 0):
            command += ["-b:v", f"{int(profile['video_kbps'])}k"]
        else:
            command += ["-global_quality", str(quality)]
    elif backend == "amd":
        if int(profile.get("video_kbps") or 0):
            command += ["-b:v", f"{int(profile['video_kbps'])}k"]
        else:
            command += ["-qp", str(quality)]
    else:
        command += ["-preset", {"fast": "veryfast", "balanced": "medium", "quality": "slow"}.get(speed, "medium")]
        if int(profile.get("video_kbps") or 0):
            command += ["-b:v", f"{int(profile['video_kbps'])}k"]
        else:
            command += ["-crf", str(quality)]

    audio_codec = profile.get("audio_codec", "aac")
    if audio_codec == "copy":
        command += ["-c:a", "copy"]
    else:
        command += ["-c:a", audio_codec, "-b:a", f"{int(profile.get('audio_kbps', 160))}k"]
        command += _aac_layout_options(source, profile)
    selected_subtitles = profile.get("_selected_subtitle_streams")
    if isinstance(selected_subtitles, list):
        subtitle_maps = _selected_stream_maps(profile, "_selected_subtitle_streams", "s?")
        if subtitle_maps:
            command += [*subtitle_maps, "-c:s", "copy"]
        else:
            command += ["-sn"]
    elif profile.get("subtitle_mode") == "copy":
        command += ["-map", "0:s?", "-c:s", "copy"]
    else:
        command += ["-sn"]
    if profile.get("container", "mp4") == "mp4":
        command += ["-movflags", "+faststart"]
    container = profile.get("container", "mp4")
    muxer = {"mkv": "matroska"}.get(container, container)
    command += ["-progress", "pipe:1", "-nostats", "-stats_period", "1",
                "-f", muxer, str(output)]
    return command


def _monitor_transcode_control(job_id, process, stop_event, state):
    paused = False
    while not stop_event.wait(2):
        try:
            control = _transcode_control(job_id)
        except Exception:
            continue
        if not control.get("active") or control.get("cancel_requested") or control.get("status") in {"cancelled", "reassigned"}:
            state["cancelled"] = True
            if process.poll() is None:
                try:
                    if paused:
                        os.killpg(process.pid, signal.SIGCONT)
                    os.killpg(process.pid, signal.SIGTERM)
                    process.wait(timeout=5)
                except Exception:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except OSError:
                        pass
            return
        should_pause = control.get("pause_requested") or control.get("status") == "paused"
        if should_pause and not paused and process.poll() is None:
            try:
                os.killpg(process.pid, signal.SIGSTOP)
                paused = True
            except OSError:
                pass
        elif not should_pause and paused and process.poll() is None:
            try:
                os.killpg(process.pid, signal.SIGCONT)
                paused = False
            except OSError:
                pass


def _upload_transcode(job_id, path):
    total = path.stat().st_size
    if total <= 0:
        raise RuntimeError("Dönüştürülmüş çıktı boş.")
    offset, last_control, last_report = 0, 0.0, 0.0
    with path.open("rb") as source:
        while True:
            if time.monotonic() - last_control >= 10 or offset == 0:
                _wait_for_transcode_control(job_id)
                last_control = time.monotonic()
            chunk = source.read(CHUNK_SIZE)
            if not chunk:
                break
            _retry_transfer(lambda: api_request(
                f"/transcodes/api/agent/transcodes/{job_id}/chunks",
                data=chunk, method="POST", content_type="application/octet-stream",
                headers={"X-Chunk-Offset": str(offset), "X-Chunk-Total": str(total)},
                timeout=120,
            ))
            offset += len(chunk)
            if time.monotonic() - last_report >= 5:
                try:
                    api_request(
                        f"/transcodes/api/agent/transcodes/{job_id}/progress",
                        payload={"progress": min(99, 90 + offset * 9 / total)},
                        timeout=5,
                    )
                except RuntimeError:
                    pass
                last_report = time.monotonic()
    try:
        api_request(f"/transcodes/api/agent/transcodes/{job_id}/finish",
                    payload={"size": total}, timeout=180)
    except PanelConnectionError:
        # The panel may have completed the finalization after the response timed out.
        control = _transcode_control(job_id)
        if control.get("status") != "completed":
            raise


def _transcode_metric(value, maximum):
    try:
        number = float(str(value).strip().rstrip("x"))
        return number if math.isfinite(number) and 0 <= number <= maximum else None
    except (TypeError, ValueError):
        return None


def process_transcode(job):
    job_id = int(job["id"])
    job_dir = DATA_DIR / "transcodes" / str(job_id)
    job_dir.mkdir(parents=True, exist_ok=True)
    source_name = _safe_component(Path(job.get("source_path") or "source.mp4").name)
    source = job_dir / source_name
    try:
        profile = json.loads(job.get("profile_json") or "{}")
    except (TypeError, ValueError):
        profile = {}
    if not profile:
        defaults = {"1080p-balanced": (1080, 5300, 160), "720p-balanced": (720, 3000, 128), "480p-balanced": (480, 1450, 96)}
        height, video_kbps, audio_kbps = defaults.get(job.get("preset"), defaults["1080p-balanced"])
        profile = {"name": job.get("preset", ""), "width": 1920, "height": height, "video_codec": "h264",
                   "acceleration": "auto", "quality": 23, "video_kbps": video_kbps, "speed": "balanced",
                   "audio_codec": "aac", "audio_kbps": audio_kbps, "container": "mp4", "fps": "source",
                   "aspect": "fit", "deinterlace": 0, "subtitle_mode": "drop", "logo_path": ""}
    output_extension = Path(job.get("output_path") or "result.mp4").suffix or ".mp4"
    staged = job_dir / f"{job_id}.output{output_extension}"
    process = None
    stop_event = threading.Event()
    monitor_state = {"cancelled": False}
    with ACTIVE["lock"]:
        ACTIVE["job_id"] = job_id
    try:
        if profile.get("logo_path"):
            logo_suffix = Path(profile["logo_path"]).suffix.lower()
            if logo_suffix not in {".png", ".jpg", ".jpeg", ".webp"}:
                raise ValueError("Profil logo biçimi desteklenmiyor.")
            profile["logo_path"] = str(_download_transcode_logo(job, job_dir / ("channel-logo" + logo_suffix)))
        _download_transcode_input(job, source)
        command = _transcode_command(source, staged, profile)
        encoder = command[command.index("-c:v") + 1]
        print(f"Transcode {job_id}: encoder={encoder}", file=sys.stderr, flush=True)
        process = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace", bufsize=1,
            start_new_session=True,
        )
        monitor = threading.Thread(
            target=_monitor_transcode_control,
            args=(job_id, process, stop_event, monitor_state),
            name=f"selo-agent-transcode-control-{job_id}", daemon=True,
        )
        monitor.start()
        duration = float(job.get("duration_seconds") or 0)
        last_report, error_lines = 0.0, deque(maxlen=64)
        reporter = TranscodeProgressReporter(job_id)
        reporter.report({"progress": 10, "metrics": {"encoder": encoder}})
        metrics = {}
        assert process.stdout is not None
        try:
            for line in process.stdout:
                key, separator, value = line.strip().partition("=")
                if line.strip() and not (separator and (
                    key in {"frame", "fps", "bitrate", "total_size", "out_time_us", "out_time_ms",
                            "out_time", "dup_frames", "drop_frames", "speed", "progress"} or
                    re.fullmatch(r"stream_\d+_\d+_q", key)
                )):
                    error_lines.append(line.rstrip()[:500])
                if separator and key in {"fps", "speed", "out_time_ms", "total_size"}:
                    metrics[key] = value
                if key == "progress" and duration > 0 and time.monotonic() - last_report >= 5:
                    elapsed = _transcode_metric(metrics.get("out_time_ms"), 10**16)
                    speed = _transcode_metric(metrics.get("speed"), 10000)
                    if elapsed is not None:
                        progress = min(90, 10 + elapsed / 1_000_000 / duration * 80)
                        eta = max(0, (duration - elapsed / 1_000_000) / speed) if speed else None
                        reporter.report({"progress": progress, "metrics": {
                            "encoder": encoder, "fps": _transcode_metric(metrics.get("fps"), 100000),
                            "speed": speed, "eta_seconds": round(eta) if eta is not None else None,
                            "current_size": _transcode_metric(metrics.get("total_size"), 10**16),
                        }})
                    last_report = time.monotonic()
        finally:
            reporter.close()
        code = process.wait()
        stop_event.set()
        monitor.join(timeout=3)
        if monitor_state["cancelled"]:
            raise AgentCancelled("Dönüştürme işi kullanıcı tarafından iptal edildi.")
        if code != 0 or not staged.is_file() or staged.stat().st_size <= 0:
            details = "\n".join(error_lines)[-7000:]
            raise RuntimeError(f"FFmpeg dönüştürmeyi tamamlayamadı (çıkış kodu {code}).\n" +
                               (details or "FFmpeg hata metni alınamadı."))
        _upload_transcode(job_id, staged)
    except AgentCancelled:
        try:
            api_request(f"/transcodes/api/agent/transcodes/{job_id}/cancelled", payload={}, timeout=15)
        except Exception as error:
            print(f"Could not report transcode cancellation: {error}", file=sys.stderr, flush=True)
    except Exception as error:
        if process and process.poll() is None:
            try:
                os.killpg(process.pid, signal.SIGTERM)
                process.wait(timeout=5)
            except Exception:
                pass
        try:
            safe_error = re.sub(r"https?://\S+", "[URL gizlendi]", str(error))[:8000]
            api_request(
                f"/transcodes/api/agent/transcodes/{job_id}/fail",
                payload={"error": safe_error}, timeout=20,
            )
        except Exception as report_error:
            print(f"Could not report transcode failure: {report_error}", file=sys.stderr, flush=True)
    finally:
        stop_event.set()
        with ACTIVE["lock"]:
            ACTIVE["job_id"] = None
        shutil.rmtree(job_dir, ignore_errors=True)


def enroll(panel_url, token, name):
    payload = {"name": name, "enrollment_token": token}
    panel_url = panel_url.rstrip("/")
    if not panel_url.startswith("https://"):
        raise RuntimeError("Ajan kurulumu yalnızca HTTPS panel bağlantısını kabul eder.")
    request = Request(
        panel_url + "/api/balance/agent/enroll",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Accept": "application/json", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urlopen(request, timeout=20) as response:
            result = json.loads(response.read(16384).decode("utf-8"))
    except (OSError, URLError, TimeoutError, json.JSONDecodeError) as error:
        raise RuntimeError(f"Panel kaydı başarısız: {str(error)[:300]}") from error
    return result["agent_token"]


def _managed_paths():
    return (DATA_DIR / "managed-balance-agent.py", DATA_DIR / "agent-update.pending",
            DATA_DIR / "agent-update.previous.py", DATA_DIR / "agent-update.rejected")


def _atomic_agent_file(path, data):
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".agent-update-", dir=DATA_DIR)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(name, 0o600)
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def _managed_version(path):
    try:
        match = re.search(rb"^AGENT_SOFTWARE_VERSION = ([0-9]+)$", path.read_bytes(), re.M)
        return int(match.group(1)) if match else 0
    except OSError:
        return 0


def _bootstrap_managed_agent():
    managed, pending, previous, rejected = _managed_paths()
    if Path(__file__).resolve() == managed.resolve():
        return
    if pending.exists():
        try:
            failed_version = pending.read_text(encoding="ascii").strip()
            _atomic_agent_file(rejected, failed_version.encode("ascii"))
            if previous.exists():
                os.replace(previous, managed)
            else:
                managed.unlink(missing_ok=True)
            print("Ajan güncellemesi doğrulanamadı; önceki sürüme dönüldü.", file=sys.stderr, flush=True)
        finally:
            pending.unlink(missing_ok=True)
    if _managed_version(managed) > AGENT_SOFTWARE_VERSION:
        os.execv(sys.executable, [sys.executable, str(managed), *sys.argv[1:]])


def _confirm_agent_update():
    _managed, pending, previous, _rejected = _managed_paths()
    if pending.exists():
        pending.unlink(missing_ok=True)
        previous.unlink(missing_ok=True)
        print("Ajan güncellemesi panel bağlantısıyla doğrulandı.", file=sys.stderr, flush=True)


def _check_agent_update():
    if os.environ.get("SELO_AGENT_AUTO_UPDATE", "1") == "0":
        return
    managed, pending, previous, rejected = _managed_paths()
    if pending.exists():
        return
    result = api_request(f"/api/balance/agent/software?version={AGENT_SOFTWARE_VERSION}", timeout=15)
    if not result.get("update"):
        return
    version = int(result.get("version") or 0)
    try:
        rejected_version = int(rejected.read_text(encoding="ascii").strip()) if rejected.exists() else 0
    except (OSError, ValueError):
        rejected_version = 0
    if version <= max(AGENT_SOFTWARE_VERSION, rejected_version):
        return
    code = base64.b64decode(result.get("source", ""), validate=True)
    if not code or len(code) > 1024 * 1024 or hashlib.sha256(code).hexdigest() != result.get("sha256"):
        raise ValueError("Ajan güncellemesi SHA-256 doğrulamasından geçmedi.")
    compile(code, "balance_agent.py", "exec")
    if not re.search(rb"^AGENT_SOFTWARE_VERSION = " + str(version).encode("ascii") + rb"$", code, re.M):
        raise ValueError("Ajan güncellemesinin sürümü uyuşmuyor.")
    if managed.exists():
        _atomic_agent_file(previous, managed.read_bytes())
    else:
        previous.unlink(missing_ok=True)
    _atomic_agent_file(pending, str(version).encode("ascii"))
    _atomic_agent_file(managed, code)
    print(f"Ajan {version} sürümüne güncelleniyor.", file=sys.stderr, flush=True)
    try:
        os.execv(sys.executable, [sys.executable, str(managed)])
    except OSError:
        if previous.exists():
            os.replace(previous, managed)
        else:
            managed.unlink(missing_ok=True)
        _atomic_agent_file(rejected, str(version).encode("ascii"))
        pending.unlink(missing_ok=True)
        raise


RADIO_ORIGIN_NEEDED = threading.Event()
TV_ORIGIN_NEEDED = threading.Event()
VOD_ORIGIN_PORT = 18987
VOD_CACHE = DATA_DIR / "vod-origin"


def _start_vod_origin():
    _panel, token = load_config()
    key = hashlib.sha256(token.encode("utf-8")).digest()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            tv = re.fullmatch(r"/tv/(\d+)/(\d+)/(index\.m3u8|seg_\d+\.ts)", self.path)
            if tv:
                stamp = self.headers.get("X-Selo-Time", "")
                signature = self.headers.get("X-Selo-Signature", "")
                try:
                    valid_time = abs(int(time.time()) - int(stamp)) <= 60
                except ValueError:
                    valid_time = False
                expected = hmac.new(key, (stamp + "\n" + self.path).encode(), hashlib.sha256).hexdigest()
                if not valid_time or not hmac.compare_digest(signature, expected):
                    self.send_error(403)
                    return
                cid, revision, name = tv.groups()
                try:
                    with (DATA_DIR / "tv-hls" / (cid + "_" + revision) / name).open("rb") as source:
                        self.send_response(200)
                        self.send_header("Content-Length", str(os.fstat(source.fileno()).st_size))
                        self.end_headers()
                        shutil.copyfileobj(source, self.wfile, 188 * 1024)
                except (OSError, BrokenPipeError):
                    return
                return
            radio = re.fullmatch(r"/radio/(\d+)/(\d+)/(index\.m3u8|seg_\d+\.ts)", self.path)
            if radio:
                stamp = self.headers.get("X-Selo-Time", "")
                signature = self.headers.get("X-Selo-Signature", "")
                try:
                    valid_time = abs(int(time.time()) - int(stamp)) <= 60
                except ValueError:
                    valid_time = False
                expected = hmac.new(key, (stamp + "\n" + self.path).encode(), hashlib.sha256).hexdigest()
                if not valid_time or not hmac.compare_digest(signature, expected):
                    self.send_error(403)
                    return
                cid, revision, name = radio.groups()
                path = DATA_DIR / "radio-hls" / (cid + "_" + revision) / name
                try:
                    with path.open("rb") as source:
                        self.send_response(200)
                        self.send_header("Content-Type", "application/vnd.apple.mpegurl" if name.endswith(".m3u8") else "video/mp2t")
                        self.send_header("Content-Length", str(os.fstat(source.fileno()).st_size))
                        self.end_headers()
                        shutil.copyfileobj(source, self.wfile, 188 * 1024)
                except (OSError, BrokenPipeError):
                    return
                return
            match = re.fullmatch(r"/vod/(\d+)/(\d+)/(health|segment_\d+_\d+_\d+\.ts)", self.path)
            stamp = self.headers.get("X-Selo-Time", "")
            signature = self.headers.get("X-Selo-Signature", "")
            try:
                valid_time = abs(int(time.time()) - int(stamp)) <= 60
            except ValueError:
                valid_time = False
            expected = hmac.new(key, (stamp + "\n" + self.path).encode(), hashlib.sha256).hexdigest()
            if not match or not valid_time or not hmac.compare_digest(signature, expected):
                self.send_error(403)
                return
            channel_id, revision, name = match.groups()
            directory = VOD_CACHE / (channel_id + "_" + revision)
            if not (directory / ".complete").is_file():
                self.send_error(404)
                return
            if name == "health":
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if not name.startswith("segment_" + revision + "_"):
                self.send_error(404)
                return
            try:
                with (directory / name).open("rb") as source:
                    self.send_response(200)
                    self.send_header("Content-Type", "video/mp2t")
                    self.send_header("Content-Length", str(os.fstat(source.fileno()).st_size))
                    self.end_headers()
                    shutil.copyfileobj(source, self.wfile, 188 * 1024)
            except (OSError, BrokenPipeError):
                return

    class DualStackServer(ThreadingHTTPServer):
        address_family = socket.AF_INET6

        def server_bind(self):
            self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
            super().server_bind()

    try:
        server = DualStackServer(("::", VOD_ORIGIN_PORT), Handler)
    except OSError:
        server = ThreadingHTTPServer(("0.0.0.0", VOD_ORIGIN_PORT), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, name="selo-vod-origin", daemon=True).start()
    return server


def _sync_vod_archive(channel_id, revision, expected_count):
    panel, token = load_config()

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None

    opener = urllib.request.build_opener(NoRedirect())
    VOD_CACHE.mkdir(parents=True, exist_ok=True)
    target = VOD_CACHE / f"{channel_id}_{revision}"
    stage = VOD_CACHE / f".{channel_id}_{revision}.part"
    if stage.exists():
        shutil.rmtree(stage)
    stage.mkdir()
    try:
        count = 0
        for offset in range(0, expected_count, 4):
            request = Request(
                f"{panel}/vod-channels/api/agent/origins/{channel_id}/{revision}/archive?offset={offset}",
                headers={"Authorization": "Bearer " + token, "User-Agent": "SeloVideoManager-BalanceAgent/1"},
            )
            with opener.open(request, timeout=120) as response, tarfile.open(fileobj=response, mode="r|") as archive:
                for member in archive:
                    if (not member.isfile() or not re.fullmatch(r"segment_\d+_\d+_\d+\.ts", member.name)
                            or not member.name.startswith(f"segment_{revision}_")
                            or member.size <= 0 or member.size > 512 * 1024 * 1024):
                        raise ValueError("VOD arşivinde geçersiz segment.")
                    source = archive.extractfile(member)
                    if source is None:
                        raise ValueError("VOD segmenti okunamadı.")
                    with source, (stage / member.name).open("xb") as destination:
                        shutil.copyfileobj(source, destination, 188 * 1024)
                    count += 1
        if count != expected_count or not count:
            raise ValueError("VOD segment sayısı uyuşmuyor.")
        (stage / ".complete").write_text(str(count), encoding="ascii")
        if target.exists():
            shutil.rmtree(target)
        stage.rename(target)
    finally:
        if stage.exists():
            shutil.rmtree(stage, ignore_errors=True)


def _vod_origin_loop():
    server = None
    while True:
        try:
            result = api_request("/vod-channels/api/agent/origins", timeout=20)
            channels = result.get("channels", [])
            if (channels or RADIO_ORIGIN_NEEDED.is_set() or TV_ORIGIN_NEEDED.is_set()) and server is None:
                server = _start_vod_origin()
            if not channels and not RADIO_ORIGIN_NEEDED.is_set() and not TV_ORIGIN_NEEDED.is_set() and server is not None:
                server.shutdown()
                server.server_close()
                server = None
            wanted = set()
            for item in channels:
                channel_id, revision = int(item["id"]), int(item["revision"])
                wanted.add(f"{channel_id}_{revision}")
                if not item.get("ready"):
                    continue
                target = VOD_CACHE / f"{channel_id}_{revision}"
                try:
                    if not (target / ".complete").is_file():
                        _sync_vod_archive(channel_id, revision, int(item["count"]))
                    api_request(f"/vod-channels/api/agent/origins/{channel_id}/{revision}/ready",
                                payload={}, timeout=15)
                except Exception as error:
                    print(f"VOD origin {channel_id}: {error}", file=sys.stderr, flush=True)
                    try:
                        api_request(f"/vod-channels/api/agent/origins/{channel_id}/{revision}/ready",
                                    payload={"error": "VOD segment aktarımı başarısız. Balance ajan günlüğünü kontrol edin."},
                                    timeout=15)
                    except Exception:
                        pass
            if VOD_CACHE.is_dir():
                for path in VOD_CACHE.iterdir():
                    if re.fullmatch(r"\d+_\d+", path.name) and path.name not in wanted and path.is_dir():
                        shutil.rmtree(path, ignore_errors=True)
        except Exception as error:
            print(f"VOD origin sync: {error}", file=sys.stderr, flush=True)
        time.sleep(30)



def _radio_agent_loop():
    processes = {}
    retries = {}
    root = DATA_DIR / "radio-work"
    root.mkdir(parents=True, exist_ok=True)
    root.chmod(0o700)

    def stop(cid):
        entry = processes.pop(cid, None)
        if not entry:
            return
        process, log, _revision, _started = entry
        if process.poll() is None:
            try:
                os.killpg(process.pid, signal.SIGTERM)
                process.wait(timeout=8)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=3)
            except ProcessLookupError:
                pass
        log.close()

    probe_busy = threading.Event()

    def run_probe(job):
        try:
            worker = worker_file(job["worker_sha256"])
            proc = subprocess.run([sys.executable, str(worker), "--probe"],
                input=json.dumps({"audio_url": job["audio_url"]}), text=True,
                capture_output=True, timeout=50, check=True)
            result = json.loads(proc.stdout)
        except Exception:
            result = {"ok": False, "message": "Ajan ses testini tamamlayamadı."}
        try:
            api_request(f"/radio-live/api/agent/probes/{int(job['id'])}/complete",
                        payload=result, timeout=15)
        except Exception:
            pass
        finally:
            probe_busy.clear()

    def status(cid, revision, state, error="", log_tail=""):
        api_request(f"/radio-live/api/agent/channels/{cid}/{revision}/status",
                    payload={"state": state, "error": error, "log_tail": log_tail}, timeout=15)

    def worker_file(expected):
        path = root / "worker.py"
        if path.exists() and hashlib.sha256(path.read_bytes()).hexdigest() == expected:
            return path
        result = api_request("/radio-live/api/agent/worker", timeout=20)
        source = base64.b64decode(result.get("source", ""), validate=True)
        if len(source) > 1024 * 1024 or hashlib.sha256(source).hexdigest() != expected or result.get("sha256") != expected:
            raise ValueError("Radyo işçisi doğrulanamadı.")
        compile(source, "radio_stream_worker.py", "exec")
        _atomic_agent_file(path, source)
        return path

    def video_file(cid, revision):
        path = root / f"{cid}_{revision}.video"
        if path.is_file():
            return path
        panel, token = load_config()
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *args, **kwargs):
                return None
        opener = urllib.request.build_opener(NoRedirect())
        req = Request(f"{panel}/radio-live/api/agent/channels/{cid}/{revision}/video",
                      headers={"Authorization": "Bearer " + token})
        temporary = path.with_suffix(".part")
        try:
            with opener.open(req, timeout=90) as response, temporary.open("wb") as target:
                total = 0
                while chunk := response.read(1024 * 1024):
                    total += len(chunk)
                    if total > 100 * 1024 * 1024:
                        raise ValueError("Radyo şablonu çok büyük.")
                    target.write(chunk)
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
        return path

    while True:
        try:
            if not probe_busy.is_set():
                try:
                    job = api_request("/radio-live/api/agent/probes/claim", payload={}, timeout=10).get("job")
                    if job:
                        probe_busy.set()
                        threading.Thread(target=run_probe, args=(job,), daemon=True).start()
                except Exception:
                    pass
            result = api_request("/radio-live/api/agent/channels", timeout=20)
            rows = result.get("channels", [])
            wanted = {int(r["id"]): r for r in rows if r.get("enabled")}
            if wanted:
                RADIO_ORIGIN_NEEDED.set()
            else:
                RADIO_ORIGIN_NEEDED.clear()
            for cid in list(processes):
                if cid not in wanted or processes[cid][2] != int(wanted[cid]["revision"]):
                    stop(cid)
            for row in rows:
                cid, revision = int(row["id"]), int(row["revision"])
                if not row.get("enabled"):
                    if row.get("state") != "stopped":
                        status(cid, revision, "stopped")
                    continue
                out = DATA_DIR / "radio-hls" / f"{cid}_{revision}"
                entry = processes.get(cid)
                if entry:
                    process, log, _rev, started = entry
                    try:
                        age = time.time() - (out / "index.m3u8").stat().st_mtime
                    except OSError:
                        age = None
                    elapsed = time.monotonic() - started
                    if process.poll() is not None or (age is None and elapsed > 1800) or (
                            age is not None and age > 30 and elapsed > 60):
                        stop(cid)
                        retries[cid] = time.monotonic() + 15
                        try:
                            with (root / f"{cid}_{revision}.log").open("rb") as source:
                                source.seek(0, 2)
                                source.seek(max(0, source.tell() - 4000))
                                tail = source.read().decode("utf-8", "replace")
                            tail = re.sub(r"https?://[^\s]+", "[adres gizlendi]", tail)
                        except OSError:
                            tail = ""
                        status(cid, revision, "error", "Radyo encoder durdu.", tail)
                        continue
                    status(cid, revision, "live" if age is not None and age <= 30 else "starting")
                    continue
                if time.monotonic() < retries.get(cid, 0):
                    continue
                try:
                    worker = worker_file(result["worker_sha256"])
                    video = video_file(cid, revision)
                    out.mkdir(parents=True, exist_ok=True)
                    for path in out.iterdir():
                        if re.fullmatch(r"seg_\d+\.ts(?:\.tmp)?|index\.m3u8(?:\.tmp)?", path.name):
                            path.unlink(missing_ok=True)
                    config = root / f"{cid}_{revision}.json"
                    _atomic_agent_file(config, json.dumps({"video": str(video), "output": str(out),
                                                          "audio_url": row["audio_url"]}).encode())
                    log = (root / f"{cid}_{revision}.log").open("wb", buffering=0)
                    try:
                        process = subprocess.Popen([sys.executable, str(worker), "--config", str(os.getpid()), str(config)],
                                                 stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                                 start_new_session=True)
                    except Exception:
                        log.close()
                        raise
                    processes[cid] = (process, log, revision, time.monotonic())
                    status(cid, revision, "starting")
                except Exception:
                    retries[cid] = time.monotonic() + 30
                    status(cid, revision, "error", "Radyo yayını hazırlanamadı. Ajan günlüğünü kontrol edin.")
            # Remove only generated files that are no longer assigned to this agent.
            keep = {f"{int(r['id'])}_{int(r['revision'])}" for r in rows}
            for path in (DATA_DIR / "radio-hls").glob("*"):
                if re.fullmatch(r"\d+_\d+", path.name) and path.name not in keep and path.is_dir() and not path.is_symlink():
                    shutil.rmtree(path, ignore_errors=True)
        except Exception as error:
            print("Radyo ajan bağlantısı: " + type(error).__name__, file=sys.stderr, flush=True)
        time.sleep(15)



def _tv_agent_loop():
    import runpy
    root = DATA_DIR / "tv-work"
    root.mkdir(parents=True, exist_ok=True)
    root.chmod(0o700)
    supervisor = None
    worker = root / "worker.py"

    def report(cid, revision, state, error, info=None):
        api_request(f"/tv-stream/api/agent/{cid}/{revision}/status",
                    payload={"state": state, "error": error, "info": info or {}}, timeout=15)

    while True:
        try:
            result = api_request("/tv-stream/api/agent/assignments", timeout=20)
            rows = result.get("channels", [])
            expected = result["worker_sha256"]
            if any(row["enabled"] for row in rows) and (
                    not worker.exists() or hashlib.sha256(worker.read_bytes()).hexdigest() != expected):
                payload = api_request("/tv-stream/api/agent/worker", timeout=20)
                source = base64.b64decode(payload["source"], validate=True)
                if len(source) > 1024 * 1024 or hashlib.sha256(source).hexdigest() != expected:
                    raise ValueError("TV worker hash mismatch")
                compile(source, "tv_stream_worker.py", "exec")
                if supervisor:
                    for cid in list(supervisor.processes):
                        supervisor.stop(cid)
                    supervisor = None
                _atomic_agent_file(worker, source)
            if supervisor is None and worker.exists():
                supervisor = runpy.run_path(str(worker))["Supervisor"](DATA_DIR / "tv-hls", worker)
            if supervisor:
                supervisor.sync(rows, report)
            if any(row["enabled"] for row in rows):
                TV_ORIGIN_NEEDED.set()
            else:
                TV_ORIGIN_NEEDED.clear()
        except Exception as error:
            print("TV agent: " + type(error).__name__, file=sys.stderr, flush=True)
        time.sleep(10)


def run():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    threading.Thread(target=heartbeat_loop, name="selo-balance-heartbeat", daemon=True).start()
    threading.Thread(target=_vod_origin_loop, name="selo-vod-sync", daemon=True).start()
    threading.Thread(target=_tv_agent_loop, name="selo-tv-sync", daemon=True).start()
    threading.Thread(target=_radio_agent_loop, name="selo-radio-sync", daemon=True).start()
    next_queue = "download"
    next_update_check = time.monotonic() + 30 + int.from_bytes(hashlib.sha256(socket.gethostname().encode()).digest()[:2], "big") % 61
    while True:
        try:
            if time.monotonic() >= next_update_check:
                next_update_check = time.monotonic() + 900
                try:
                    _check_agent_update()
                except Exception as error:
                    print(f"Otomatik ajan güncellemesi kontrol edilemedi: {error}", file=sys.stderr, flush=True)
            if next_queue == "download":
                result = api_request("/api/balance/agent/jobs/claim", payload={}, timeout=20)
                _confirm_agent_update()
                job = result.get("job")
                if job:
                    process_job(job)
                    next_queue = "transcode"
                    continue
                result = api_request("/transcodes/api/agent/transcodes/claim", timeout=20)
                _confirm_agent_update()
                job = result.get("job")
                if job:
                    process_transcode(job)
                    next_queue = "download"
                    continue
            else:
                result = api_request("/transcodes/api/agent/transcodes/claim", timeout=20)
                job = result.get("job")
                if job:
                    process_transcode(job)
                    next_queue = "download"
                    continue
                result = api_request("/api/balance/agent/jobs/claim", payload={}, timeout=20)
                job = result.get("job")
                if job:
                    process_job(job)
                    next_queue = "transcode"
                    continue
            time.sleep(4)
        except Exception as error:
            print(f"Agent loop error: {error}", file=sys.stderr, flush=True)
            time.sleep(8)


if __name__ == "__main__":
    if len(sys.argv) == 5 and sys.argv[1] == "enroll":
        try:
            print(enroll(sys.argv[2], sys.argv[3], sys.argv[4]))
        except Exception as error:
            print(str(error), file=sys.stderr)
            raise SystemExit(1)
    elif len(sys.argv) == 1:
        _bootstrap_managed_agent()
        run()
    else:
        raise SystemExit("Usage: balance_agent.py enroll PANEL_URL TOKEN NAME")




