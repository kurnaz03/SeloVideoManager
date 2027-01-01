"""SQLite backups and startup-time restore for the panel database."""
import json
import os
import re
import shutil
import signal
import sqlite3
import threading
import time
import uuid
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path

from flask import Blueprint, current_app, flash, redirect, render_template, request, send_file, url_for
from flask_login import login_required

try:
    import fcntl
except ImportError:
    fcntl = None

bp = Blueprint("backups", __name__, url_prefix="/backups")
NAME = re.compile(r"^(manual|auto|safety)-\d{8}T\d{6}Z-[a-f0-9]{12}\.sqlite$")
MAX_BYTES = 512 * 1024 * 1024
_started = False
_thread_lock = threading.Lock()
_local_lock = threading.Lock()


def folder(config):
    root = Path(config["DATABASE_PATH"]).resolve().parent
    dest = root / "backups"
    dest.mkdir(parents=True, exist_ok=True, mode=0o700)
    return dest


@contextmanager
def locked(directory):
    with _local_lock:
        with (directory / "backup.lock").open("a+b") as lock:
            if fcntl:
                fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                yield
            finally:
                if fcntl:
                    fcntl.flock(lock, fcntl.LOCK_UN)


def stamp():
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def path_for(directory, name):
    if not NAME.fullmatch(name or ""):
        raise ValueError("Geçersiz yedek adı.")
    path = directory / name
    if path.is_symlink() or not path.is_file():
        raise ValueError("Yedek bulunamadı.")
    return path


def validate(path, version):
    uri = path.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=15)) as db:
        if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise ValueError("Veritabanı bütünlük kontrolünü geçemedi.")
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"admin_user", "app_setting", "movie", "selovideo_backup_meta"} <= tables:
            raise ValueError("Bu dosya SeloVideoManager yedeği değil.")
        saved = db.execute("SELECT version FROM selovideo_backup_meta LIMIT 1").fetchone()
        def parts(v):
            if not re.fullmatch(r"\d+\.\d+\.\d+", str(v)):
                raise ValueError("Geçersiz yedek sürümü.")
            return tuple(map(int, str(v).split(".")))
        if not saved or parts(saved[0]) > parts(version):
            raise ValueError("Yedek panelden daha yeni bir sürüme ait.")


def create_backup(config, kind="manual"):
    directory = folder(config)
    name = kind + "-" + stamp() + "-" + uuid.uuid4().hex[:12] + ".sqlite"
    final = directory / name
    temp = directory / (name + ".tmp")
    try:
        # The SQLite backup API includes committed WAL data in a consistent snapshot.
        with closing(sqlite3.connect(config["DATABASE_PATH"], timeout=30)) as source:
            with closing(sqlite3.connect(temp, timeout=30)) as target:
                source.backup(target)
                target.execute("CREATE TABLE IF NOT EXISTS selovideo_backup_meta(version TEXT, created_at TEXT)")
                target.execute("DELETE FROM selovideo_backup_meta")
                target.execute("INSERT INTO selovideo_backup_meta VALUES(?,?)", (config["APP_VERSION"], stamp()))
                target.commit()
        os.chmod(temp, 0o600)
        validate(temp, config["APP_VERSION"])
        os.replace(temp, final)
        return final
    finally:
        temp.unlink(missing_ok=True)


def apply_pending(config):
    """Run before opening the application database, once across all workers."""
    directory = folder(config)
    pending = directory / "restore-pending.sqlite"
    result = directory / "restore-result.json"
    with locked(directory):
        if not pending.exists():
            return
        try:
            validate(pending, config["APP_VERSION"])
            safety = create_backup(config, "safety")
            # SQLite handles the destination transaction and existing WAL files.
            with closing(sqlite3.connect(pending.resolve().as_uri() + "?mode=ro", uri=True)) as source:
                with closing(sqlite3.connect(config["DATABASE_PATH"], timeout=30)) as target:
                    source.backup(target)
            result.write_text(json.dumps({"ok": True, "message": "Geri yükleme tamamlandı.",
                                          "safety": safety.name}), encoding="utf-8")
            pending.unlink()
        except Exception as error:
            result.write_text(json.dumps({"ok": False, "message": str(error)[:300]}), encoding="utf-8")
            os.replace(pending, directory / ("restore-failed-" + uuid.uuid4().hex + ".sqlite"))


def notify(app, key, title, message):
    from .notifications import publish
    from . import get_db
    try:
        with app.app_context():
            db = get_db()
            publish(db, key, "error" if "failed" in key else "backup", title, message)
            db.commit()
    except Exception:
        app.logger.exception("Yedek bildirimi yazılamadı")


def ensure_worker(app):
    global _started
    if app.testing:
        return
    with _thread_lock:
        if _started:
            return
        _started = True

    def loop():
        directory = folder(app.config)
        while True:
            try:
                with locked(directory):
                    today = datetime.now(timezone.utc).strftime("%Y%m%d")
                    if not any(directory.glob("auto-" + today + "T*.sqlite")):
                        path = create_backup(app.config, "auto")
                        # Keep seven daily automatic backups; manual and safety copies remain.
                        autos = sorted(directory.glob("auto-*.sqlite"), reverse=True)
                        for old in autos[7:]:
                            old.unlink(missing_ok=True)
                        notify(app, "backup:" + path.name, "Günlük yedek hazır", path.name)
                    result = directory / "restore-result.json"
                    if result.exists():
                        data = json.loads(result.read_text(encoding="utf-8"))
                        notify(app, "restore:" + str(result.stat().st_mtime) + ("" if data["ok"] else ":failed"),
                               "Geri yükleme sonucu", data["message"])
                        result.unlink(missing_ok=True)
            except Exception:
                app.logger.exception("Otomatik yedekleme başarısız")
                notify(app, "backup:failed:" + datetime.now(timezone.utc).strftime("%Y%m%d%H"),
                       "Yedekleme başarısız", "Yedekleme için servis günlüklerini ve disk alanını kontrol edin.")
            time.sleep(3600)
    threading.Thread(target=loop, name="panel-backup", daemon=True).start()


