"""Download a single video from a torrent, stopping sharing when requested."""
import ipaddress
import os
import re
import ssl
import shutil
import socket
import time
import urllib.request
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from . import get_db


def _configure_ca_bundle():
    # OpenSSL uses this file for its default trust store on Debian/Ubuntu.
    system_ca = Path("/etc/ssl/certs/ca-certificates.crt")
    if system_ca.is_file():
        os.environ.setdefault("SSL_CERT_FILE", str(system_ca))


def _tracker_tls_check(url):
    """Check the system trust store without sending the tracker URL or its credentials."""
    try:
        parts = urlsplit(url)
        if parts.scheme != "https" or not parts.hostname or parts.username or parts.password:
            return "Sistem TLS kontrolü yapılamadı."
        addresses = socket.getaddrinfo(parts.hostname, parts.port or 443, type=socket.SOCK_STREAM)
        if not addresses or any(not ipaddress.ip_address(a[4][0].split("%", 1)[0]).is_global for a in addresses):
            return "Sistem TLS kontrolü özel ağ adresi için yapılmadı."
        family, kind, proto, _, address = sorted(addresses, key=lambda a: a[0] != socket.AF_INET)[0]
        context = ssl.create_default_context()
        with socket.socket(family, kind, proto) as sock:
            sock.settimeout(4)
            sock.connect(address)
            with context.wrap_socket(sock, server_hostname=parts.hostname):
                return "Sistem sertifika doğrulaması başarılı."
    except ssl.SSLCertVerificationError as error:
        return "Sistem sertifika doğrulaması da başarısız: " + str(error.verify_message)[:140]
    except (OSError, ValueError):
        return "Sistem TLS bağlantısı kurulamadı."


def valid_magnet(url):
    if not isinstance(url, str) or not 1 <= len(url) <= 8192 or any(ord(c) < 32 for c in url):
        return False
    try:
        parts = urlsplit(url)
        hashes = parse_qs(parts.query).get("xt", [])
        return parts.scheme.lower() == "magnet" and any(
            re.fullmatch(r"urn:btih:(?:[0-9a-f]{40}|[a-z2-7]{32})", h, re.I) for h in hashes
        )
    except ValueError:
        return False


def validate(url):
    if valid_magnet(url):
        return
    if not isinstance(url, str) or len(url) > 4096:
        raise ValueError("Geçerli bir magnet veya .torrent bağlantısı girin.")
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or not parts.path.lower().endswith(".torrent"):
        raise ValueError("Geçerli bir magnet veya .torrent bağlantısı girin.")
    from .downloader import _validate_public_url
    _validate_public_url(url)


def read_upload(upload):
    if not (upload.filename or "").lower().endswith(".torrent"):
        raise ValueError("Yalnızca .torrent dosyası yükleyin.")
    data = upload.stream.read(8 * 1024 * 1024 + 1)
    if not data or len(data) > 8 * 1024 * 1024:
        raise ValueError("Torrent dosyası boş veya 8 MB sınırını aşıyor.")
    try:
        _configure_ca_bundle()
        import libtorrent as lt
        lt.torrent_info(lt.bdecode(data))
    except ImportError:
        raise ValueError("Torrent bileşeni eksik. Panelin Python bağımlılıklarını güncelleyin.") from None
    except Exception:
        raise ValueError("Geçerli bir torrent dosyası değil.") from None
    return data


def _parameters(lt, url, metadata=None):
    if metadata is not None:
        params = lt.add_torrent_params()
        params.ti = lt.torrent_info(lt.bdecode(bytes(metadata)))
        return params
    if valid_magnet(url):
        return lt.parse_magnet_uri(url)
    from .downloader import _validate_public_url, _PublicRedirectHandler
    _validate_public_url(url)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _PublicRedirectHandler())
    with opener.open(urllib.request.Request(url, headers={"User-Agent": "SeloVideoManager/1.0"}), timeout=30) as response:
        data = response.read(8 * 1024 * 1024 + 1)
    if len(data) > 8 * 1024 * 1024:
        raise ValueError("Torrent dosyası 8 MB sınırını aşıyor.")
    params = lt.add_torrent_params()
    params.ti = lt.torrent_info(lt.bdecode(data))
    return params


