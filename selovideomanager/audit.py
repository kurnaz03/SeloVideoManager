"""Administrative mutation audit trail. Only explicitly allowed fields are captured."""
import json
import re
import sqlite3

from flask import Blueprint, current_app, g, message_flashed, render_template, request
from flask_login import current_user, login_required
from . import get_db
from .error_center import redact

bp = Blueprint("audit", __name__, url_prefix="/audit")
# Identifier and column names are constants; URLs, credentials and free-form logs are excluded.
RESOURCES = {
    "movies": {"movie_id": ("movie", "title category_id release_year"),
               "category_id": ("movie_category", "name")},
    "series": {"series_id": ("tv_series", "name category_id broadcast_channel"),
               "category_id": ("series_category", "name")},
    "tv_channels": {"channel_id": ("tv_channel", "name category_id enabled"),
                    "category_id": ("tv_category", "name")},
    "vod_channels": {"channel_id": ("vod_live_channel", "name category_id enabled"),
                     "category_id": ("live_channel_category", "name")},
    "radio_live": {"channel_id": ("radio_live_channel", "name category_id enabled"),
                   "category_id": ("radio_live_category", "name")},
    "balance": {"server_id": ("balance_server", "name agent_enabled")},
    "downloader": {"job_id": ("download_job", "status priority movie_title")},
    "transcodes": {"job_id": ("transcode_job", "status priority"),
                   "profile_id": ("transcode_profile", "name")},
    "customers": {"user_id": ("media_user", "username active expires_at max_concurrent_streams")},
    "bouquets": {"bouquet_id": ("bouquet", "name")},
    "packages": {"package_id": ("service_package", "name")},
}
LABELS = {"backups": "Yedekleme", "main": "Panel", "movies": "Filmler", "series": "Diziler", "tv_channels": "TV",
          "vod_channels": "VOD Channels", "radio_live": "Radyo", "balance": "Sunucular",
          "downloader": "İndirici", "transcodes": "Dönüştürme", "customers": "Kullanıcılar",
          "bouquets": "Bouquetler", "packages": "Paketler"}
ACTIONS = {"restore": "Geri yükle", "create": "Oluştur", "create_job": "İş oluştur", "edit": "Düzenle",
           "delete": "Sil", "delete_movie": "Film sil", "start": "Başlat", "stop": "Durdur",
           "updates": "Güncelleme", "settings": "Ayarlar", "servers": "Sunucu ayarları",
           "storage": "Depolama", "server_save": "Sunucu kaydet", "server_delete": "Sunucu sil",
           "server_agent_update": "Ajan güncelle", "job_action": "İş işlemi"}


