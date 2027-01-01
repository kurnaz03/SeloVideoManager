"""Live viewer country and origin-server summaries using existing cached data only."""
import hashlib
import ipaddress
from datetime import datetime, timedelta, timezone

from . import get_db


def ip_key(value):
    try:
        address = ipaddress.ip_address(value or "")
        if not address.is_global:
            return None
        return hashlib.sha256(str(address).encode("ascii")).hexdigest()
    except ValueError:
        return None


def register_ip_key(db):
    db.create_function("viewer_ip_key", 1, ip_key, deterministic=True)


def distribution():
    db = get_db()
    register_ip_key(db)
    cutoff = (datetime.now(timezone.utc) - timedelta(seconds=120)).replace(microsecond=0).isoformat()
    rows = db.execute(
        """SELECT s.server_id, b.name AS server_name, s.ip_address,
                  c.country_code, c.country_name, c.checked_at, COUNT(*) AS connections
           FROM media_user_stream_session s
           LEFT JOIN balance_server b ON b.id=s.server_id
           LEFT JOIN media_user_isp_cache c ON c.ip_address=viewer_ip_key(s.ip_address)
           WHERE s.last_seen_at >= ? AND s.media_type IN ('live','movie','episode','radio')
           GROUP BY s.server_id,b.name,s.ip_address,c.country_code,c.country_name,c.checked_at""",
        (cutoff,),
    ).fetchall()
    servers, countries = {}, {}
    for row in rows:
        sid = row["server_id"]
        server_key = str(sid) if sid is not None else "unknown"
        name = "Ana sunucu" if sid == 0 else row["server_name"] or "Bilinmeyen sunucu"
        server = servers.setdefault(server_key, {"id": server_key, "name": name, "connections": 0})
        server["connections"] += row["connections"]
        code = (row["country_code"] or "").upper()
        code = code if len(code) == 2 and code.isalpha() else "unknown"
        country = countries.setdefault(code, {"code": code, "name": row["country_name"] or "Bilinmeyen ülke", "connections": 0})
        country["connections"] += row["connections"]
    return {
        "servers": sorted(servers.values(), key=lambda x: (-x["connections"], x["name"])),
        "countries": sorted(countries.values(), key=lambda x: (-x["connections"], x["name"])),
    }
