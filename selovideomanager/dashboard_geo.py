"""Dashboard country counts using the existing network lookup cache."""
import hashlib
import ipaddress
import threading
from collections import Counter
from datetime import datetime, timedelta, timezone

from . import get_db

_lookup_lock = threading.Lock()


def _key(value):
    try:
        ip = ipaddress.ip_address(value or "")
        return hashlib.sha256(str(ip).encode("ascii")).hexdigest() if ip.is_global else ""
    except ValueError:
        return ""


def _resolve(app, addresses):
    try:
        from .customers import _lookup_network
        with app.app_context():
            for address in addresses:
                try:
                    _lookup_network(address)
                except (OSError, ValueError):
                    continue
    finally:
        _lookup_lock.release()


def country_summary(app):
    db = get_db()
    now = datetime.now(timezone.utc)
    cutoff = (now - timedelta(minutes=2)).isoformat()
    rows = db.execute(
        """SELECT s.ip_address, u.expires_at FROM media_user_stream_session s
           JOIN media_user u ON u.id=s.user_id
           LEFT JOIN service_package p ON p.id=u.package_id
           WHERE s.last_seen_at >= ? AND u.active=1 AND u.m3u_enabled=1
             AND (u.package_id IS NULL OR p.active=1)""", (cutoff,)
    ).fetchall()
    counts = Counter()
    unknown = 0
    pending = {}
    cache = {}
    for row in rows:
        if row["expires_at"]:
            try:
                expiry = datetime.fromisoformat(row["expires_at"])
                if expiry.tzinfo is None:
                    expiry = expiry.replace(tzinfo=timezone.utc)
                if expiry <= now:
                    continue
            except ValueError:
                continue
        key = _key(row["ip_address"])
        if key and key not in cache:
            cache[key] = db.execute(
                "SELECT country_code, country_name, checked_at FROM media_user_isp_cache WHERE ip_address=?",
                (key,),
            ).fetchone()
        entry = cache.get(key)
        code = (entry["country_code"] or "").upper() if entry else ""
        if len(code) == 2 and code.isascii() and code.isalpha():
            counts[(code, entry["country_name"] or code)] += 1
        else:
            unknown += 1
            if key:
                retry = not entry
                if entry:
                    try:
                        checked = datetime.fromisoformat(entry["checked_at"])
                        if checked.tzinfo is None:
                            checked = checked.replace(tzinfo=timezone.utc)
                        retry = now - checked >= timedelta(minutes=15)
                    except (ValueError, TypeError):
                        retry = True
                if retry:
                    pending[key] = row["ip_address"]
    if pending and _lookup_lock.acquire(blocking=False):
        try:
            threading.Thread(target=_resolve, args=(app, list(pending.values())[:10]), daemon=True).start()
        except RuntimeError:
            _lookup_lock.release()
    countries = [{"code": code, "name": name, "count": count}
                 for (code, name), count in counts.most_common()]
    return {"countries": countries, "unknown": unknown, "total": sum(counts.values()) + unknown,
            "updated_at": now.isoformat()}
