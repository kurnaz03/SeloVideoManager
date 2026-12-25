"""Named XMLTV feeds and source-scoped channel mappings."""
import threading
import time
from pathlib import Path

from . import get_db, tv_epg, tv_epg_source as transport

_guard = threading.Lock()
_started = False


def init_db(db):
    exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='tv_epg_feed'").fetchone()
    db.executescript("""
        CREATE TABLE IF NOT EXISTS tv_epg_feed (
          id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, url TEXT NOT NULL DEFAULT '',
          hours INTEGER NOT NULL DEFAULT 6, revision INTEGER NOT NULL DEFAULT 1,
          next_due INTEGER NOT NULL DEFAULT 0, last_attempt INTEGER, last_success INTEGER,
          error TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS tv_epg_feed_channel (
          feed_id INTEGER NOT NULL REFERENCES tv_epg_feed(id) ON DELETE CASCADE,
          epg_id TEXT NOT NULL, name TEXT NOT NULL, PRIMARY KEY(feed_id,epg_id)
        );
        CREATE TABLE IF NOT EXISTS tv_epg_feed_programme (
          feed_id INTEGER NOT NULL REFERENCES tv_epg_feed(id) ON DELETE CASCADE,
          epg_id TEXT NOT NULL, starts INTEGER NOT NULL, stops INTEGER NOT NULL,
          title TEXT NOT NULL, description TEXT NOT NULL DEFAULT '', PRIMARY KEY(feed_id,epg_id,starts)
        );
        CREATE INDEX IF NOT EXISTS tv_epg_feed_times ON tv_epg_feed_programme(feed_id,epg_id,stops,starts);
    """)
    if not exists:
        old = db.execute("SELECT * FROM tv_epg_source WHERE id=1").fetchone()
        guide = db.execute("SELECT * FROM tv_epg_import WHERE id=1").fetchone()
        if old or guide:
            db.execute("""INSERT INTO tv_epg_feed(id,name,url,hours,next_due,last_attempt,last_success,error)
                VALUES(1,?,?,?,?,?,?,?)""",
                ("Mevcut EPG", old["url"] if old else "", old["hours"] if old else 6,
                 old["next_due"] if old else 0, old["last_attempt"] if old else None,
                 old["last_success"] if old else None, old["error"] if old else ""))
            db.execute("INSERT INTO tv_epg_feed_channel SELECT 1,epg_id,name FROM tv_epg_channel")
            db.execute("""INSERT INTO tv_epg_feed_programme
                SELECT 1,epg_id,starts,stops,title,description FROM tv_epg_programme""")
    columns = {r["name"] for r in db.execute("PRAGMA table_info(tv_channel)")}
    if "epg_feed_id" not in columns:
        db.execute("ALTER TABLE tv_channel ADD COLUMN epg_feed_id INTEGER REFERENCES tv_epg_feed(id) ON DELETE SET NULL")
        db.execute("""UPDATE tv_channel SET epg_feed_id=1 WHERE epg_id!=''
            AND EXISTS(SELECT 1 FROM tv_epg_feed WHERE id=1)""")
    db.commit()


def save(db, name, url, hours, feed_id=None):
    name = (name or "").strip()
    if not name or len(name) > 100:
        raise ValueError("EPG kaynak adı 1–100 karakter olmalıdır.")
    url, _, _, _ = transport.parse_url(url)
    if hours not in transport.INTERVALS:
        raise ValueError("Yenileme aralığı geçersiz.")
    if feed_id is None:
        db.execute("INSERT INTO tv_epg_feed(name,url,hours) VALUES(?,?,?)", (name,url,hours))
    else:
        if not db.execute("""UPDATE tv_epg_feed SET name=?,url=?,hours=?,revision=revision+1,
            next_due=0,error='' WHERE id=?""", (name,url,hours,feed_id)).rowcount:
            raise ValueError("EPG kaynağı bulunamadı.")
    db.commit()


def refresh(db, feed_id):
    if not db.execute("""UPDATE tv_epg_feed SET revision=revision+1,next_due=0
        WHERE id=? AND url!=''""", (feed_id,)).rowcount:
        raise ValueError("URL tanımlı EPG kaynağı bulunamadı.")
    db.commit()


def delete(db, feed_id):
    if db.execute("SELECT 1 FROM tv_channel WHERE epg_feed_id=? LIMIT 1", (feed_id,)).fetchone():
        raise ValueError("Bu kaynağa bağlı TV kanalları var. Önce eşleşmeleri kaldırın.")
    db.execute("DELETE FROM tv_epg_feed_programme WHERE feed_id=?", (feed_id,))
    db.execute("DELETE FROM tv_epg_feed_channel WHERE feed_id=?", (feed_id,))
    db.execute("DELETE FROM tv_epg_feed WHERE id=?", (feed_id,))
    db.commit()