def master_pid():
    pid = os.getppid()
    proc = Path("/proc") / str(pid)
    project = Path(__file__).resolve().parent.parent
    try:
        command = (proc / "cmdline").read_bytes()
        cwd = Path(os.readlink(proc / "cwd")).resolve()
        if b"gunicorn" in command and cwd == project:
            return pid
    except OSError:
        pass
    raise ValueError("Geri yükleme için panel Gunicorn servisi üzerinden çalışmalıdır.")


def jobs_active(config):
    with closing(sqlite3.connect(config["DATABASE_PATH"])) as db:
        for table, states in (("download_job", ("queued","downloading","processing","running","paused","cancelling")),
                              ("transcode_job", ("queued","processing","paused","cancelling"))):
            if db.execute("SELECT 1 FROM " + table + " WHERE status IN (" +
                          ",".join("?" for _ in states) + ") LIMIT 1", states).fetchone():
                return True
    return False


@bp.get("/")
@login_required
def index():
    directory = folder(current_app.config)
    files = []
    for path in directory.iterdir():
        if NAME.fullmatch(path.name) and path.is_file() and not path.is_symlink():
            stat = path.stat()
            files.append({"name": path.name, "size": round(stat.st_size / 1024**2, 2), "kind": path.name.split("-")[0]})
    files.sort(key=lambda f: f["name"].split("-")[1], reverse=True)
    return render_template("backups.html", files=files, pending=(directory / "restore-pending.sqlite").exists())


@bp.post("/create")
@login_required
def create():
    try:
        directory = folder(current_app.config)
        with locked(directory):
            path = create_backup(current_app.config)
        notify(current_app._get_current_object(), "backup:" + path.name, "Yedek hazır", path.name)
        flash("Manuel yedek oluşturuldu.", "success")
    except (OSError, sqlite3.Error, ValueError):
        current_app.logger.exception("Manuel yedekleme başarısız")
        flash("Yedek oluşturulamadı. Disk alanını ve servis günlüklerini kontrol edin.", "error")
    return redirect(url_for("backups.index"))


@bp.get("/download/<name>")
@login_required
def download(name):
    try:
        path = path_for(folder(current_app.config), name)
    except ValueError:
        flash("Yedek bulunamadı.", "error")
        return redirect(url_for("backups.index"))
    response = send_file(path, as_attachment=True, download_name=path.name, mimetype="application/octet-stream")
    response.headers["Cache-Control"] = "no-store"
    return response


@bp.post("/restore")
@login_required
def restore():
    if request.form.get("confirm") != "yes":
        flash("Geri yükleme onayı gerekli.", "error")
        return redirect(url_for("backups.index"))
    config = current_app.config
    directory = folder(config)
    pending = directory / "restore-pending.sqlite"
    temp = directory / ("upload-" + uuid.uuid4().hex + ".tmp")
    try:
        pid = master_pid()
        with locked(directory):
            if pending.exists():
                raise ValueError("Bir geri yükleme zaten bekliyor.")
            if jobs_active(config):
                raise ValueError("Etkin indirme veya dönüştürme işlerini önce durdurun.")
            upload = request.files.get("backup_file")
            if upload and upload.filename:
                size = 0
                with temp.open("xb") as out:
                    while True:
                        chunk = upload.stream.read(1024 * 1024)
                        if not chunk:
                            break
                        size += len(chunk)
                        if size > MAX_BYTES:
                            raise ValueError("Yedek 512 MiB sınırını aşıyor.")
                        out.write(chunk)
            else:
                source = path_for(directory, request.form.get("name", ""))
                shutil.copyfile(source, temp)
            os.chmod(temp, 0o600)
            validate(temp, config["APP_VERSION"])
            os.replace(temp, pending)
        # systemd restarts the Gunicorn master, then apply_pending restores before DB initialization.
        def restart():
            try:
                proc = Path("/proc") / str(pid)
                if b"gunicorn" in (proc / "cmdline").read_bytes():
                    os.kill(pid, signal.SIGKILL)
            except OSError:
                current_app.logger.exception("Servis yeniden başlatılamadı")
        app = current_app._get_current_object()
        def restart_service():
            with app.app_context():
                restart()
        threading.Timer(2, restart_service).start()
        flash("Geri yükleme sıraya alındı. Panel kısa süre yeniden başlayacak.", "info")
    except (OSError, sqlite3.Error, ValueError) as error:
        flash("Geri yükleme hazırlanamadı: " + str(error)[:200], "error")
    finally:
        temp.unlink(missing_ok=True)
    return redirect(url_for("backups.index"))


def install_upload_limit(app):
    @app.before_request
    def limit_restore_upload():
        if request.endpoint == "backups.restore":
            request.max_content_length = MAX_BYTES + 2 * 1024 * 1024