def _episode_number(path, season):
    from .download_archive import episode_number

    number = episode_number(path, season)
    if number is not None:
        return number
    match = re.search(r"(?i)(?:^|[ ._-])(\d{1,4})[ ._-]*(?:bölüm|bolum)(?:$|[ ._-])", path.stem)
    if not match:
        match = re.fullmatch(r"\s*(\d{1,4})\s*", path.stem)
    if not match:
        match = re.search(r"[\s_-](\d{1,3})$", path.stem)
    return int(match[1]) if match else None


def _video_selection(info, stage, *, series=False, season=None):
    from .movies import VIDEO_EXTENSIONS

    files = info.files()
    videos = []
    for index in range(files.num_files()):
        relative = Path(files.file_path(index))
        if relative.suffix.lower() not in VIDEO_EXTENSIONS:
            continue
        if re.search(r"(?i)(?:^|[ /_.-])(?:sample|trailer|fragman)(?:[ /_.-]|$)", relative.as_posix()):
            continue
        path = (stage / relative).resolve()
        size = files.file_size(index)
        if relative.is_absolute() or ".." in relative.parts or not path.is_relative_to(stage.resolve()) or size <= 0:
            raise ValueError("Torrent video yolu veya boyutu geçersiz.")
        videos.append((index, path, size, None))
    if not videos or len(videos) > 200:
        raise ValueError("Torrentte uygun video yok veya 200 video sınırı aşıldı.")
    if len(videos) > 1:
        if not series or season is None:
            raise ValueError("Çoklu video torrentleri için bir dizi ve sezon seçin.")
        numbered, seen = [], set()
        for index, path, size, _ in videos:
            number = _episode_number(path, season)
            if not number or number in seen:
                raise ValueError("Paket dosyalarında benzersiz bölüm numaraları gerekli. Örnek S01E02 veya Bölüm 02.")
            seen.add(number)
            numbered.append((index, path, size, number))
        videos = sorted(numbered, key=lambda item: item[3])
    priorities = [0] * files.num_files()
    for index, _, _, _ in videos:
        priorities[index] = 4
    return videos, priorities


def _manifest_path(target_dir, job_id):
    return target_dir / f".selo-torrent-{job_id}.json"


def _recover_outputs(target_dir, job_id):
    import json

    manifest = _manifest_path(target_dir, job_id)
    if not manifest.exists():
        return None
    try:
        entries = json.loads(manifest.read_text(encoding="utf-8"))
        if not isinstance(entries, list) or not entries or len(entries) > 200:
            raise ValueError()
        outputs = []
        for entry in entries:
            name, number, size = entry["name"], entry["number"], int(entry["size"])
            if not name or Path(name).name != name or size <= 0:
                raise ValueError()
            path = target_dir / name
            backup = target_dir / ".selo-torrent-originals" / name
            if backup.is_file() and path.with_suffix(".mp4").is_file():
                path = path.with_suffix(".mp4")
            elif not path.is_file() or path.stat().st_size != size:
                raise ValueError()
            if path.is_symlink() or not path.resolve().is_relative_to(target_dir.resolve()):
                raise ValueError()
            outputs.append((path, number))
        return outputs
    except (OSError, ValueError, TypeError, KeyError) as error:
        raise ValueError("Torrent paketinin kayıtlı dosyaları eksik veya geçersiz. Dosyaları kontrol edin.") from error


