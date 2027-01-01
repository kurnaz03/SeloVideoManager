"""Server health snapshots, retained independently of dashboard visits."""
import json
import shutil
import subprocess
import threading
import time
from datetime import datetime, timedelta, timezone

from flask import Blueprint, current_app, jsonify, render_template, request
from flask_login import login_required

from . import get_db
from .error_center import safe_record

bp = Blueprint("system_health", __name__, url_prefix="/system-health")
_started = False
_lock = threading.Lock()
METRICS = ("load_percent", "ram_percent", "disk_percent", "rx_mbps", "tx_mbps")


def init_db(app):
    import sqlite3
    with sqlite3.connect(app.config["DATABASE_PATH"]) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS health_sample (
            server_id INTEGER NOT NULL, minute TEXT NOT NULL, name TEXT NOT NULL,
            data TEXT NOT NULL, PRIMARY KEY(server_id,minute))""")
        db.execute("""CREATE TABLE IF NOT EXISTS health_tick (
            minute TEXT PRIMARY KEY)""")
        db.execute("""CREATE TABLE IF NOT EXISTS health_agent_status (
            server_id INTEGER PRIMARY KEY, ffmpeg INTEGER NOT NULL, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
        db.execute("""CREATE TABLE IF NOT EXISTS health_alert (
            server_id INTEGER NOT NULL, code TEXT NOT NULL, message TEXT NOT NULL,
            PRIMARY KEY(server_id,code))""")


def _now():
    return datetime.now(timezone.utc)


def _stamp(dt):
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _tools():
    ffmpeg = shutil.which("ffmpeg")
    gpu = shutil.which("nvidia-smi")
    gpu_name = ""
    if gpu:
        try:
            result = subprocess.run([gpu, "--query-gpu=name", "--format=csv,noheader"],
                                    capture_output=True, text=True, timeout=4, check=False)
            if result.returncode == 0:
                gpu_name = result.stdout.strip()[:160]
        except (OSError, subprocess.TimeoutExpired):
            pass
    return bool(ffmpeg), gpu_name


def _sample(app):
    from .routes import _server_metrics
    with app.app_context():
        db = get_db()
        now = _now()
        minute = _stamp(now.replace(second=0, microsecond=0))
        # Claim this minute across Gunicorn workers before collecting metrics.
        if not db.execute("INSERT OR IGNORE INTO health_tick(minute) VALUES(?)", (minute,)).rowcount:
            db.rollback()
            return
        db.commit()
        main = _server_metrics()
        ffmpeg, gpu = _tools()
        cores = main.get("cpu_cores") or 1
        data = {"online": True, "load_percent": round(main["load_1m"] * 100 / cores, 1)
                if main.get("load_1m") is not None else None,
                "ram_percent": main.get("ram_used_percent"), "disk_percent": main.get("disk_used_percent"),
                "rx_mbps": main.get("network_rx_mbps"), "tx_mbps": main.get("network_tx_mbps"),
                "ffmpeg": ffmpeg, "gpu": gpu, "gpu_status": "detected" if gpu else "unknown"}
        samples = [(0, main.get("hostname") or "Ana sunucu", data)]
        agent_tools = {r["server_id"]: bool(r["ffmpeg"]) for r in db.execute("SELECT * FROM health_agent_status")}
        for row in db.execute("SELECT * FROM balance_server WHERE agent_enabled=1 ORDER BY id"):
            online = bool(row["last_seen_at"] and row["last_seen_at"] >= _stamp(now - timedelta(seconds=45))
                          and row["last_status"] == "online")
            total, free = row["disk_total_gib"], row["disk_free_gib"]
            values = {"online": online,
                      "load_percent": round(row["load_1m"] * 100 / row["cpu_cores"], 1)
                      if online and row["load_1m"] is not None and row["cpu_cores"] else None,
                      "ram_percent": row["ram_used_percent"] if online else None,
                      "disk_percent": round((total-free)*100/total, 1) if online and total and free is not None else None,
                      "rx_mbps": row["network_rx_mbps"] if online else None,
                      "tx_mbps": row["network_tx_mbps"] if online else None,
                      "ffmpeg": agent_tools.get(row["id"]) if online else None, "gpu": row["gpu_name"] if online else "",
                      "gpu_status": row["gpu_status"] if online else "offline"}
            samples.append((row["id"], row["name"], values))
        for sid, name, values in samples:
            db.execute("INSERT OR REPLACE INTO health_sample VALUES(?,?,?,?)",
                       (sid, minute, name, json.dumps(values)))
            alerts = {}
            if not values["online"]:
                alerts["offline"] = "Ajan çevrimdışı veya ölçüm gecikmiş."
            else:
                for key, label in (("load_percent","Çekirdek başına yük"), ("ram_percent","RAM"), ("disk_percent","Disk")):
                    if values.get(key) is not None and values[key] >= 90:
                        alerts[key] = label + " %90 eşiğini aştı."
                if values.get("ffmpeg") is False:
                    alerts["ffmpeg"] = "FFmpeg bulunamadı."
                if str(values.get("gpu_status","")).lower() in ("failed","error","test_failed","install_failed"):
                    alerts["gpu"] = "GPU kontrolü başarısız."
            existing = {r["code"] for r in db.execute("SELECT code FROM health_alert WHERE server_id=?", (sid,))}
            for code, message in alerts.items():
                db.execute("INSERT OR REPLACE INTO health_alert VALUES(?,?,?)", (sid, code, message))
            for code in existing - set(alerts):
                db.execute("DELETE FROM health_alert WHERE server_id=? AND code=?", (sid, code))
            db.commit()
            for code in set(alerts) - existing:
                safe_record(db, "servers", alerts[code], name)
        cutoff = _stamp(now - timedelta(hours=25))
        db.execute("DELETE FROM health_sample WHERE minute < ?", (cutoff,))
        db.execute("DELETE FROM health_tick WHERE minute < ?", (cutoff,))
        db.execute("DELETE FROM health_alert WHERE server_id NOT IN (SELECT DISTINCT server_id FROM health_sample)")
        db.commit()


def ensure_worker(app):
    global _started
    if app.testing:
        return
    with _lock:
        if _started:
            return
        _started = True

    def loop():
        while True:
            try:
                _sample(app)
            except Exception:
                app.logger.exception("Sistem sağlığı ölçümü başarısız")
            time.sleep(60)
    threading.Thread(target=loop, name="system-health", daemon=True).start()


@bp.get("/")
@login_required
def index():
    return render_template("system_health.html")


@bp.get("/data")
@login_required
def data():
    db = get_db()
    cutoff = _stamp(_now() - timedelta(hours=24))
    rows = db.execute("SELECT * FROM health_sample WHERE minute >= ? ORDER BY minute", (cutoff,)).fetchall()
    servers = {}
    for row in rows:
        item = servers.setdefault(row["server_id"], {"id": row["server_id"], "name": row["name"], "samples": []})
        item["name"] = row["name"]
        item["samples"].append({"time": row["minute"].replace(" ", "T") + "Z", **json.loads(row["data"])})
    alerts = [dict(r) for r in db.execute("""SELECT a.*, coalesce((SELECT s.name FROM health_sample s
        WHERE s.server_id=a.server_id ORDER BY s.minute DESC LIMIT 1),'Sunucu') AS name
        FROM health_alert a ORDER BY a.server_id,a.code""")]
    return jsonify(servers=list(servers.values()), alerts=alerts)


@bp.get("/alerts")
@login_required
def alerts():
    rows = get_db().execute("""SELECT a.server_id,a.code,a.message,
        coalesce((SELECT s.name FROM health_sample s WHERE s.server_id=a.server_id
                  ORDER BY s.minute DESC LIMIT 1),'Sunucu') AS name
        FROM health_alert a ORDER BY a.server_id,a.code""").fetchall()
    return jsonify(alerts=[dict(row) for row in rows])