def feeds(db):
    rows = db.execute("""SELECT f.*, (SELECT COUNT(*) FROM tv_epg_feed_channel c WHERE c.feed_id=f.id)
        AS channel_count FROM tv_epg_feed f ORDER BY f.name,f.id""").fetchall()
    return [dict(row, last_success_text=transport.format_time(row["last_success"])) for row in rows]


def search(db, feed_id, query="", limit=100):
    query = (query or "").strip()[:100]
    return db.execute("""SELECT epg_id,name FROM tv_epg_feed_channel WHERE feed_id=?
        AND (instr(lower(name),lower(?))>0 OR instr(lower(epg_id),lower(?))>0)
        ORDER BY name,epg_id LIMIT ?""", (feed_id,query,query,min(100,max(1,limit)))).fetchall()


def tick(db):
    now = int(time.time())
    due = db.execute("SELECT * FROM tv_epg_feed WHERE url!='' AND next_due<=? ORDER BY next_due,id", (now,)).fetchall()
    for feed in due:
        fid, revision = feed["id"], feed["revision"]
        try:
            channels, programs = tv_epg.parse(transport.download(feed["url"]))
            db.execute("BEGIN IMMEDIATE")
            current = db.execute("SELECT revision FROM tv_epg_feed WHERE id=?", (fid,)).fetchone()
            if not current or current["revision"] != revision:
                db.rollback()
                continue
            db.execute("DELETE FROM tv_epg_feed_programme WHERE feed_id=?", (fid,))
            db.execute("DELETE FROM tv_epg_feed_channel WHERE feed_id=?", (fid,))
            db.executemany("INSERT INTO tv_epg_feed_channel(feed_id,epg_id,name) VALUES(?,?,?)",
                           ((fid,*c) for c in channels))
            db.executemany("""INSERT INTO tv_epg_feed_programme(feed_id,epg_id,starts,stops,title,description)
                VALUES(?,?,?,?,?,?)""", ((fid,*p) for p in programs))
            db.execute("""UPDATE tv_epg_feed SET last_attempt=?,last_success=?,next_due=?,error=''
                WHERE id=? AND revision=?""", (now,now,now+feed["hours"]*3600,fid,revision))
            db.commit()
        except Exception as exc:
            db.rollback()
            message = str(exc) if isinstance(exc, ValueError) and str(exc).startswith(
                ("EPG ", "Geçerli ", "XMLTV ", "Açılmış ", "Program ", "Dosyanın ", "XML ", "Gzip ")) else "EPG yenilemesi başarısız oldu."
            db.execute("""UPDATE tv_epg_feed SET last_attempt=?,next_due=?,error=?
                WHERE id=? AND revision=?""", (now,now+300,message[:300],fid,revision))
            db.commit()


def now_next(db, mappings, now=None):
    now = int(time.time() if now is None else now)
    result = {}
    def format_row(row):
        if not row:
            return None
        from datetime import datetime
        return {"title": row["title"], "start": row["starts"], "stop": row["stops"],
                "time": datetime.fromtimestamp(row["starts"], tv_epg.DISPLAY_ZONE).strftime("%H:%M")}
    for fid, cid in set(mappings):
        if not fid or not cid:
            continue
        current = db.execute("""SELECT * FROM tv_epg_feed_programme WHERE feed_id=? AND epg_id=?
            AND starts<=? AND stops>? ORDER BY starts DESC LIMIT 1""", (fid,cid,now,now)).fetchone()
        upcoming = db.execute("""SELECT * FROM tv_epg_feed_programme WHERE feed_id=? AND epg_id=?
            AND starts>? ORDER BY starts LIMIT 1""", (fid,cid,now)).fetchone()
        result[(fid,cid)] = {"current": format_row(current), "next": format_row(upcoming)}
    return result


def _monitor(app):
    import fcntl
    lock = Path(app.config["DATABASE_PATH"]).parent / ".tv-epg.lock"
    while True:
        try:
            with lock.open("a") as lease:
                try:
                    fcntl.flock(lease.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    time.sleep(10)
                    continue
                while True:
                    try:
                        with app.app_context():
                            tick(get_db())
                    except Exception:
                        app.logger.error("TV EPG worker failed")
                    time.sleep(10)
        except OSError:
            app.logger.error("TV EPG worker lock unavailable")
            time.sleep(10)


def ensure_worker(app):
    global _started
    with _guard:
        if not _started:
            _started = True
            threading.Thread(target=_monitor, args=(app,), name="tv-epg-library", daemon=True).start()
