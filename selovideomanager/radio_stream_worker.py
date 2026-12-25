"""Radio HLS encoder. Also runs standalone on balance agents."""
import ctypes
import fcntl
import hashlib
import hmac
import http.client
import ipaddress
import json
import os
import re
import signal
import socket
import sqlite3
import ssl
import subprocess
import sys
import threading
import time
import urllib.parse
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


def parse_url(value):
    if not value or len(value) > 4096 or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise ValueError("Geçersiz yayın adresi.")
    parsed = urllib.parse.urlsplit(value)
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("HTTP veya HTTPS yayın adresi girin.")
    try:
        port = parsed.port if parsed.port is not None else (443 if parsed.scheme == "https" else 80)
    except ValueError as exc:
        raise ValueError("Geçersiz port.") from exc
    if not 1 <= port <= 65535:
        raise ValueError("Geçersiz port.")
    return parsed, port


def open_audio(url, byte_range=None):
    for _ in range(6):
        parsed, port = parse_url(url)
        host = parsed.hostname.encode("idna").decode("ascii")
        addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        ips = list(dict.fromkeys(item[4][0] for item in addresses))
        if not ips or any(not ipaddress.ip_address(ip).is_global or ipaddress.ip_address(ip).is_multicast
                          or ipaddress.ip_address(ip).is_reserved for ip in ips):
            raise ValueError("Yalnızca genel internet adreslerine izin verilir.")
        connection = http.client.HTTPConnection(host, port, timeout=20)
        sock = socket.create_connection((ips[0], port), timeout=20)
        if parsed.scheme == "https":
            try:
                sock = ssl.create_default_context().wrap_socket(sock, server_hostname=host)
            except Exception:
                sock.close()
                raise
        connection.sock = sock
        target = urllib.parse.quote(parsed.path or "/", safe="/%:@!$&'()*+,;=-._~")
        if parsed.query:
            target += "?" + urllib.parse.quote(parsed.query, safe="%=&?/:;+,$@!()*'-._~")
        headers = {"Host": parsed.netloc, "User-Agent": "SeloRadioLive/1.0",
                   "Icy-MetaData": "0", "Connection": "close"}
        if byte_range and re.fullmatch(r"bytes=\d+-\d*", byte_range):
            headers["Range"] = byte_range
        try:
            connection.request("GET", target, headers=headers)
            response = connection.getresponse()
            if response.status in (301, 302, 303, 307, 308):
                location = response.getheader("Location")
                response.close()
                connection.close()
                if not location:
                    raise ValueError("Yönlendirme adresi yok.")
                url = urllib.parse.urljoin(url, location)
                continue
            if response.status not in (200, 206):
                response.close()
                connection.close()
                raise ValueError("Radyo sunucusu başarılı yanıt vermedi.")
            return connection, response, url
        except Exception:
            connection.close()
            raise
    raise ValueError("Çok fazla yönlendirme.")


class Relay:
    """Loopback-only HLS relay. Every upstream request and redirect is validated."""
    def __init__(self):
        self.secret = os.urandom(32)
        self.urls = OrderedDict()
        self.lock = threading.Lock()
        relay = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def do_GET(self):
                match = re.fullmatch(r"/r/([a-f0-9]{64})/(index\.m3u8|resource\.(?:ts|aac|mp3|m4s|mp4|key|bin))", self.path)
                with relay.lock:
                    url = relay.urls.get(match.group(1)) if match else None
                if not url:
                    self.send_error(404)
                    return
                connection = response = None
                try:
                    connection, response, final_url = open_audio(url, self.headers.get("Range"))
                    content_type = (response.getheader("Content-Type") or "").lower()
                    prefix = response.read(512)
                    is_playlist = ("mpegurl" in content_type or
                                   urllib.parse.urlsplit(final_url).path.lower().endswith(".m3u8") or
                                   prefix.lstrip().startswith(b"#EXTM3U"))
                    if is_playlist:
                        body = prefix + response.read(1024 * 1024 + 1)
                        if len(body) > 1024 * 1024:
                            raise ValueError("Playlist too large")
                        text = body.decode("utf-8-sig")
                        lines = []
                        for line in text.splitlines():
                            if line.startswith("#"):
                                line = re.sub(r'URI="([^"]+)"',
                                    lambda m: 'URI="' + relay.address(urllib.parse.urljoin(final_url, m.group(1))) + '"', line)
                            elif line.strip():
                                line = relay.address(urllib.parse.urljoin(final_url, line.strip()))
                            lines.append(line)
                        data = ("\n".join(lines) + "\n").encode()
                        self.send_response(200)
                        self.send_header("Content-Type", "application/vnd.apple.mpegurl")
                        self.send_header("Content-Length", str(len(data)))
                        self.end_headers()
                        self.wfile.write(data)
                    else:
                        self.send_response(response.status)
                        self.send_header("Content-Type", response.getheader("Content-Type") or "application/octet-stream")
                        for header in ("Content-Length", "Content-Range", "Accept-Ranges"):
                            value = response.getheader(header)
                            if value:
                                self.send_header(header, value)
                        self.end_headers()
                        self.wfile.write(prefix)
                        while chunk := response.read(65536):
                            self.wfile.write(chunk)
                except (OSError, ValueError, http.client.HTTPException):
                    try:
                        self.send_error(502)
                    except OSError:
                        pass
                finally:
                    if response:
                        response.close()
                    if connection:
                        connection.close()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def address(self, url, playlist=False):
        parse_url(url)
        key = hmac.new(self.secret, url.encode(), hashlib.sha256).hexdigest()
        with self.lock:
            self.urls[key] = url
            self.urls.move_to_end(key)
            while len(self.urls) > 8192:
                self.urls.popitem(last=False)
        path = urllib.parse.urlsplit(url).path.lower()
        extension = Path(path).suffix.lstrip(".")
        suffix = ("index.m3u8" if playlist or extension == "m3u8" else
                  "resource." + (extension if extension in ("ts", "aac", "mp3", "m4s", "mp4", "key") else "ts"))
        return f"http://127.0.0.1:{self.server.server_port}/r/{key}/{suffix}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def child_exec(parent, command):
    if os.getppid() != parent:
        return 1
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(1, signal.SIGTERM, 0, 0, 0) != 0 or os.getppid() != parent:
        return 1
    os.execvp(command[0], command)


