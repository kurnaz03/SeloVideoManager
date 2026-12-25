"""Scheduled, public-network-only XMLTV URL imports."""
import http.client
import ipaddress
import socket
import ssl
import threading
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import quote, urljoin, urlsplit

from . import get_db
from . import tv_epg

INTERVALS = (1, 6, 12, 24)
_guard = threading.Lock()
_started = False


def format_time(value):
    return datetime.fromtimestamp(value, tv_epg.DISPLAY_ZONE).strftime("%d.%m.%Y %H:%M") if value else None


def parse_url(value):
    value = (value or "").strip()
    try:
        p = urlsplit(value)
        port = p.port if p.port is not None else (443 if p.scheme == "https" else 80)
        host = (p.hostname or "").encode("idna").decode("ascii")
        if (len(value) > 4096 or any(ord(c) < 33 or ord(c) == 127 for c in value)
                or p.scheme not in ("http", "https") or not host or p.username is not None
                or p.password is not None or p.fragment or port not in (80, 443)):
            raise ValueError()
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            address = None
        if address and not _public(address):
            raise ValueError()
    except (ValueError, UnicodeError):
        raise ValueError("Geçerli, herkese açık bir HTTP(S) XMLTV adresi girin (port 80/443).") from None
    return value, host, port, p


def _public(address):
    mapped = getattr(address, "ipv4_mapped", None)
    if mapped:
        address = mapped
    return address.is_global and not address.is_multicast and not address.is_reserved


def resolve_public(host, port):
    try:
        answers = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        addresses = list(dict.fromkeys(item[4][0] for item in answers))
        if not addresses or any("%" in ip or not _public(ipaddress.ip_address(ip)) for ip in addresses):
            raise ValueError()
        return addresses
    except (OSError, ValueError):
        raise ValueError("EPG adresi herkese açık bir sunucuya çözümlenemedi.") from None


class _PinnedHTTP(http.client.HTTPConnection):
    def __init__(self, host, port, addresses, tls):
        super().__init__(host, port, timeout=15)
        self.addresses = addresses
        self.tls = tls

    def connect(self):
        last = None
        for address in self.addresses:
            try:
                sock = socket.create_connection((address, self.port), self.timeout)
                if self.tls:
                    try:
                        sock = ssl.create_default_context().wrap_socket(sock, server_hostname=self.host)
                    except Exception:
                        sock.close()
                        raise
                self.sock = sock
                return
            except OSError as exc:
                last = exc
        raise OSError("EPG bağlantısı kurulamadı.") from last


def download(url):
    deadline = time.monotonic() + 90
    for _ in range(4):
        url, host, port, p = parse_url(url)
        addresses = resolve_public(host, port)
        connection = _PinnedHTTP(host, port, addresses, p.scheme == "https")
        try:
            path = quote(p.path or "/", safe="/%:@!$&'()*+,;=-._~")
            if p.query:
                path += "?" + quote(p.query, safe="%/?@:!$&'()*+,;=-._~")
            connection.request("GET", path, headers={"User-Agent": "SeloVideoManager-XMLTV/1",
                "Accept": "application/xml, text/xml, application/gzip, */*", "Accept-Encoding": "identity"})
            response = connection.getresponse()
            if response.status in (301, 302, 303, 307, 308):
                location = response.getheader("Location")
                if not location:
                    raise ValueError("EPG yönlendirme adresi eksik.")
                target = urljoin(url, location)
                _, _, _, next_url = parse_url(target)
                if p.scheme == "https" and next_url.scheme != "https":
                    raise ValueError("HTTPS adresinden HTTP adresine yönlendirme desteklenmiyor.")
                url = target
                continue
            if response.status != 200:
                raise ValueError(f"EPG sunucusu HTTP {response.status} döndürdü.")
            length = response.getheader("Content-Length")
            if length and (not length.isdigit() or int(length) > tv_epg.MAX_BYTES):
                raise ValueError("EPG dosyası 32 MB sınırını aşıyor.")
            data = bytearray()
            while True:
                if time.monotonic() > deadline:
                    raise ValueError("EPG indirme zaman aşımına uğradı.")
                chunk = response.read(65536)
                if not chunk:
                    return bytes(data)
                data.extend(chunk)
                if len(data) > tv_epg.MAX_BYTES:
                    raise ValueError("EPG dosyası 32 MB sınırını aşıyor.")
        except (OSError, http.client.HTTPException):
            raise ValueError("EPG sunucusuna bağlanılamadı veya bağlantı kesildi.") from None
        finally:
            connection.close()
    raise ValueError("EPG adresi çok fazla yönlendirme içeriyor.")


def init_db(db):
    db.execute("""CREATE TABLE IF NOT EXISTS tv_epg_source (
        id INTEGER PRIMARY KEY CHECK(id=1), url TEXT NOT NULL, hours INTEGER NOT NULL DEFAULT 6,
        revision INTEGER NOT NULL DEFAULT 1, next_due INTEGER NOT NULL DEFAULT 0,
        last_attempt INTEGER, last_success INTEGER, error TEXT NOT NULL DEFAULT ''
    )""")


def save(db, url, hours):
    url, _, _, _ = parse_url(url)
    if hours not in INTERVALS:
        raise ValueError("Yenileme aralığı geçersiz.")
    db.execute("""INSERT INTO tv_epg_source(id,url,hours,next_due) VALUES(1,?,?,0)
        ON CONFLICT(id) DO UPDATE SET url=excluded.url,hours=excluded.hours,
        revision=tv_epg_source.revision+1,next_due=0,error=''""", (url, hours))
    db.commit()


def refresh(db):
    row = db.execute("SELECT * FROM tv_epg_source WHERE id=1").fetchone()
    if not row:
        raise ValueError("Önce EPG URL kaydedin.")
    db.execute("UPDATE tv_epg_source SET revision=revision+1,next_due=0 WHERE id=1")
    db.commit()


def tick(db):
    now = int(time.time())
    row = db.execute("SELECT * FROM tv_epg_source WHERE id=1 AND next_due<=?", (now,)).fetchone()
    if not row:
        return
    revision = row["revision"]
    try:
        data = download(row["url"])
        # Parse before locking the database. A changed URL must not be overwritten by an old download.
        channels, programs = tv_epg.parse(data)
        db.execute("BEGIN IMMEDIATE")
        current = db.execute("SELECT revision FROM tv_epg_source WHERE id=1").fetchone()
        if not current or current["revision"] != revision:
            db.rollback()
            return
        tv_epg.store(db, channels, programs, "URL XMLTV")
        db.execute("""UPDATE tv_epg_source SET last_attempt=?,last_success=?,next_due=?,error=''
            WHERE id=1 AND revision=?""", (now, now, now + row["hours"] * 3600, revision))
        db.commit()
    except Exception as exc:
        db.rollback()
        # Network exceptions may contain a private query string. Do not persist them.
        message = str(exc) if isinstance(exc, ValueError) and str(exc).startswith(
            ("EPG ", "Geçerli ", "XMLTV ", "Açılmış ", "Program ", "Dosyanın ", "XML ")) else "EPG yenilemesi başarısız oldu."
        db.execute("""UPDATE tv_epg_source SET last_attempt=?,next_due=?,error=?
            WHERE id=1 AND revision=?""", (now, now + 300, message[:300], revision))
        db.commit()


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
            threading.Thread(target=_monitor, args=(app,), name="tv-epg-monitor", daemon=True).start()
