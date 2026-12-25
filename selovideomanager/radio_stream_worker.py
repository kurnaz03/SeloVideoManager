"""Relay a public HTTP(S) audio stream into a looping-video HLS encoder."""
import ctypes
import http.client
import ipaddress
import json
import os
import signal
import socket
import sqlite3
import ssl
import subprocess
import sys
import urllib.parse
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


def open_audio(url):
    for _ in range(6):
        parsed, port = parse_url(url)
        host = parsed.hostname.encode("idna").decode("ascii")
        addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        ips = list(dict.fromkeys(item[4][0] for item in addresses))
        if not ips or any(not ipaddress.ip_address(ip).is_global or ipaddress.ip_address(ip).is_multicast or ipaddress.ip_address(ip).is_reserved for ip in ips):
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
        try:
            connection.request("GET", target, headers={
                "Host": parsed.netloc, "User-Agent": "SeloRadioLive/1.0",
                "Icy-MetaData": "0", "Connection": "close"})
            response = connection.getresponse()
            if response.status in (301, 302, 303, 307, 308):
                location = response.getheader("Location")
                response.close()
                connection.close()
                if not location:
                    raise ValueError("Yönlendirme adresi yok.")
                url = urllib.parse.urljoin(url, location)
                continue
            if response.status != 200:
                response.close()
                connection.close()
                raise ValueError("Radyo sunucusu başarılı yanıt vermedi.")
            content_type = (response.getheader("Content-Type") or "").lower()
            if "mpegurl" in content_type or "scpls" in content_type or "xspf" in content_type:
                response.close()
                connection.close()
                raise ValueError("Oynatma listesi yerine doğrudan ses akışı adresi kullanın.")
            return connection, response
        except Exception:
            connection.close()
            raise
    raise ValueError("Çok fazla yönlendirme.")


def main():
    parent, database, channel_id, video_path, output = sys.argv[1:]
    if os.getppid() != int(parent):
        return 1
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(1, signal.SIGTERM, 0, 0, 0) != 0 or os.getppid() != int(parent):
        return 1
    connection = response = process = None
    try:
        with sqlite3.connect(database) as db:
            row = db.execute("SELECT audio_url FROM radio_live_channel WHERE id=? AND enabled=1",
                             (int(channel_id),)).fetchone()
        if not row:
            return 1
        connection, response = open_audio(row[0])
        first = response.read(4096)
        if not first or first.lstrip().startswith((b"#EXTM3U", b"[playlist]", b"<?xml")):
            raise ValueError("Doğrudan ses akışı gerekli.")
        out = Path(output)
        command = [
            sys.executable, "-m", "selovideomanager.vod_ffmpeg_runner", str(os.getpid()),
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
            "-stream_loop", "-1", "-re", "-i", video_path,
            "-thread_queue_size", "512", "-i", "pipe:0",
            "-map", "0:v:0", "-map", "1:a:0", "-c:v", "libx264",
            "-preset", "veryfast", "-tune", "zerolatency", "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2", "-pix_fmt", "yuv420p",
            "-r", "25", "-g", "50", "-sc_threshold", "0",
            "-c:a", "aac", "-b:a", "128k", "-ar", "44100", "-ac", "2",
            "-f", "hls", "-hls_time", "4", "-hls_list_size", "8", "-hls_start_number_source", "epoch",
            "-hls_flags", "delete_segments+omit_endlist+independent_segments+temp_file",
            "-hls_segment_filename", str(out / "seg_%09d.ts"), str(out / "index.m3u8")
        ]
        process = subprocess.Popen(command, stdin=subprocess.PIPE)
        process.stdin.write(first)
        while chunk := response.read(16384):
            process.stdin.write(chunk)
        print("Radyo ses akışı kapandı.", file=sys.stderr, flush=True)
        return 1
    except Exception as exc:
        # Never log the URL or its query credentials.
        message = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
        print("Radyo yayını kesildi: " + message, file=sys.stderr, flush=True)
        return 1
    finally:
        if response:
            response.close()
        if connection:
            connection.close()
        if process:
            if process.stdin:
                process.stdin.close()
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()


if __name__ == "__main__":
    raise SystemExit(main())
