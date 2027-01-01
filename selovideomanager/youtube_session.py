import base64
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shlex
import time
from contextlib import contextmanager
from urllib.parse import urlsplit

from cryptography.fernet import Fernet, InvalidToken
from flask import Blueprint, current_app, jsonify, render_template, request, redirect, url_for, flash
from flask_login import login_required
import websocket

from . import get_db
from . import youtube_browser as browser

bp = Blueprint("youtube_session", __name__, url_prefix="/settings/youtube/session")
PORT = browser.PORT
AUTH_COOKIE_NAMES = {"SID", "__Secure-1PSID", "__Secure-3PSID", "LOGIN_INFO"}


class SessionError(ValueError):
    pass


def _cipher():
    secret = current_app.config["SECRET_KEY"].encode("utf-8")
    key = base64.urlsafe_b64encode(hashlib.sha256(b"SeloVideoManager YouTube cookies v1\0" + secret).digest())
    return Fernet(key)


def get_saved_cookie_text():
    row = get_db().execute(
        "SELECT value FROM app_setting WHERE key = 'youtube_cookies_encrypted'"
    ).fetchone()
    if not row:
        return None
    try:
        return _cipher().decrypt(row["value"].encode("ascii")).decode("utf-8")
    except (InvalidToken, UnicodeDecodeError, ValueError):
        return None


def _save_cookie_text(value):
    encrypted = _cipher().encrypt(value.encode("utf-8")).decode("ascii")
    db = get_db()
    db.execute(
        """INSERT INTO app_setting (key, value, updated_at)
           VALUES ('youtube_cookies_encrypted', ?, CURRENT_TIMESTAMP)
           ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=CURRENT_TIMESTAMP""",
        (encrypted,),
    )
    db.commit()


def _sync_state():
    row = get_db().execute(
        "SELECT value FROM app_setting WHERE key='youtube_cookie_sync_state'"
    ).fetchone()
    try:
        return json.loads(row["value"]) if row else {"state": "idle", "progress": 0}
    except (ValueError, TypeError):
        return {"state": "idle", "progress": 0}


def _set_sync_state(state, progress, message):
    db = get_db()
    value = json.dumps({"state": state, "progress": progress, "message": message}, ensure_ascii=False)
    db.execute("""INSERT INTO app_setting(key,value,updated_at)
        VALUES('youtube_cookie_sync_state',?,CURRENT_TIMESTAMP)
        ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=CURRENT_TIMESTAMP""", (value,))
    db.commit()


def _last_sync():
    row = get_db().execute("""SELECT strftime('%Y-%m-%dT%H:%M:%SZ',updated_at) AS transferred
        FROM app_setting WHERE key='youtube_cookies_encrypted'""").fetchone()
    return row["transferred"] if row else None


