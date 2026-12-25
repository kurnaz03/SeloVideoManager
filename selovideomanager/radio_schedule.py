"""Weekly radio visual schedules, evaluated by the elected radio supervisor."""
from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
import logging

from . import radio_health

ZONES = ("Europe/Istanbul", "Europe/Berlin", "Europe/London", "UTC")
_missing_zones = set()
DAYS = ("Pazartesi", "Salı", "Çarşamba", "Perşembe", "Cuma", "Cumartesi", "Pazar")


def init_db(db):
    columns = {row["name"] for row in db.execute("PRAGMA table_info(radio_live_channel)")}
    if "scheduled_template_id" not in columns:
        db.execute("ALTER TABLE radio_live_channel ADD COLUMN scheduled_template_id INTEGER REFERENCES radio_loop_template(id)")
    db.executescript("""
        CREATE TABLE IF NOT EXISTS radio_schedule_settings (
            channel_id INTEGER PRIMARY KEY REFERENCES radio_live_channel(id) ON DELETE CASCADE,
            timezone TEXT NOT NULL DEFAULT 'Europe/Istanbul',
            enabled INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS radio_schedule_rule (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            channel_id INTEGER NOT NULL REFERENCES radio_live_channel(id) ON DELETE CASCADE,
            weekday INTEGER NOT NULL CHECK(weekday BETWEEN 0 AND 6),
            minute INTEGER NOT NULL CHECK(minute BETWEEN 0 AND 1439),
            template_id INTEGER NOT NULL REFERENCES radio_loop_template(id),
            UNIQUE(channel_id,weekday,minute)
        );
    """)


def current_template(rules, zone, now=None):
    """The latest weekly entry wins until the next entry, including across Sunday."""
    local = (now or datetime.now(timezone.utc)).astimezone(ZoneInfo(zone))
    current = local.weekday() * 1440 + local.hour * 60 + local.minute
    if not rules:
        return None
    rule = min(rules, key=lambda r: (current - (r["weekday"] * 1440 + r["minute"])) % 10080)
    return rule["template_id"]


def apply(db, now=None):
    rows = db.execute("""SELECT c.id,c.template_id,c.scheduled_template_id,c.enabled,c.revision,c.state,
        s.timezone,s.enabled AS schedule_enabled FROM radio_live_channel c
        LEFT JOIN radio_schedule_settings s ON s.channel_id=c.id
        WHERE s.enabled=1 OR c.scheduled_template_id IS NOT NULL""").fetchall()
    changed = False
    for row in rows:
        rules = db.execute("SELECT weekday,minute,template_id FROM radio_schedule_rule WHERE channel_id=?",
                           (row["id"],)).fetchall() if row["schedule_enabled"] else []
        zone = row["timezone"] if row["timezone"] in ZONES else "Europe/Istanbul"
        try:
            selected = current_template(rules, zone, now) if rules else None
        except ZoneInfoNotFoundError:
            if zone not in _missing_zones:
                logging.getLogger(__name__).error("Radyo programı için saat dilimi bulunamadı: %s", zone)
                _missing_zones.add(zone)
            continue
        if selected == row["scheduled_template_id"]:
            continue
        different = (selected or row["template_id"]) != (row["scheduled_template_id"] or row["template_id"])
        restart = bool(row["enabled"] and different)
        updated = db.execute("""UPDATE radio_live_channel SET scheduled_template_id=?,
            revision=revision+?,state=CASE WHEN ? THEN 'starting' ELSE state END,
            last_error=CASE WHEN ? THEN '' ELSE last_error END,
            agent_seen_at=CASE WHEN ? THEN CURRENT_TIMESTAMP ELSE agent_seen_at END
            WHERE id=? AND revision=? AND enabled=? AND scheduled_template_id IS ?""",
            (selected, int(restart), restart, restart, restart, row["id"], row["revision"],
             row["enabled"], row["scheduled_template_id"])).rowcount
        if updated:
            changed = True
            if restart:
                radio_health.record(db, row["id"], row["state"], "starting", "Yayın programı şablonu değişti.")
    if changed:
        db.commit()
