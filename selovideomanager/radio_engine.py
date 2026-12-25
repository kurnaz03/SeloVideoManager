"""Supervise radio encoders in one Gunicorn worker per host."""
import fcntl
import os
import re
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import get_db, radio_health, radio_schedule

_guard = threading.Lock()
_started = False
_processes = {}
_retry = {}


def stream_root(database):
    return Path(database).parent / "radio-hls"


def _stop(channel_id):
    entry = _processes.pop(channel_id, None)
    if not entry:
        return
    process, log, _started_at, _revision = entry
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


def _status(db, cid, state, error="", log_tail=""):
    radio_health.set_state(db, cid, state, error, log_tail)


def _tick(app):
    db = get_db()
    radio_health.tick(db)
    radio_schedule.apply(db)
    rows = db.execute("""SELECT c.id,c.revision,t.filename FROM radio_live_channel c
        JOIN radio_loop_template t ON t.id=COALESCE(c.scheduled_template_id,c.template_id) WHERE c.enabled=1 AND c.stream_server_id IS NULL""").fetchall()
    active = {r["id"]: r for r in rows}
    root = stream_root(app.config["DATABASE_PATH"])
    for cid in list(_processes):
        entry = _processes[cid]
        if cid not in active or entry[3] != active[cid]["revision"]:
            _stop(cid)
    for row in db.execute("SELECT id FROM radio_live_channel WHERE enabled=0 AND stream_server_id IS NULL AND state!='stopped'").fetchall():
        _status(db, row["id"], "stopped")
    for row in db.execute("""SELECT id FROM radio_live_channel WHERE enabled=1 AND stream_server_id IS NOT NULL
            AND agent_seen_at IS NOT NULL AND datetime(agent_seen_at)<datetime('now','-90 seconds')""").fetchall():
        _status(db, row["id"], "error", "Balance ajanından yanıt alınamıyor.")
    for cid, row in active.items():
        out = root / str(cid)
        entry = _processes.get(cid)
        if entry:
            process, log, started, _revision = entry
            playlist = out / "index.m3u8"
            try:
                age = time.time() - playlist.stat().st_mtime
            except OSError:
                age = None
            elapsed = time.monotonic() - started
            if process.poll() is not None or (age is None and elapsed > 1800) or (
                    age is not None and age > 30 and elapsed > 60):
                _stop(cid)
                try:
                    with (out / "encoder.log").open("rb") as f:
                        f.seek(0, 2)
                        f.seek(max(0, f.tell() - 1500))
                        detail = f.read().decode("utf-8", "replace").strip()
                except OSError:
                    detail = ""
                _status(db, cid, "error", detail or "HLS yayını yanıt vermedi.", detail)
                _retry[cid] = time.monotonic() + 15
            else:
                _status(db, cid, "live" if age is not None and age <= 30 else "starting")
                continue
        if time.monotonic() < _retry.get(cid, 0):
            continue
        try:
            out.mkdir(parents=True, exist_ok=True)
            for path in out.iterdir():
                if re.fullmatch(r"seg_\d+\.ts(?:\.tmp)?|index\.m3u8(?:\.tmp)?", path.name):
                    path.unlink(missing_ok=True)
            log = (out / "encoder.log").open("wb", buffering=0)
            video = Path(app.config["DATABASE_PATH"]).parent / "radio-loops" / row["filename"]
            command = [sys.executable, "-m", "selovideomanager.radio_stream_worker",
                       str(os.getpid()), str(app.config["DATABASE_PATH"]), str(cid), str(video), str(out)]
            try:
                process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=log,
                                           stderr=subprocess.STDOUT, start_new_session=True)
            except Exception:
                log.close()
                raise
            _processes[cid] = (process, log, time.monotonic(), row["revision"])
            _status(db, cid, "starting")
        except OSError:
            _status(db, cid, "error", "Yayın işlemi başlatılamadı.")
            _retry[cid] = time.monotonic() + 15


def _monitor(app):
    lock = Path(app.config["DATABASE_PATH"]).parent / ".radio-live.lock"
    while True:
        try:
            with lock.open("a") as lease:
                try:
                    fcntl.flock(lease.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    time.sleep(2)
                    continue
                try:
                    while True:
                        try:
                            with app.app_context():
                                _tick(app)
                        except Exception:
                            app.logger.exception("Radyo izleyicisi hata verdi")
                        time.sleep(2)
                finally:
                    for cid in list(_processes):
                        _stop(cid)
        except OSError:
            app.logger.exception("Radyo izleyici kilidi açılamadı")
            time.sleep(5)


def ensure_worker(app):
    global _started
    with _guard:
        if _started:
            return
        _started = True
        threading.Thread(target=_monitor, args=(app,), name="radio-live-monitor", daemon=True).start()