def init_db(app):
    with sqlite3.connect(app.config["DATABASE_PATH"]) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS admin_audit (
            id INTEGER PRIMARY KEY AUTOINCREMENT, actor TEXT NOT NULL, module TEXT NOT NULL,
            action TEXT NOT NULL, resource TEXT NOT NULL DEFAULT '', outcome TEXT NOT NULL,
            changes TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
        db.execute("CREATE INDEX IF NOT EXISTS idx_admin_audit_date ON admin_audit(created_at,id)")
        db.execute("CREATE TABLE IF NOT EXISTS audit_system_seen (event_key TEXT PRIMARY KEY)")


def snapshot(resource):
    if not resource:
        return None
    table, fields, rid = resource
    db = get_db()
    columns = {r["name"] for r in db.execute("PRAGMA table_info(" + table + ")")}
    selected = [field for field in fields.split() if field in columns]
    if not selected or "id" not in columns:
        return None
    row = db.execute("SELECT " + ",".join(selected) + " FROM " + table + " WHERE id=?", (rid,)).fetchone()
    if not row:
        return None
    return {key: redact(str(row[key]))[:200] if isinstance(row[key], str) else row[key] for key in selected}


def install(app):
    init_db(app)

    @app.before_request
    def before():
        endpoint = request.endpoint or ""
        if request.method not in ("POST", "PUT", "PATCH", "DELETE") or not current_user.is_authenticated:
            return
        if endpoint.startswith("audit.") or "/api/" in request.path or not endpoint:
            return
        module, _, action = endpoint.partition(".")
        if module not in LABELS:
            return
        resource = None
        for key, spec in RESOURCES.get(module, {}).items():
            value = (request.view_args or {}).get(key)
            if isinstance(value, int):
                resource = (*spec, value)
                break
        g.audit_data = {"actor": str(current_user.username)[:100], "module": module, "action": action,
                        "resource": resource, "before": snapshot(resource)}
        g.audit_failed = False

    def flash_signal(sender, message, category, **extra):
        if category in ("error", "danger", "alert-danger") and hasattr(g, "audit_data"):
            g.audit_failed = True
    message_flashed.connect(flash_signal, app, weak=False)

    @app.after_request
    def after(response):
        if request.endpoint == "main.update_status" and response.is_json:
            status = (response.get_json(silent=True) or {}).get("status") or {}
            if isinstance(status, dict) and status.get("stage") in ("complete", "failed"):
                version = str(status.get("version") or "")
                if re.fullmatch(r"\d+\.\d+\.\d+", version):
                    key = "update:" + version + ":" + status["stage"] + ":" + str(status.get("updated_at", ""))[:30]
                    try:
                        db = get_db()
                        if db.execute("INSERT OR IGNORE INTO audit_system_seen(event_key) VALUES(?)", (key,)).rowcount:
                            db.execute("INSERT INTO admin_audit(actor,module,action,resource,outcome) VALUES(?,?,?,?,?)",
                                       ("Sistem", "main", "updates", "v" + version, status["stage"]))
                        db.commit()
                    except sqlite3.Error:
                        get_db().rollback()
                        current_app.logger.exception("Güncelleme geçmişi kaydedilemedi")
        data = g.get("audit_data")
        if not data:
            return response
        try:
            failed = response.status_code >= 400 or g.get("audit_failed", False)
            if response.is_json and (response.content_length or 0) < 65536:
                payload = response.get_json(silent=True)
                if isinstance(payload, dict) and (payload.get("ok") is False or payload.get("error")):
                    failed = True
            db = get_db()
            if db.in_transaction:
                db.rollback()
            resource = data["resource"]
            before_value = data["before"]
            after_value = snapshot(resource)
            changes = {}
            if before_value != after_value:
                changes = {"before": before_value, "after": after_value}
            label = resource[0] + " #" + str(resource[2]) if resource else ""
            db = get_db()
            db.execute("INSERT INTO admin_audit(actor,module,action,resource,outcome,changes) VALUES(?,?,?,?,?,?)",
                       (data["actor"], data["module"], data["action"], label,
                        "hata" if failed else "istek işlendi", json.dumps(changes, ensure_ascii=False)))
            db.execute("""DELETE FROM admin_audit WHERE id IN
                (SELECT id FROM admin_audit ORDER BY id DESC LIMIT -1 OFFSET 5000)""")
            db.commit()
        except sqlite3.Error:
            get_db().rollback()
            current_app.logger.exception("İşlem geçmişi kaydedilemedi")
        return response


@bp.get("/")
@login_required
def index():
    db = get_db()
    actor = request.args.get("actor", "")[:100]
    module = request.args.get("module", "")
    action = request.args.get("action", "")[:80]
    day = request.args.get("day", "")
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
        day = ""
    where, params = ["1=1"], []
    for field, value in (("actor",actor), ("module",module), ("action",action)):
        if value:
            where.append(field + "=?")
            params.append(value)
    if day:
        where.append("date(created_at)=?")
        params.append(day)
    try:
        page = max(1, int(request.args.get("page", 1)))
    except ValueError:
        page = 1
    clause = " WHERE " + " AND ".join(where)
    total = db.execute("SELECT count(*) FROM admin_audit" + clause, params).fetchone()[0]
    pages = max(1, (total + 49)//50)
    page = min(page, pages)
    rows = db.execute("SELECT * FROM admin_audit" + clause + " ORDER BY id DESC LIMIT 50 OFFSET ?",
                      params + [(page-1)*50]).fetchall()
    entries = []
    for row in rows:
        item = dict(row)
        item["changes"] = json.loads(item["changes"])
        item["module_label"] = LABELS.get(item["module"], item["module"])
        item["action_label"] = ACTIONS.get(item["action"], item["action"])
        entries.append(item)
    return render_template("audit.html", entries=entries, modules=LABELS, actor=actor, module=module,
                           action=action, day=day, page=page, pages=pages, total=total)


@bp.get("/jobs")
@login_required
def jobs():
    db = get_db()
    downloads = db.execute("""SELECT id,movie_title,status,created_at,updated_at FROM download_job
                              ORDER BY id DESC LIMIT 100""").fetchall()
    transcodes = db.execute("""SELECT id,status,created_at,updated_at FROM transcode_job
                               ORDER BY id DESC LIMIT 100""").fetchall()
    return render_template("audit_jobs.html", downloads=downloads, transcodes=transcodes)
