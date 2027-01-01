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
    return urlunsplit(parts._replace(scheme="http", netloc=f"{host}:{port}"))


def queue_apply(panel, m3u):
    import json
    import os
    import tempfile
    from pathlib import Path
    from flask import current_app

    for value in (panel, m3u):
        if value and not 1024 <= int(value) <= 65535:
            raise ValueError("Yeni dinleme portları 1024–65535 arasında olmalıdır.")
    if not panel and not m3u:
        raise ValueError("En az bir port girin.")
    if not Path("/etc/systemd/system/selovideomanager-ports.path").is_file():
        raise ValueError("Port yardımcısı kurulu değil. Kurulum komutunu root olarak çalıştırın.")
    directory = Path(current_app.config["DATABASE_PATH"]).resolve().parent
    request_file = directory / "ports-request.json"
    if request_file.exists():
        raise ValueError("Önceki port isteği henüz işlenmedi.")
    fd, name = tempfile.mkstemp(dir=directory, prefix=".ports-request-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump({"panel": panel, "m3u": m3u}, handle)
        os.replace(name, request_file)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def apply_status():
    import json
    from pathlib import Path
    from flask import current_app

    directory = Path(current_app.config["DATABASE_PATH"]).resolve().parent
    if (directory / "ports-request.json").exists():
        return {"message": "Port isteği bekliyor."}
    try:
        return json.loads((directory / "ports-status.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def get_m3u_base(db):
    row = db.execute(
        "SELECT value FROM app_setting WHERE key = ?", ("public_m3u_base_url",)
    ).fetchone()
    return row["value"] if row else ""


def validate_m3u_base(value):
    """Accept an HTTPS origin only; an empty value keeps the legacy port behavior."""
    import ipaddress
    import re
    value = value.strip()
    if not value:
        return ""
    if any(ord(c) < 33 or ord(c) == 127 for c in value) or "\\" in value:
        raise ValueError("Geçerli bir HTTPS yayın adresi girin.")
    try:
        parts = urlsplit(value)
        host = parts.hostname
        port = parts.port
    except ValueError:
        raise ValueError("Geçerli bir HTTPS yayın adresi girin.") from None
    if (parts.scheme != "https" or not host or parts.username is not None
            or parts.password is not None or parts.path not in ("", "/")
            or parts.query or parts.fragment or (port is not None and not 1 <= port <= 65535)):
        raise ValueError("Yalnızca HTTPS alan adı ve isteğe bağlı port girin.")
    try:
        address = ipaddress.ip_address(host)
        host = f"[{address}]" if address.version == 6 else str(address)
    except ValueError:
        try:
            host = host.encode("idna").decode("ascii").lower()
        except UnicodeError:
            raise ValueError("Geçerli bir alan adı girin.") from None
        if len(host) > 253 or not all(
            re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
            for label in host.split(".")
        ):
            raise ValueError("Geçerli bir alan adı girin.")
    return "https://" + host + (f":{port}" if port is not None else "")


def with_m3u_base(url, port, base):
    if not base:
        return with_port(url, port)
    origin = urlsplit(base)
    parts = urlsplit(url)
    return urlunsplit(parts._replace(scheme=origin.scheme, netloc=origin.netloc))