def run(app, row, target_dir):
    job_id = int(row["id"])
    recovered = _recover_outputs(target_dir, job_id)
    if recovered is not None:
        return recovered
    _configure_ca_bundle()
    try:
        import libtorrent as lt
    except ImportError:
        raise ValueError("Torrent bileşeni eksik. Panelin Python bağımlılıklarını güncelleyin.") from None
    from .downloader import DownloadCancelled, _update, _format_rate, _safe_component, _unique_path
    season = None
    if row["target_type"] == "series" and row["season_id"]:
        with app.app_context():
            selected_season = get_db().execute(
                "SELECT season_number FROM series_season WHERE id = ? AND series_id = ?",
                (row["season_id"], row["series_id"]),
            ).fetchone()
            if not selected_season:
                raise ValueError("Seçilen sezon bulunamadı.")
            season = selected_season["season_number"]

    def select(info):
        videos, priorities = _video_selection(info, stage, series=season is not None, season=season)
        if len(videos) > 1:
            with app.app_context():
                db = get_db()
                for _, _, _, number in videos:
                    if db.execute("SELECT 1 FROM series_episode WHERE season_id = ? AND episode_number = ?",
                                  (row["season_id"], number)).fetchone():
                        raise ValueError(f"Bölüm {number} seçilen sezonda zaten kayıtlı.")
        return videos, priorities

    stage = target_dir / f".selo-torrent-{job_id}"
    if stage.is_symlink() or stage.resolve().parent != target_dir.resolve():
        raise ValueError("Torrent çalışma klasörü güvenli değil.")
    stage.mkdir(exist_ok=True)
    metadata = row["torrent_metadata"] if "torrent_metadata" in row.keys() else None
    params = _parameters(lt, row["url"], metadata)
    params.save_path = str(stage.resolve())
    known_info = params.ti
    videos = []
    if known_info is not None:
        videos, priorities = select(known_info)
        params.file_priorities = priorities
        params.flags &= ~lt.torrent_flags.upload_mode
    else:
        params.flags |= lt.torrent_flags.upload_mode
    params.flags &= ~lt.torrent_flags.auto_managed
    params.flags &= ~lt.torrent_flags.paused
    session = lt.session({
        "listen_interfaces": "0.0.0.0:0,[::]:0",
        "enable_upnp": False, "enable_natpmp": False, "enable_lsd": False, "enable_dht": True,
        "alert_mask": (int(lt.alert.category_t.storage_notification)
                       | int(lt.alert.category_t.error_notification)
                       | int(lt.alert.category_t.tracker_notification)),
    })
    handle = None
    try:
        # Keep local and private addresses out of peer connections.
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
        handle = session.add_torrent(params)
        selected = known_info is not None
        paused = False
        last_update = 0
        last_report = 0
        last_announce = time.monotonic()
        tracker_error = ""
        tls_checks = {}
        tls_result = ""
        seed_started = None
        started = time.monotonic()
        while True:
            with app.app_context():
                state = get_db().execute(
                    "SELECT status,pause_requested,cancel_requested,torrent_stop_requested FROM download_job WHERE id=?",
                    (job_id,),
                ).fetchone()
            if not state or state["cancel_requested"] or state["status"] in {"cancelled", "cancelling"}:
                raise DownloadCancelled("İndirme iptal edildi.")
            want_pause = bool(state["pause_requested"] or state["status"] == "paused")
            if want_pause != paused:
                handle.pause() if want_pause else handle.resume()
                paused = want_pause
            if paused:
                time.sleep(.3)
                continue
            status = handle.status()
            if status.errc.value():
                raise ValueError("Torrent hatası: " + status.errc.message())
            alerts = session.pop_alerts()
            now = time.monotonic()
            for alert in alerts:
                if isinstance(alert, lt.tracker_error_alert):
                    # Tracker URLs can contain private passkeys. Store only the error code message.
                    tracker_error = alert.error.message()[:160]
                    if "certificate" in tracker_error.lower() and len(tls_checks) < 5:
                        tracker_url = alert.tracker_url()
                        if tracker_url not in tls_checks:
                            tls_checks[tracker_url] = _tracker_tls_check(tracker_url)
                        tls_result = tls_checks[tracker_url]
            if not selected and status.has_metadata:
                videos, priorities = select(handle.torrent_file())
                handle.prioritize_files(priorities)
                handle.set_upload_mode(False)
                handle.resume()
                selected = True
                time.sleep(.3)
                continue
            if not selected and now - started > 600:
                raise ValueError("Torrent bilgisi alınamadı. Magnet bağlantısını ve eşleri kontrol edin.")
            if selected and status.is_finished and status.total_wanted > 0:
                minutes = int(row["torrent_seed_minutes"] or 0)
                if seed_started is None:
                    seed_started = now
                    _update(app, job_id, torrent_seeding=1, progress=100, speed="Paylaşılıyor", eta_seconds=0)
                if minutes <= 0 or state["torrent_stop_requested"] or now - seed_started >= minutes * 60:
                    handle.pause()
                    session.pause()
                    break
            if selected and not status.num_peers and now - last_announce >= 90:
                handle.force_reannounce()
                last_announce = now
            if selected and seed_started is None and now - last_update >= 2:
                rate = _format_rate(status.download_rate)
                speed = f"{rate} · Eş: {status.num_peers} · Seed: {status.num_seeds}"
                if not status.num_peers:
                    speed = "0 B/s · Eş bekleniyor · Seed: 0"
                values = dict(progress=min(99.9, status.progress * 100), speed=speed,
                              downloaded_bytes=status.total_wanted_done, eta_seconds=None)
                if now - last_report >= 10:
                    report = [
                        f"Durum: {status.state}",
                        f"Bağlı eş: {status.num_peers}",
                        f"Bağlı seed: {status.num_seeds}",
                        f"İnen bayt: {status.total_wanted_done} / {status.total_wanted}",
                        f"Yalnızca gönderme modu: {'Açık' if status.upload_mode else 'Kapalı'}",
                        f"Takipçi hatası: {tracker_error or 'Bildirilmedi'}",
                        f"TLS kontrolü: {tls_result or 'Yapılmadı'}",
                        f"Geçen süre: {int(now - started)} sn",
                    ]
                    if not status.num_peers:
                        report.append("Eş bağlantısı yok. Kaynağın seed ve takipçi erişimini kontrol edin.")
                    values["error_report"] = "\n".join(report)
                    last_report = now
                _update(app, job_id, **values)
                last_update = now
            time.sleep(.3)
        # Flush verified pieces before moving the selected file.
        handle.flush_cache()
        deadline = time.monotonic() + 20
        flushed = False
        while time.monotonic() < deadline:
            if any(isinstance(a, lt.cache_flushed_alert) for a in session.pop_alerts()):
                flushed = True
                break
            time.sleep(.1)
        if not flushed:
            raise ValueError("Torrent dosyası diske yazılamadı. Yeniden deneyin.")
        for _, path, size, _ in videos:
            if not path.is_file() or path.is_symlink() or path.stat().st_size != size:
                raise ValueError("İndirilen video dosyası bulunamadı veya eksik.")
        outputs, manifest_entries = [], []
        for _, path, size, number in videos:
            stem = f"S{season:02d}E{number:02d}" if number is not None else _safe_component(path.stem)
            destination = _unique_path(target_dir / f"{stem} [job{job_id}]{path.suffix.lower()}")
            path.replace(destination)
            outputs.append((destination, number))
            manifest_entries.append({"name": destination.name, "number": number, "size": size})
        import json
        manifest = _manifest_path(target_dir, job_id)
        temporary_manifest = manifest.with_suffix(".tmp")
        temporary_manifest.write_text(json.dumps(manifest_entries, ensure_ascii=False), encoding="utf-8")
        temporary_manifest.replace(manifest)
        shutil.rmtree(stage, ignore_errors=True)
        return outputs
    finally:
        session.pause()
        if handle is not None:
            session.remove_torrent(handle)
        _update(app, job_id, torrent_seeding=0, torrent_stop_requested=0)

