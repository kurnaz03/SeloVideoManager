"""Import and browse large M3U catalogs for the downloader."""
import re
import threading
import time
import urllib.request
import uuid
from urllib.parse import urlsplit

from flask import Blueprint, current_app, jsonify, request
from flask_login import login_required

from . import get_db

bp = Blueprint("m3u_catalog", __name__, url_prefix="/m3u")
MAX_ITEMS = 100_000
MAX_BYTES = 128 * 1024 * 1024
MAX_LINE = 64 * 1024


def _schema(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS m3u_catalog_state (
            id INTEGER PRIMARY KEY CHECK(id = 1),
            active_generation TEXT NOT NULL DEFAULT '',
            importing_generation TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'idle',
            count INTEGER NOT NULL DEFAULT 0,
            progress INTEGER NOT NULL DEFAULT 0,
            truncated INTEGER NOT NULL DEFAULT 0,
            error TEXT NOT NULL DEFAULT '',
            updated_at INTEGER NOT NULL DEFAULT 0
        );
        INSERT OR IGNORE INTO m3u_catalog_state(id) VALUES (1);
        CREATE TABLE IF NOT EXISTS m3u_catalog_item (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            generation TEXT NOT NULL,
            name TEXT NOT NULL,
            group_name TEXT NOT NULL DEFAULT '',
            kind TEXT NOT NULL DEFAULT 'unknown',
            url TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_m3u_catalog_generation
          ON m3u_catalog_item(generation, id);
    """)


def _entry_info(line):
    # Find the separator outside quoted EXTINF attributes.
    quoted = False
    for pos, char in enumerate(line):
        if char == '"':
            quoted = not quoted
        elif char == "," and not quoted:
            name = line[pos + 1:].strip()[:500]
            break
    else:
        name = ""
    match = re.search(r'\bgroup-title="([^"]*)"', line, re.I)
    return name, (match.group(1).strip()[:250] if match else "")


def _kind(name, url):
    path = urlsplit(url).path.lower()
    if "/series/" in path or re.search(r'\bs\d{1,3}\s*e\d{1,4}\b|\b\d{1,3}x\d{1,4}\b', name, re.I):
        return "series"
    if "/movie/" in path:
        return "movie"
    return "unknown"


def _entries(stream):
    from .downloader import _valid_direct_url
    name = group = ""
    consumed = 0
    while True:
        raw = stream.readline(MAX_LINE + 1)
        if not raw:
            break
        consumed += len(raw)
        if len(raw) > MAX_LINE or consumed > MAX_BYTES:
            raise ValueError("M3U dosyası satır veya boyut sınırını aştı.")
        line = raw.decode("utf-8-sig", errors="replace").strip()
        if line.upper().startswith("#EXTINF:"):
            name, group = _entry_info(line)
        elif line and not line.startswith("#"):
            if _valid_direct_url(line):
                title = name or urlsplit(line).path.rsplit("/", 1)[-1] or "İçerik"
                yield title[:500], group, _kind(title, line), line
            name = group = ""


def _import(app, url, generation):
    from .downloader import _validate_public_url, _PublicRedirectHandler
    with app.app_context():
        db = get_db()
        count = 0
        truncated = False
        try:
            _validate_public_url(url)
            opener = urllib.request.build_opener(
                urllib.request.ProxyHandler({}), _PublicRedirectHandler()
            )
            req = urllib.request.Request(url, headers={"User-Agent": "SeloVideoManager/1.0"})
            batch = []
            with opener.open(req, timeout=30) as response:
                length = response.headers.get("Content-Length")
                if length and length.isdigit() and int(length) > MAX_BYTES:
                    raise ValueError("M3U dosyası 128 MB sınırını aşıyor.")
                for entry in _entries(response):
                    if count >= MAX_ITEMS:
                        truncated = True
                        break
                    batch.append((generation, *entry))
                    count += 1
                    if len(batch) >= 500:
                        db.executemany(
                            "INSERT INTO m3u_catalog_item(generation,name,group_name,kind,url) VALUES(?,?,?,?,?)",
                            batch,
                        )
                        db.execute(
                            "UPDATE m3u_catalog_state SET progress=?, updated_at=? WHERE id=1 AND importing_generation=?",
                            (count, int(time.time()), generation),
                        )
                        db.commit()
                        batch.clear()
                if batch:
                    db.executemany(
                        "INSERT INTO m3u_catalog_item(generation,name,group_name,kind,url) VALUES(?,?,?,?,?)", batch
                    )
            if not count:
                raise ValueError("Listede geçerli HTTP veya HTTPS içerik bağlantısı bulunamadı.")
            changed = db.execute(
                """UPDATE m3u_catalog_state SET active_generation=?, importing_generation='',
                   status='ready', count=?, progress=?, truncated=?, error='', updated_at=?
                   WHERE id=1 AND importing_generation=?""",
                (generation, count, count, int(truncated), int(time.time()), generation),
            ).rowcount
            if changed:
                db.execute("DELETE FROM m3u_catalog_item WHERE generation != ?", (generation,))
            else:
                db.execute("DELETE FROM m3u_catalog_item WHERE generation = ?", (generation,))
            db.commit()
        except Exception as error:
            db.rollback()
            db.execute("DELETE FROM m3u_catalog_item WHERE generation = ?", (generation,))
            message = str(error) if isinstance(error, ValueError) else "M3U bağlantısı okunamadı. Adresi ve sunucu erişimini kontrol edin."
            db.execute(
                """UPDATE m3u_catalog_state SET importing_generation='', status='error', error=?, updated_at=?
                   WHERE id=1 AND importing_generation=?""",
                (message, int(time.time()), generation),
            )
            db.commit()
            app.logger.warning("M3U catalog import failed (%s)", type(error).__name__)


@bp.post("/import")
@login_required
def import_catalog():
    from .downloader import _valid_direct_url
    data = request.get_json(silent=True) or {}
    url = data.get("url", "")
    url = url.strip() if isinstance(url, str) else ""
    if not _valid_direct_url(url):
        return jsonify(error="Geçerli bir HTTP veya HTTPS M3U bağlantısı girin."), 400
    db = get_db()
    _schema(db)
    generation = uuid.uuid4().hex
    now = int(time.time())
    # Only one importer may own the catalog at a time. Recover abandoned imports.
    changed = db.execute(
        """UPDATE m3u_catalog_state SET importing_generation=?, status='loading', progress=0,
           error='', updated_at=? WHERE id=1 AND (importing_generation='' OR updated_at < ?)""",
        (generation, now, now - 1800),
    ).rowcount
    db.commit()
    if not changed:
        return jsonify(error="Bir M3U listesi zaten yükleniyor."), 409
    app = current_app._get_current_object()
    threading.Thread(target=_import, args=(app, url, generation), daemon=True, name="m3u-import").start()
    return jsonify(ok=True), 202


@bp.get("/items")
@login_required
def catalog_items():
    db = get_db()
    _schema(db)
    state = db.execute("SELECT * FROM m3u_catalog_state WHERE id=1").fetchone()
    query = request.args.get("q", "")[:200].strip()
    kind = request.args.get("kind", "all")
    if kind not in {"all", "movie", "series", "unknown"}:
        kind = "all"
    try:
        page = max(1, min(2000, int(request.args.get("page", 1))))
    except ValueError:
        page = 1
    where = ["generation=?"]
    params = [state["active_generation"]]
    if query:
        where.append("(instr(lower(name), lower(?)) > 0 OR instr(lower(group_name), lower(?)) > 0)")
        params.extend([query, query])
    if kind != "all":
        where.append("kind=?")
        params.append(kind)
    clause = " AND ".join(where)
    total = db.execute("SELECT count(*) FROM m3u_catalog_item WHERE " + clause, params).fetchone()[0]
    page = min(page, max(1, (total + 49) // 50))
    rows = db.execute(
        "SELECT id,name,group_name,kind FROM m3u_catalog_item WHERE " + clause + " ORDER BY id LIMIT 50 OFFSET ?",
        [*params, (page - 1) * 50],
    ).fetchall()
    return jsonify(
        status=state["status"], error=state["error"], count=state["count"],
        progress=state["progress"], truncated=bool(state["truncated"]),
        total=total, page=page, items=[dict(row) for row in rows],
    )


def selected_item(item_id):
    db = get_db()
    _schema(db)
    return db.execute(
        """SELECT i.* FROM m3u_catalog_item i JOIN m3u_catalog_state s
           ON s.id=1 AND s.active_generation=i.generation WHERE i.id=?""",
        (item_id,),
    ).fetchone()


@bp.get("/items/<int:item_id>")
@login_required
def catalog_item(item_id):
    item = selected_item(item_id)
    if not item:
        return jsonify(error="İçerik bulunamadı. Listeyi yenileyin."), 404
    path = urlsplit(item["url"]).path.lower()
    source = "hls" if path.endswith(".m3u8") else "direct"
    return jsonify(id=item["id"], name=item["name"], kind=item["kind"], url=item["url"], source_type=source)
