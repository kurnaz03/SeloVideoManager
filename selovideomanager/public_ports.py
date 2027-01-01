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
    # HTTPS is served by the public TLS reverse proxy, not the HTTP M3U listener.
    if parts.scheme == "https":
        return url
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