def _compatibility_streams(path):
    """Select a real video stream, excluding cover art and invalid dimensions."""
    import json
    import subprocess

    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)],
            capture_output=True, text=True, timeout=60, check=True,
        )
        data = json.loads(result.stdout)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise ValueError("Video bilgileri okunamadı. FFmpeg ve FFprobe kurulumunu kontrol edin.") from error
    streams = data.get("streams", [])
    videos = [
        stream for stream in streams
        if stream.get("codec_type") == "video"
        and int(stream.get("width") or 0) > 0 and int(stream.get("height") or 0) > 0
        and not any(stream.get("disposition", {}).get(key)
                    for key in ("attached_pic", "timed_thumbnails", "still_image"))
    ]
    if not videos:
        raise ValueError("Oynatılabilir video akışı bulunamadı. Orijinal torrent dosyası korundu.")
    video = max(videos, key=lambda stream: (
        stream.get("codec_name") not in {"mjpeg", "png", "jpeg2000", "bmp", "webp"},
        bool(stream.get("disposition", {}).get("default")),
        int(stream["width"]) * int(stream["height"]),
    ))
    return video, [s for s in streams if s.get("codec_type") == "audio"], [
        s for s in streams if s.get("codec_type") == "subtitle"
        and s.get("codec_name") in {"subrip", "ass", "ssa", "webvtt", "mov_text", "text"}
    ], data.get("format", {})