def probe_main():
    started = time.monotonic()
    connection = response = relay = None
    result = {"ok": False, "message": "Ses akışı doğrulanamadı."}
    try:
        config = json.loads(sys.stdin.read(8193))
        url = config["audio_url"]
        connection, response, final_url = open_audio(url)
        content_type = (response.getheader("Content-Type") or "").lower()
        prefix = response.read(512)
        hls = ("mpegurl" in content_type or prefix.lstrip().startswith(b"#EXTM3U") or
               urllib.parse.urlsplit(final_url).path.lower().endswith(".m3u8"))
        if not prefix or prefix.lstrip().lower().startswith((b"[playlist]", b"<?xml")):
            raise ValueError("Geçersiz radyo akışı.")
        response.close()
        connection.close()
        response = connection = None
        relay = Relay()
        command = [sys.executable, str(Path(__file__).resolve()), "--ffmpeg", str(os.getpid()),
                   "ffprobe", "-v", "error", "-protocol_whitelist", "http,tcp,crypto"]
        if hls:
            command += ["-allowed_extensions", "ALL"]
        command += ["-analyzeduration", "3000000", "-probesize", "1000000",
                    "-select_streams", "a", "-show_entries", "stream=codec_name,codec_type",
                    "-of", "json", "-i", relay.address(final_url, playlist=hls)]
        proc = subprocess.run(command, capture_output=True, text=True, timeout=25, check=True)
        streams = json.loads(proc.stdout).get("streams", [])
        if streams:
            result = {"ok": True, "kind": "hls" if hls else "direct",
                      "codec": streams[0].get("codec_name", ""),
                      "message": "Ses akışı doğrulandı."}
    except (OSError, ValueError, KeyError, subprocess.SubprocessError, http.client.HTTPException):
        pass
    finally:
        if response:
            response.close()
        if connection:
            connection.close()
        if relay:
            relay.close()
    result["latency_ms"] = int((time.monotonic() - started) * 1000)
    print(json.dumps(result, ensure_ascii=False))
    return 0


def image_codec(header):
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if header.startswith(b"\xff\xd8\xff"):
        return "mjpeg"
    if header.startswith(b"RIFF") and header[8:12] == b"WEBP":
        return "webp"
    return None


