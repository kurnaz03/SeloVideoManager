"""Weekly television broadcast schedule, in Turkey local time."""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

WEEKDAYS = ("Pazartesi", "Salı", "Çarşamba", "Perşembe", "Cuma", "Cumartesi", "Pazar")


def today_weekday():
    try:
        local_zone = ZoneInfo("Europe/Istanbul")
    except ZoneInfoNotFoundError:
        local_zone = timezone(timedelta(hours=3))
    return datetime.now(local_zone).weekday()


def parse_schedule(form):
    channel = form.get("broadcast_channel", "").strip()
    if len(channel) > 100:
        raise ValueError("Kanal adı en fazla 100 karakter olabilir.")
    try:
        days = sorted({int(value) for value in form.getlist("air_days")})
    except (ValueError, TypeError):
        raise ValueError("Geçersiz yayın günü.") from None
    if any(day < 0 or day > 6 for day in days):
        raise ValueError("Geçersiz yayın günü.")
    if days and not channel:
        raise ValueError("Yayın günü seçerken kanal adını da girin.")
    return channel, days


def save_schedule(db, series_id, channel, days):
    db.execute("UPDATE tv_series SET broadcast_channel = ? WHERE id = ?", (channel, series_id))
    db.execute("DELETE FROM series_air_day WHERE series_id = ?", (series_id,))
    db.executemany("INSERT INTO series_air_day (series_id, weekday) VALUES (?, ?)",
                   [(series_id, day) for day in days])


def schedule_rows(db, weekday=None):
    sql = """SELECT s.id, s.name, s.poster_path, s.broadcast_channel, a.weekday,
                    c.name AS category_name
             FROM series_air_day a JOIN tv_series s ON s.id = a.series_id
             LEFT JOIN series_category c ON c.id = s.category_id"""
    params = ()
    if weekday is not None:
        sql += " WHERE a.weekday = ?"
        params = (weekday,)
    sql += " ORDER BY a.weekday, s.broadcast_channel COLLATE NOCASE, s.name COLLATE NOCASE"
    return db.execute(sql, params).fetchall()
