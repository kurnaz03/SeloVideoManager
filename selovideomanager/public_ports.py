"""Public address ports for links emitted by the panel.

Listening sockets remain managed by the deployment's reverse proxy.
"""
from urllib.parse import urlsplit, urlunsplit


def get_ports(db):
    rows = db.execute(
        "SELECT key, value FROM app_setting WHERE key IN (?, ?)",
        ("public_panel_port", "public_m3u_port"),
    ).fetchall()
    values = {row["key"]: row["value"] for row in rows}
    return {
        "panel": values.get("public_panel_port", ""),
        "m3u": values.get("public_m3u_port", ""),
    }


def validate_port(value):
    value = value.strip()
    if not value:
        return ""
    if not value.isascii() or not value.isdigit() or not 1 <= int(value) <= 65535:
        raise ValueError("Port 1 ile 65535 arasında olmalıdır.")
    return str(int(value))


def with_port(url, port):
    if not port:
        return url
    parts = urlsplit(url)
    host = parts.hostname
    if not host or parts.scheme not in ("http", "https"):
        return url
    if ":" in host:
        host = "[" + host + "]"
    return urlunsplit(parts._replace(netloc=f"{host}:{port}"))