def prepared_loop(video_path):
    """Prepare a seekable H.264 loop once, with a keyframe every two seconds."""
    source = Path(video_path)
    stat = source.stat()
    with source.open("rb") as stream:
        codec = image_codec(stream.read(12))
    fps = 5 if codec else 25
    profile = "radio-image-v2" if codec else "radio-v1"
    cache = source.with_name(f"{source.name}.{stat.st_size:x}-{stat.st_mtime_ns:x}.{profile}.mp4")
    lock = cache.with_suffix(".lock")
    with lock.open("a") as lease:
        fcntl.flock(lease.fileno(), fcntl.LOCK_EX)
        if cache.is_file() and cache.stat().st_size > 0:
            return str(cache)
        temporary = cache.with_name(cache.stem + f".{os.getpid()}.tmp.mp4")
        try:
            input_options = (["-f", "image2", "-pattern_type", "none", "-loop", "1",
                              "-framerate", str(fps), "-c:v", codec, "-t", "10"]
                             if codec else ["-format_whitelist", "mov,matroska,webm"])
            command = [sys.executable, str(Path(__file__).resolve()), "--ffmpeg", str(os.getpid()),
                       "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
                       "-filter_threads", "1", "-threads", "2", "-protocol_whitelist", "file,pipe",
                       *input_options, "-i", str(source),
                       "-map", "0:v:0" if codec else "0:V:0", "-an", "-sn", "-dn", "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2",
                       "-c:v", "libx264", "-threads", "2", "-preset", "fast", "-crf", "23",
                       "-pix_fmt", "yuv420p", "-r", str(fps), "-g", str(fps * 2), "-keyint_min", str(fps * 2),
                       "-sc_threshold", "0", "-movflags", "+faststart", str(temporary)]
            subprocess.run(command, stdin=subprocess.DEVNULL, check=True, timeout=1800)
            if not temporary.is_file() or temporary.stat().st_size == 0:
                raise ValueError("Radyo video hazırlığı boş çıktı üretti.")
            os.replace(temporary, cache)
        finally:
            temporary.unlink(missing_ok=True)
    return str(cache)


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "--probe":
        return probe_main()
    if len(sys.argv) > 1 and sys.argv[1] == "--ffmpeg":
        return child_exec(int(sys.argv[2]), sys.argv[3:])
    if len(sys.argv) > 1 and sys.argv[1] == "--config":
        parent = int(sys.argv[2])
        config_path = Path(sys.argv[3])
        config = json.loads(config_path.read_text(encoding="utf-8"))
        video_path, output, audio_url = config["video"], config["output"], config["audio_url"]
    else:
        parent, database, channel_id, video_path, output = sys.argv[1:]
        parent = int(parent)
        with sqlite3.connect(database) as db:
            row = db.execute("SELECT audio_url FROM radio_live_channel WHERE id=? AND enabled=1",
                             (int(channel_id),)).fetchone()
        if not row:
            return 1
        audio_url = row[0]
    if os.getppid() != parent:
        return 1
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(1, signal.SIGTERM, 0, 0, 0) != 0 or os.getppid() != parent:
        return 1
    connection = response = process = relay = None
    try:
        video_path = prepared_loop(video_path)
        connection, response, final_url = open_audio(audio_url)
        content_type = (response.getheader("Content-Type") or "").lower()
        first = response.read(4096)
        is_hls = ("mpegurl" in content_type or first.lstrip().startswith(b"#EXTM3U") or
                  urllib.parse.urlsplit(final_url).path.lower().endswith(".m3u8"))
        if not first or first.lstrip().lower().startswith((b"[playlist]", b"<?xml")):
            raise ValueError("Geçersiz radyo akışı.")
        out = Path(output)
        command = [
            sys.executable, str(Path(__file__).resolve()), "--ffmpeg", str(os.getpid()),
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
            "-stream_loop", "-1", "-re", "-i", video_path,
        ]
        if is_hls:
            response.close()
            connection.close()
            response = connection = None
            relay = Relay()
            command += ["-thread_queue_size", "512", "-protocol_whitelist", "http,tcp,crypto",
                        "-allowed_extensions", "ALL", "-i", relay.address(final_url, playlist=True)]
        else:
            command += ["-thread_queue_size", "512", "-i", "pipe:0"]
        command += [
            "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy",
            "-c:a", "aac", "-b:a", "128k", "-ar", "44100", "-ac", "2",
            "-f", "hls", "-hls_time", "4", "-hls_list_size", "8", "-hls_start_number_source", "epoch",
            "-hls_flags", "delete_segments+omit_endlist+independent_segments+temp_file",
            "-hls_segment_filename", str(out / "seg_%09d.ts"), str(out / "index.m3u8")]
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL if is_hls else subprocess.PIPE)
        if is_hls:
            return process.wait()
        process.stdin.write(first)
        while chunk := response.read(16384):
            process.stdin.write(chunk)
        print("Radyo ses akışı kapandı.", file=sys.stderr, flush=True)
        return 1
    except Exception as exc:
        message = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
        print("Radyo yayını kesildi: " + message, file=sys.stderr, flush=True)
        return 1
    finally:
        if response:
            response.close()
        if connection:
            connection.close()
        if process and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        if relay:
            relay.close()


if __name__ == "__main__":
    raise SystemExit(main())