@contextmanager
def _sync_lock():
    with (_data_dir() / "youtube-cookie-sync.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SessionError("sync_busy") from None
        yield


def _current_sync_state():
    state = _sync_state()
    if state.get("state") == "running":
        try:
            with _sync_lock():
                # The worker ended before recording a final state.
                state = _sync_state()
                if state.get("state") == "running":
                    _set_sync_state("error", 0, "Önceki aktarım kesildi. Tekrar deneyin.")
                    state = _sync_state()
        except SessionError:
            pass
    return state


def cookie_text(cookies):
    lines = ["# Netscape HTTP Cookie File"]
    authenticated = False
    for cookie in cookies:
        domain = str(cookie.get("domain", ""))
        host = domain.lstrip(".")
        if not (host == "youtube.com" or host.endswith(".youtube.com") or host == "google.com" or host.endswith(".google.com")):
            continue
        try:
            expiry = max(0, int(float(cookie.get("expires") or 0)))
        except (TypeError, ValueError, OverflowError):
            expiry = 0
        fields = [
            domain, "TRUE" if domain.startswith(".") else "FALSE",
            str(cookie.get("path") or "/"), "TRUE" if cookie.get("secure") else "FALSE",
            str(expiry), str(cookie.get("name", "")), str(cookie.get("value", "")),
        ]
        if any(any(char in field for char in "\t\r\n") for field in fields):
            continue
        if cookie.get("httpOnly"):
            fields[0] = "#HttpOnly_" + fields[0]
        if expiry and expiry <= time.time():
            continue
        authenticated |= fields[5] in AUTH_COOKIE_NAMES and bool(fields[6])
        lines.append("\t".join(fields))
    value = "\n".join(lines) + "\n"
    if not authenticated or len(value.encode("utf-8")) > 2 * 1024 * 1024:
        raise SessionError("login_required")
    return value


def _pages():
    return browser.pages()


def _data_dir():
    return Path(current_app.config["DATABASE_PATH"]).resolve().parent


@contextmanager
def connection():
    pages = _pages()
    if not pages:
        raise SessionError("browser_unavailable")
    address = pages[0].get("webSocketDebuggerUrl", "")
    parsed = urlsplit(address)
    if parsed.scheme != "ws" or parsed.hostname not in {"127.0.0.1", "localhost"} or parsed.port != PORT or not parsed.path.startswith("/devtools/page/"):
        raise SessionError("browser_unavailable")
    ws = websocket.create_connection(
        address, timeout=5, suppress_origin=True,
        http_no_proxy=["127.0.0.1", "localhost"],
    )
    request_id = 0

    def call(method, params=None):
        nonlocal request_id
        request_id += 1
        ws.send(json.dumps({"id": request_id, "method": method, "params": params or {}}))
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            response = json.loads(ws.recv())
            if response.get("id") == request_id:
                if response.get("error"):
                    raise SessionError("browser_unavailable")
                return response.get("result", {})
        raise SessionError("browser_unavailable")

    try:
        yield call
    finally:
        ws.close()


@bp.before_request
@login_required
def require_login():
    if not current_app.testing and not request.is_secure:
        message = ("YouTube oturumu için HTTPS bağlantısı gerekiyor. Paneli HTTPS alan adından açın. "
                   "HTTPS kullanıyorsanız ters proxy'nin X-Forwarded-Proto başlığını kontrol edin.")
        if request.is_json or request.path.rstrip("/").endswith(("/start", "/screen", "/action", "/sync", "/clear")):
            return jsonify(ok=False, error=message), 403
        response = current_app.make_response((render_template("youtube_https_required.html", message=message), 403))
        response.headers["Cache-Control"] = "no-store"
        return response


@bp.get("/")
def page():
    from . import youtube_pot
    project = Path(__file__).resolve().parent.parent
    try:
        import pwd
        user = pwd.getpwuid(os.geteuid()).pw_name
    except (ImportError, AttributeError, KeyError):
        user = "selovideomanager"
    install = project / "selovideomanager/deploy/install_youtube_session.sh"
    setup_command = f"sudo bash {shlex.quote(str(install))} {shlex.quote(str(project))} {shlex.quote(user)}"
    log_command = f"sudo tail -n 40 -- {shlex.quote(str(_data_dir() / 'youtube-browser-start.log'))}"
    response = current_app.make_response(render_template(
        "youtube_session.html", has_cookies=bool(get_saved_cookie_text()),
        setup_command=setup_command, log_command=log_command,
        pot=youtube_pot.status(youtube_pot.directory(current_app))))
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Frame-Options"] = "DENY"
    return response


@bp.post("/pot/install")
def pot_install():
    from . import youtube_pot
    try:
        youtube_pot.launch_install(current_app)
        flash("PO Token sağlayıcısı kurulumu başlatıldı. Durum aşağıda gösterilir.", "success")
    except OSError:
        flash("PO Token kurulumu başlatılamadı. Sunucu izinlerini kontrol edin.", "error")
    return redirect(url_for("youtube_session.page") + "#pot")


@bp.get("/pot/status")
def pot_status():
    from . import youtube_pot
    response = jsonify(youtube_pot.status(youtube_pot.directory(current_app)))
    response.headers["Cache-Control"] = "no-store"
    return response


@bp.get("/browser-status")
def browser_status():
    response = jsonify(browser.status(_data_dir()))
    response.headers["Cache-Control"] = "no-store"
    return response


@bp.post("/start")
def start():
    try:
        result = browser.start(_data_dir())
    except browser.BrowserError as error:
        return jsonify(error=str(error)), 503
    response = jsonify(result)
    response.headers["Cache-Control"] = "no-store"
    return response


@bp.get("/status")
def status():
    response = jsonify(
        has_cookies=bool(get_saved_cookie_text()),
        last_sync=_last_sync(), sync=_current_sync_state(),
        message="YouTube çerezleri kayıtlı. İndirmede reddedilirse yeniden giriş yapıp çerezleri tek sefer aktarın." if get_saved_cookie_text() else "Sunucu tarayıcısında YouTube hesabınıza giriş yapın.",
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@bp.post("/screen")
def screen():
    try:
        with connection() as call:
            image = call("Page.captureScreenshot", {"format": "jpeg", "quality": 65})["data"]
        response = jsonify(image="data:image/jpeg;base64," + image)
        response.headers["Cache-Control"] = "no-store"
        return response
    except Exception:
        return jsonify(error="Sunucu tarayıcısına ulaşılamadı. Kurulumu kontrol edin."), 503


@bp.post("/action")
def action():
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify(error="Geçersiz istek."), 400
    kind = data.get("kind")
    try:
        with connection() as call:
            if kind == "youtube":
                call("Page.navigate", {"url": "https://www.youtube.com/"})
            elif kind == "click":
                x, y = data.get("x"), data.get("y")
                if type(x) is not int or type(y) is not int or not 0 <= x <= 2000 or not 0 <= y <= 1500:
                    return jsonify(error="Geçersiz tıklama."), 400
                for event in ("mousePressed", "mouseReleased"):
                    call("Input.dispatchMouseEvent", {"type": event, "x": x, "y": y, "button": "left", "clickCount": 1})
            elif kind == "text":
                text = data.get("text")
                if not isinstance(text, str) or not 1 <= len(text) <= 2000:
                    return jsonify(error="Metin boş veya çok uzun."), 400
                call("Input.insertText", {"text": text})
            elif kind == "key":
                keys = {"Enter": 13, "Tab": 9, "Backspace": 8, "Escape": 27}
                key = data.get("key")
                if key not in keys:
                    return jsonify(error="Desteklenmeyen tuş."), 400
                for event in ("keyDown", "keyUp"):
                    call("Input.dispatchKeyEvent", {"type": event, "key": key, "code": key, "windowsVirtualKeyCode": keys[key]})
            elif kind == "scroll":
                if data.get("direction") not in {"up", "down"}:
                    return jsonify(error="Geçersiz kaydırma."), 400
                call("Input.dispatchMouseEvent", {
                    "type": "mouseWheel", "x": 500, "y": 400, "deltaX": 0,
                    "deltaY": 450 if data["direction"] == "down" else -450,
                })
            else:
                return jsonify(error="Bilinmeyen işlem."), 400
    except Exception:
        return jsonify(error="Sunucu tarayıcısına ulaşılamadı. Kurulumu kontrol edin."), 503
    return jsonify(ok=True)


@bp.post("/sync")
def sync():
    try:
        with _sync_lock():
            try:
                _set_sync_state("running", 10, "Tarayıcıya bağlanılıyor…")
                with connection() as call:
                    _set_sync_state("running", 30, "Çerezler okunuyor…")
                    cookies = call("Storage.getCookies").get("cookies", [])
                    _set_sync_state("running", 55, "Oturum çerezleri doğrulanıyor…")
                    cookie_text(cookies)
                    call("Page.navigate", {"url": "about:blank"})
                    value = cookie_text(call("Storage.getCookies").get("cookies", []))
                _set_sync_state("running", 80, "Çerezler şifrelenip kaydediliyor…")
                _save_cookie_text(value)
                _set_sync_state("complete", 100, "Çerez aktarımı tamamlandı.")
            except SessionError as error:
                message = ("YouTube hesabında oturum açıp tekrar deneyin." if str(error) == "login_required"
                           else "Sunucu tarayıcısına ulaşılamadı. Kurulumu kontrol edin.")
                _set_sync_state("error", 0, message)
                raise
            except Exception:
                _set_sync_state("error", 0, "Aktarım başarısız. Mevcut çerez kaydı korunuyor.")
                raise
        return jsonify(ok=True, message="YouTube çerezleri aktarıldı. Tarayıcı boş sayfada bırakıldı; indirmede kullanılacak.")
    except SessionError as error:
        if str(error) == "sync_busy":
            return jsonify(ok=False, message="Çerez aktarımı zaten sürüyor."), 409
        if str(error) == "login_required":
            return jsonify(ok=False, message="YouTube hesabında oturum açın; çerezler girişten sonra otomatik aktarılır."), 200
        return jsonify(ok=False, message="Sunucu tarayıcısına ulaşılamadı. Kurulumu kontrol edin."), 503
    except Exception:
        current_app.logger.warning("YouTube cookie synchronization failed.")
        return jsonify(ok=False, message="Oturum çerezleri doğrulanamadı; mevcut kayıt korunuyor."), 503


@bp.post("/clear")
def clear():
    # This profile is dedicated to YouTube, so clearing its browser cookie jar
    # signs out the remote browser as well as removing the encrypted download copy.
    try:
        with _sync_lock():
            try:
                with connection() as call:
                    call("Network.clearBrowserCookies")
            except Exception:
                pass
            db = get_db()
            db.execute("DELETE FROM app_setting WHERE key IN ('youtube_cookies_encrypted','youtube_cookie_sync_state')")
            db.commit()
    except SessionError:
        return jsonify(ok=False, message="Aktarım sürerken oturum silinemez."), 409
    response = jsonify(ok=True)
    response.headers["Cache-Control"] = "no-store"
    return response



