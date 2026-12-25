"""Import a local XMLTV guide and look up current and next TV programmes."""
import gzip
import io
import re
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

MAX_BYTES = 32 * 1024 * 1024
MAX_PROGRAMMES = 150_000
DISPLAY_ZONE = timezone(timedelta(hours=3), "TRT")


def init_db(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS tv_epg_channel (
            epg_id TEXT PRIMARY KEY, name TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS tv_epg_programme (
            epg_id TEXT NOT NULL, starts INTEGER NOT NULL, stops INTEGER NOT NULL,
            title TEXT NOT NULL, description TEXT NOT NULL DEFAULT '',
            PRIMARY KEY(epg_id, starts)
        );
        CREATE INDEX IF NOT EXISTS tv_epg_times ON tv_epg_programme(epg_id,stops,starts);
        CREATE TABLE IF NOT EXISTS tv_epg_import (
            id INTEGER PRIMARY KEY CHECK(id=1), filename TEXT NOT NULL,
            imported_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
    """)


def timestamp(value):
    match = re.fullmatch(r"(\d{12}|\d{14})(?:\s*([+-]\d{4}|Z))?", (value or "").strip())
    if not match:
        raise ValueError("Geçersiz XMLTV zamanı.")
    digits, offset = match.groups()
    date = datetime.strptime(digits, "%Y%m%d%H%M%S" if len(digits) == 14 else "%Y%m%d%H%M")
    if offset and offset != "Z":
        hours, minutes = int(offset[1:3]), int(offset[3:5])
        if hours > 23 or minutes > 59:
            raise ValueError("Geçersiz saat dilimi.")
        delta = timedelta(hours=hours, minutes=minutes)
        zone = timezone(delta if offset[0] == "+" else -delta)
    else:
        zone = timezone.utc
    return int(date.replace(tzinfo=zone).timestamp())


def _text(element, tag, limit):
    choices = element.findall(tag)
    if not choices:
        return ""
    chosen = next((e for e in choices if e.get("lang", "").lower() in ("tr", "tur")), choices[0])
    return " ".join("".join(chosen.itertext()).split())[:limit]


def parse(data):
    if len(data) > MAX_BYTES:
        raise ValueError("XMLTV dosyası 32 MB sınırını aşıyor.")
    if data.startswith(b"\x1f\x8b"):
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(data)) as compressed:
                data = compressed.read(MAX_BYTES + 1)
        except (OSError, EOFError):
            raise ValueError("Gzip dosyası okunamadı.") from None
    if len(data) > MAX_BYTES:
        raise ValueError("Açılmış XMLTV dosyası 32 MB sınırını aşıyor.")
    try:
        xml = data.decode("utf-8-sig")
    except UnicodeError:
        raise ValueError("XMLTV dosyası UTF-8 olmalıdır.") from None
    if re.search(r"<!ENTITY|<!DOCTYPE[^>]*\[", xml, re.I):
        raise ValueError("XML varlık tanımları desteklenmiyor.")
    # XMLTV commonly declares a DTD. It is never fetched.
    xml = re.sub(r"""<!DOCTYPE\s+tv\s+SYSTEM\s+("[^"<>\[\]]*"|'[^'<>\[\]]*')\s*>""", "", xml, flags=re.I)
    if re.search(r"<!DOCTYPE", xml, re.I):
        raise ValueError("Bu XML bildirimi desteklenmiyor.")
    channels, programs, count = {}, {}, 0
    try:
        events = ET.iterparse(io.StringIO(xml), events=("start", "end"))
        _, root = next(events)
        if root.tag != "tv":
            raise ValueError("Dosyanın kök etiketi tv olmalıdır.")
        for event, elem in events:
            if event != "end" or elem.tag not in ("channel", "programme"):
                continue
            if elem.tag == "channel":
                cid = (elem.get("id") or "").strip()
                if cid and len(cid) <= 200:
                    channels[cid] = _text(elem, "display-name", 200) or cid
            else:
                count += 1
                if count > MAX_PROGRAMMES:
                    raise ValueError("Program sayısı 150.000 sınırını aşıyor.")
                cid = (elem.get("channel") or "").strip()
                title = _text(elem, "title", 300)
                try:
                    start = timestamp(elem.get("start"))
                    stop = timestamp(elem.get("stop")) if elem.get("stop") else None
                except (ValueError, OverflowError):
                    elem.clear()
                    root.clear()
                    continue
                if cid and len(cid) <= 200 and title:
                    channels.setdefault(cid, cid)
                    programs.setdefault(cid, {})[start] = (stop, title, _text(elem, "desc", 2000))
            elem.clear()
            root.clear()
    except (ET.ParseError, StopIteration):
        raise ValueError("XMLTV dosyası geçerli XML değil.") from None
    rows = []
    for cid, entries in programs.items():
        starts = sorted(entries)
        for i, start in enumerate(starts):
            stop, title, desc = entries[start]
            if stop is None and i + 1 < len(starts):
                stop = starts[i + 1]
            if stop and start < stop <= start + 7 * 86400:
                rows.append((cid, start, stop, title, desc))
    if not rows:
        raise ValueError("Geçerli program bulunamadı. Mevcut rehber korunuyor.")
    return list(channels.items()), rows


def replace(db, data, filename):
    channels, programs = parse(data)
    with db:
        store(db, channels, programs, filename)
    return len(channels), len(programs)


def store(db, channels, programs, filename):
    db.execute("DELETE FROM tv_epg_programme")
    db.execute("DELETE FROM tv_epg_channel")
    db.executemany("INSERT INTO tv_epg_channel(epg_id,name) VALUES(?,?)", channels)
    db.executemany("INSERT INTO tv_epg_programme(epg_id,starts,stops,title,description) VALUES(?,?,?,?,?)", programs)
    db.execute("""INSERT INTO tv_epg_import(id,filename) VALUES(1,?)
        ON CONFLICT(id) DO UPDATE SET filename=excluded.filename,imported_at=CURRENT_TIMESTAMP""",
        (filename[:200],))


def now_next(db, epg_ids, now=None):
    now = int(time.time() if now is None else now)
    result = {}
    def format_row(row):
        if not row:
            return None
        return {"title": row["title"], "start": row["starts"], "stop": row["stops"],
                "time": datetime.fromtimestamp(row["starts"], DISPLAY_ZONE).strftime("%H:%M")}
    for cid in set(filter(None, epg_ids)):
        current = db.execute("""SELECT * FROM tv_epg_programme WHERE epg_id=? AND starts<=? AND stops>?
            ORDER BY starts DESC LIMIT 1""", (cid, now, now)).fetchone()
        upcoming = db.execute("""SELECT * FROM tv_epg_programme WHERE epg_id=? AND starts>?
            ORDER BY starts LIMIT 1""", (cid, now)).fetchone()
        result[cid] = {"current": format_row(current), "next": format_row(upcoming)}
    return result