def clean_for_compatibility(app, row, source):
    """Create an MP4 for external panels; retain the downloaded original."""
    import signal
    import subprocess
    import uuid
    from .downloader import (
        DownloadCancelled, _safe_report, _unique_path, _update,
        _wait_job_control, _signal_process_group,
    )

    source = Path(source)
    job_id = int(row["id"])
    backups = source.parent / ".selo-torrent-originals"
    if source.suffix.lower() == ".mp4" and backups.is_dir() and any(
        item.is_file() and item.stem == source.stem for item in backups.iterdir()
    ):
        return source
    video, audio, subtitles, info = _compatibility_streams(source)
    destination = source.with_suffix(".mp4")
    if destination != source:
        destination = _unique_path(destination)
    temporary = source.parent / (".selo-clean-" + uuid.uuid4().hex + ".mp4")
    command = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-n",
               "-i", str(source), "-map", "0:" + str(video["index"])]
    for stream in audio + subtitles:
        command += ["-map", "0:" + str(stream["index"])]
    if video.get("codec_name") == "h264":
        command += ["-c:v", "copy"]
    else:
        command += ["-c:v", "libx264", "-preset", "fast", "-crf", "20", "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2", "-pix_fmt", "yuv420p"]
    if audio:
        command += ["-c:a", "copy" if all(s.get("codec_name") == "aac" for s in audio) else "aac"]
    if subtitles:
        command += ["-c:s", "mov_text"]
    command += ["-map_metadata", "-1", "-movflags", "+faststart", "-progress", "pipe:1",
                "-nostats", str(temporary)]
    process = None
    lines = []
    try:
        _wait_job_control(app, job_id)
        _update(app, job_id, progress=99, speed="Uyumlu MP4 hazırlanıyor", eta_seconds=None)
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                   text=True, encoding="utf-8", errors="replace", start_new_session=True)
        _update(app, job_id, process_pid=process.pid)
        try:
            duration = float(info.get("duration") or 0)
        except (ValueError, TypeError):
            duration = 0
        assert process.stdout is not None
        for line in process.stdout:
            _wait_job_control(app, job_id, process.pid)
            key, _, value = line.strip().partition("=")
            if key == "out_time_us" and duration > 0:
                try:
                    progress = min(99.9, 99 + max(0, int(value)) / 1000000 / duration * 0.9)
                    _update(app, job_id, progress=progress)
                except ValueError:
                    pass
            elif not key or not value:
                lines.append(line.rstrip())
        if process.wait() or not temporary.is_file() or not temporary.stat().st_size:
            raise ValueError("MP4 hazırlanamadı. Orijinal dosya korundu. " + _safe_report(lines)[-500:])
        _compatibility_streams(temporary)
        _wait_job_control(app, job_id)
        backups.mkdir(exist_ok=True)
        backup = _unique_path(backups / source.name)
        source.replace(backup)
        try:
            temporary.replace(destination)
        except OSError:
            backup.replace(source)
            raise
        return destination
    except DownloadCancelled:
        raise
    except OSError as error:
        raise ValueError("MP4 hazırlanamadı. Disk alanını ve FFmpeg kurulumunu kontrol edin.") from error
    finally:
        if process and process.poll() is None:
            try:
                _signal_process_group(process.pid, signal.SIGCONT)
                _signal_process_group(process.pid, signal.SIGTERM)
                process.wait(timeout=5)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    _signal_process_group(process.pid, signal.SIGKILL)
                    process.wait(timeout=5)
                except (OSError, subprocess.TimeoutExpired):
                    pass
        temporary.unlink(missing_ok=True)
        _update(app, job_id, process_pid=None)
