import base64
import hashlib
import json
import secrets
import shlex
import shutil
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from flask import Blueprint, current_app, flash, jsonify, redirect, render_template, request, url_for
from flask_login import login_required
from werkzeug.utils import secure_filename

from . import csrf, get_db

bp = Blueprint("balance", __name__)
MAX_CHUNK_BYTES = 8 * 1024 * 1024
MAX_REMOTE_FILE_BYTES = 100 * 1024 * 1024 * 1024



def _install_log(db, server_id, message, status=None, error=None):
    row = db.execute("SELECT install_log FROM balance_server WHERE id = ?", (server_id,)).fetchone()
    previous = row["install_log"] if row else ""
    log_text = (str(previous or "") + str(message or "") + "\n")[-12000:]
    db.execute(
        """UPDATE balance_server SET install_log = ?,
           install_status = COALESCE(?, install_status), last_error = COALESCE(?, last_error)
           WHERE id = ?""",
        (log_text, status, error, server_id),
    )
    db.commit()


def _provision_agent(app, server_id, host, port, username, password, enrollment_token):
    client = None
    sftp = None
    remote_script = None
    with app.app_context():
        db = get_db()
        server = db.execute("SELECT name, ssh_fingerprint FROM balance_server WHERE id = ?", (server_id,)).fetchone()
        if not server:
            return
        server_name = server["name"]
        try:
            import paramiko

            _install_log(db, server_id, "SSH bağlantısı kuruluyor.", "connecting", "")
            client = paramiko.SSHClient()
            client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
            client.connect(
                hostname=host,
                port=port,
                username=username,
                password=password,
                timeout=20,
                banner_timeout=20,
                auth_timeout=20,
                allow_agent=False,
                look_for_keys=False,
            )
            remote_key = client.get_transport().get_remote_server_key()
            fingerprint = "SHA256:" + base64.b64encode(
                hashlib.sha256(remote_key.asbytes()).digest()
            ).decode("ascii").rstrip("=")
            if server["ssh_fingerprint"] and server["ssh_fingerprint"] != fingerprint:
                raise RuntimeError("SSH sunucu parmak izi değişmiş; bağlantı güvenlik nedeniyle durduruldu.")
            db.execute(
                """UPDATE balance_server SET ssh_fingerprint = ?, last_status = 'installing'
                   WHERE id = ?""",
                (fingerprint, server_id),
            )
            db.commit()
            _install_log(db, server_id, f"SSH sunucu parmak izi kaydedildi · {fingerprint}", "installing", "")
            local_script = Path(__file__).resolve().parent / "deploy" / "install_balance_agent.sh"
            script_text = local_script.read_text(encoding="utf-8")
            remote_script = f"/tmp/selovideomanager-agent-{server_id}-{secrets.token_hex(6)}.sh"
            sftp = client.open_sftp()
            with sftp.file(remote_script, "w") as remote_file:
                remote_file.write(script_text)
            sftp.chmod(remote_script, 0o700)

            version = str(app.config.get("APP_VERSION", "1.0.0"))
            release_tag = "v" + version
            status_path = Path(app.config["DATABASE_PATH"]).resolve().parent / "https-status.json"
            https_status = json.loads(status_path.read_text(encoding="utf-8"))
            panel_url = "https://" + str(https_status["domain"]).strip().lower()
            args = [panel_url, enrollment_token, server_name, release_tag]
            command = (
                ("bash " if username == "root" else "sudo -S -p '' bash ")
                + shlex.quote(remote_script)
                + " "
                + " ".join(shlex.quote(value) for value in args)
            )
            _install_log(db, server_id, "Ajan ve donanım paketleri kuruluyor; işlem birkaç dakika sürebilir.", "installing")
            stdin, stdout, _stderr = client.exec_command(command, get_pty=True)
            if username != "root":
                stdin.write(password + "\n")
                stdin.flush()
            stdin.channel.shutdown_write()
            log_buffer = []
            for line in iter(stdout.readline, ""):
                clean = line.rstrip().replace(password, "[gizli]")
                clean = clean.replace(enrollment_token, "[tek kullanımlık anahtar]")
                if clean:
                    log_buffer.append(clean)
                if len(log_buffer) >= 20:
                    _install_log(db, server_id, "\n".join(log_buffer), "installing")
                    log_buffer.clear()
            if log_buffer:
                _install_log(db, server_id, "\n".join(log_buffer), "installing")
            exit_code = stdout.channel.recv_exit_status()
            if exit_code:
                raise RuntimeError(f"Uzak kurulum başarısız oldu (çıkış kodu {exit_code}).")
            heartbeat = db.execute(
                "SELECT last_status FROM balance_server WHERE id = ?", (server_id,)
            ).fetchone()
            status = "complete" if heartbeat and heartbeat["last_status"] == "online" else "waiting_agent"
            db.execute(
                """UPDATE balance_server SET install_status = ?,
                   last_error = '' WHERE id = ?""",
                (status, server_id),
            )
            db.commit()
            message = (
                "Kurulum tamamlandı; ajan çevrimiçi."
                if status == "complete"
                else "Kurulum tamamlandı; ajanın panele ilk bağlantısı bekleniyor."
            )
            _install_log(db, server_id, message, status, "")
        except Exception as error:
            message = str(error).replace(password, "[gizli]")[:1000]
            current_app.logger.exception("Balance server SSH installation failed for server %s.", server_id)
            db.execute(
                """UPDATE balance_server SET install_status = 'failed',
                   last_status = 'offline', last_error = ? WHERE id = ?""",
                (message, server_id),
            )
            db.commit()
            _install_log(db, server_id, "Kurulum tamamlanamadı: " + message, "failed", message)
        finally:
            if sftp is not None and remote_script:
                try:
                    sftp.remove(remote_script)
                except OSError:
                    pass
                sftp.close()
            if client is not None:
                client.close()
            password = ""
            enrollment_token = ""

def _token_hash(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _agent_from_request():
    authorization = request.headers.get("Authorization", "")
    if not authorization.startswith("Bearer "):
        return None
    token = authorization[7:].strip()
    if not token or len(token) > 200:
        return None
    digest = _token_hash(token)
    return get_db().execute(
        "SELECT * FROM balance_server WHERE agent_token_hash = ? AND agent_enabled = 1",
        (digest,),
    ).fetchone()


def _now_utc():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _number(data, key, minimum=None, maximum=None, integer=False):
    value = data.get(key)
    if value is None:
        return None
    try:
        number = int(value) if integer else float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if number < 0 or (minimum is not None and number < minimum):
        return None
    if maximum is not None and number > maximum:
        return None
    return number


def _render_install(server_id, name, token):
    status_path = Path(current_app.config["DATABASE_PATH"]).resolve().parent / "https-status.json"
    try:
        https_status = json.loads(status_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        https_status = {}
    domain = https_status.get("domain", "")
    if https_status.get("stage") != "complete" or not domain:
        flash("Denge sunucusu ajanı için önce panelde HTTPS kurulumunu tamamlayın.", "error")
        return redirect(url_for("main.servers", _anchor="balance-servers"))
    panel_url = "https://" + str(domain).strip().lower()
    release_tag = "v" + current_app.config["APP_VERSION"]
    installer_url = (
        "https://raw.githubusercontent.com/kurnaz03/SeloVideoManager/"
        + release_tag + "/selovideomanager/deploy/install_balance_agent.sh"
    )
    import shlex
    command = "curl -fsSL " + shlex.quote(installer_url) + " | sudo bash -s -- " + " ".join(
        shlex.quote(value) for value in (panel_url, token, name, release_tag)
    )
    return render_template(
        "balance_install.html",
        server_id=server_id,
        server_name=name,
        setup_command=command,
        expires_minutes=20,
    )


@bp.post("/servers/balance")
@login_required
def server_save():
    db = get_db()
    server_id = request.form.get("server_id", "").strip()
    name = request.form.get("name", "").strip()
    if not name or len(name) > 80:
        flash("Sunucu adı 1–80 karakter arasında olmalı.", "error")
        return redirect(url_for("main.servers", _anchor="balance-servers"))

    if server_id:
        row = db.execute(
            "SELECT id, name FROM balance_server WHERE id = ?", (server_id,)
        ).fetchone()
        if not row:
            flash("Düzenlenecek sunucu bulunamadı.", "error")
        elif db.execute(
            "SELECT id FROM balance_server WHERE name = ? COLLATE NOCASE AND id != ?",
            (name, server_id),
        ).fetchone():
            flash("Bu sunucu adı zaten kayıtlı.", "error")
        else:
            db.execute("UPDATE balance_server SET name = ? WHERE id = ?", (name, server_id))
            db.commit()
            flash("Sunucu adı güncellendi.", "success")
        return redirect(url_for("main.servers", _anchor="balance-servers"))

    host = request.form.get("host", "").strip()
    username = request.form.get("ssh_username", "root").strip()
    password = request.form.get("ssh_password", "")
    try:
        import ipaddress
        host = str(ipaddress.ip_address(host))
        port = int(request.form.get("ssh_port", "22"))
    except (ValueError, TypeError):
        flash("Geçerli bir IP adresi ve SSH portu girin.", "error")
        return redirect(url_for("main.servers", _anchor="balance-servers"))
    if not username or len(username) > 120 or not password or len(password) > 4096 or not 1 <= port <= 65535:
        flash("SSH kullanıcı adı, parola ve 1–65535 arası port gerekli.", "error")
        return redirect(url_for("main.servers", _anchor="balance-servers"))
    status_path = Path(current_app.config["DATABASE_PATH"]).resolve().parent / "https-status.json"
    try:
        https_status = json.loads(status_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        https_status = {}
    if https_status.get("stage") != "complete" or not https_status.get("domain"):
        flash("Otomatik kurulum için önce panelde HTTPS kurulumunu tamamlayın.", "error")
        return redirect(url_for("main.servers", _anchor="balance-servers"))
    if db.execute(
        "SELECT id FROM balance_server WHERE name = ? COLLATE NOCASE", (name,)
    ).fetchone():
        flash("Bu sunucu adı zaten kayıtlı.", "error")
        return redirect(url_for("main.servers", _anchor="balance-servers"))

    token = secrets.token_urlsafe(36)
    expires = (datetime.now(timezone.utc) + timedelta(minutes=20)).strftime("%Y-%m-%d %H:%M:%S")
    cursor = db.execute(
        """INSERT INTO balance_server
           (name, base_url, last_status, enrollment_token_hash, enrollment_expires_at,
            ssh_host, ssh_port, ssh_username, install_status, install_log)
           VALUES (?, ?, 'installing', ?, ?, ?, ?, ?, 'queued', '')""",
        (name, "agent://" + secrets.token_urlsafe(12), _token_hash(token), expires,
         host, port, username),
    )
    db.commit()
    app = current_app._get_current_object()
    threading.Thread(
        target=_provision_agent,
        args=(app, cursor.lastrowid, host, port, username, password, token),
        daemon=True,
        name=f"balance-install-{cursor.lastrowid}",
    ).start()
    flash("Sunucu eklendi. SSH üzerinden otomatik kurulum başlatıldı.", "success")
    return redirect(url_for("main.servers", _anchor="balance-servers"))


def _update_agent_remote(app, server_id, password):
    client = None
    with app.app_context():
        db = get_db()
        server = db.execute(
            """SELECT name, ssh_host, ssh_port, ssh_username, ssh_fingerprint
               FROM balance_server WHERE id=? AND agent_token_hash!=''""",
            (server_id,),
        ).fetchone()
        if not server:
            password = ""
            return
        try:
            import paramiko

            _install_log(db, server_id, "Panel üzerinden güvenli ajan güncellemesi başlatıldı.", "updating", "")
            client = paramiko.SSHClient()
            client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
            client.connect(
                hostname=server["ssh_host"],
                port=server["ssh_port"],
                username=server["ssh_username"],
                password=password,
                timeout=20,
                banner_timeout=20,
                auth_timeout=20,
                allow_agent=False,
                look_for_keys=False,
            )
            remote_key = client.get_transport().get_remote_server_key()
            fingerprint = "SHA256:" + base64.b64encode(
                hashlib.sha256(remote_key.asbytes()).digest()
            ).decode("ascii").rstrip("=")
            if server["ssh_fingerprint"] and server["ssh_fingerprint"] != fingerprint:
                raise RuntimeError("SSH sunucu parmak izi değişmiş; güncelleme güvenlik nedeniyle durduruldu.")
            if not server["ssh_fingerprint"]:
                db.execute(
                    "UPDATE balance_server SET ssh_fingerprint=? WHERE id=?",
                    (fingerprint, server_id),
                )
                db.commit()

            release_tag = "v" + str(app.config.get("APP_VERSION", "1.0.0"))
            script_url = (
                "https://raw.githubusercontent.com/kurnaz03/SeloVideoManager/"
                + release_tag + "/selovideomanager/deploy/update_balance_agent.sh"
            )
            command = (
                "curl --fail --silent --show-error --location "
                + shlex.quote(script_url)
                + " | "
                + ("bash -s -- " if server["ssh_username"] == "root" else "sudo -S -p '' bash -s -- ")
                + shlex.quote(release_tag)
            )
            _install_log(db, server_id, "Ajan dosyası indiriliyor ve servis panel üzerinden yeniden başlatılıyor.", "updating")
            stdin, stdout, _stderr = client.exec_command(command, get_pty=True, timeout=180)
            if server["ssh_username"] != "root":
                stdin.write(password + "\n")
                stdin.flush()
            stdin.channel.shutdown_write()

            log_buffer = []
            for line in iter(stdout.readline, ""):
                clean = line.rstrip().replace(password, "[gizli]")
                if clean:
                    log_buffer.append(clean)
                if len(log_buffer) >= 20:
                    _install_log(db, server_id, "\n".join(log_buffer), "updating")
                    log_buffer.clear()
            if log_buffer:
                _install_log(db, server_id, "\n".join(log_buffer), "updating")
            exit_code = stdout.channel.recv_exit_status()
            if exit_code:
                raise RuntimeError(f"Uzak ajan güncellemesi başarısız oldu (çıkış kodu {exit_code}).")

            try:
                _stdin, gpu_stdout, gpu_stderr = client.exec_command(
                    "nvidia-smi --query-gpu=name,driver_version --format=csv,noheader",
                    timeout=15,
                )
                gpu_output = gpu_stdout.read(4096).decode("utf-8", errors="replace").strip()
                gpu_error = gpu_stderr.read(2048).decode("utf-8", errors="replace").strip()
                gpu_code = gpu_stdout.channel.recv_exit_status()
                if gpu_code == 0 and gpu_output:
                    _install_log(db, server_id, "NVIDIA GPU hazır: " + gpu_output[:300], "updating")
                elif gpu_error:
                    _install_log(db, server_id, "NVIDIA GPU henüz hazır değil: " + gpu_error[:300], "updating")
            except Exception:
                pass

            db.execute(
                """UPDATE balance_server SET install_status='waiting_agent', last_error=''
                   WHERE id=?""",
                (server_id,),
            )
            db.commit()
            _install_log(db, server_id, "Ajan güncellendi; yeni ajan sinyali bekleniyor.", "waiting_agent", "")
        except Exception as error:
            message = str(error).replace(password, "[gizli]")[:1000]
            current_app.logger.exception("Balance agent update failed for server %s.", server_id)
            db.execute(
                "UPDATE balance_server SET install_status='failed', last_error=? WHERE id=?",
                (message, server_id),
            )
            db.commit()
            _install_log(db, server_id, "Ajan güncellemesi tamamlanamadı: " + message, "failed", message)
        finally:
            if client is not None:
                client.close()
            password = ""


@bp.post("/servers/balance/<int:server_id>/setup")
@login_required
def server_setup(server_id):
    db = get_db()
    row = db.execute(
        "SELECT id, name, agent_token_hash FROM balance_server WHERE id = ?",
        (server_id,),
    ).fetchone()
    if not row:
        flash("Sunucu bulunamadı.", "error")
        return redirect(url_for("main.servers", _anchor="balance-servers"))
    if row["agent_token_hash"]:
        flash("Bu sunucu daha önce eşleştirilmiş. Ajanı yeniden kurmadan önce mevcut kurulumu kaldırın.", "info")
        return redirect(url_for("main.servers", _anchor="balance-servers"))
    token = secrets.token_urlsafe(36)
    expires = (datetime.now(timezone.utc) + timedelta(minutes=20)).strftime("%Y-%m-%d %H:%M:%S")
    db.execute(
        "UPDATE balance_server SET enrollment_token_hash = ?, enrollment_expires_at = ? WHERE id = ?",
        (_token_hash(token), expires, server_id),
    )
    db.commit()
    return _render_install(server_id, row["name"], token)




@bp.post("/servers/balance/<int:server_id>/update-agent")
@login_required
def server_agent_update(server_id):
    db = get_db()
    row = db.execute(
        """SELECT id, name, ssh_host, ssh_port, ssh_username, ssh_fingerprint,
                  agent_token_hash, install_status, active_jobs
           FROM balance_server WHERE id=?""",
        (server_id,),
    ).fetchone()
    if not row or not row["agent_token_hash"]:
        flash("Güncellenecek eşleştirilmiş ajan bulunamadı.", "error")
        return redirect(url_for("main.servers", _anchor="balance-servers"))
    if not row["ssh_host"]:
        flash("Sunucuya panel üzerinden bağlanmak için kayıtlı SSH adresi bulunamadı.", "error")
        return redirect(url_for("main.servers", _anchor="balance-servers"))
    if row["active_jobs"]:
        flash("Sunucuda aktif iş var. İş tamamlandıktan sonra ajanı güncelleyin.", "error")
        return redirect(url_for("main.servers", _anchor="balance-servers"))
    if row["install_status"] in {"queued", "connecting", "installing", "updating"}:
        flash("Sunucu kurulumu veya ajan güncellemesi zaten sürüyor.", "info")
        return redirect(url_for("main.servers", _anchor="balance-servers"))

    password = request.form.get("ssh_password", "")
    if not password:
        return render_template(
            "balance_agent_update.html",
            server_name=row["name"],
            server_id=server_id,
            app_version=current_app.config["APP_VERSION"],
        )
    if len(password) > 4096:
        flash("SSH parolası geçersiz.", "error")
        return redirect(url_for("main.servers", _anchor="balance-servers"))

    db.execute(
        """UPDATE balance_server SET install_status='updating',
           install_log='', last_error='' WHERE id=?""",
        (server_id,),
    )
    db.commit()
    app = current_app._get_current_object()
    threading.Thread(
        target=_update_agent_remote,
        args=(app, server_id, password),
        daemon=True,
        name=f"balance-agent-update-{server_id}",
    ).start()
    password = ""
    flash("Ajan güncellemesi panel üzerinden başlatıldı. Sonucu sunucu günlüğünden takip edebilirsiniz.", "success")
    return redirect(url_for("main.servers", _anchor="balance-servers"))


@bp.post("/servers/balance/<int:server_id>/check")
@login_required
def server_check(server_id):
    row = get_db().execute(
        "SELECT agent_token_hash, last_seen_at FROM balance_server WHERE id = ?",
        (server_id,),
    ).fetchone()
    if not row:
        flash("Kontrol edilecek sunucu bulunamadı.", "error")
    elif not row["agent_token_hash"]:
        flash("Önce kurulum komutunu sunucuda çalıştırıp ajanı eşleştirin.", "info")
    else:
        cutoff = (datetime.now(timezone.utc) - timedelta(seconds=45)).strftime("%Y-%m-%d %H:%M:%S")
        online = bool(row["last_seen_at"] and row["last_seen_at"] >= cutoff)
        flash("Ajan çevrimiçi." if online else "Ajan çevrimdışı; servis ve ağ bağlantısını kontrol edin.",
              "success" if online else "error")
    return redirect(url_for("main.servers", _anchor="balance-servers"))


@bp.post("/servers/balance/<int:server_id>/delete")
@login_required
def server_delete(server_id):
    db = get_db()
    row = db.execute(
        "SELECT id, install_status FROM balance_server WHERE id = ?", (server_id,)
    ).fetchone()
    if row and row["install_status"] in {"queued", "connecting", "installing"}:
        flash("Bu sunucuya kurulum devam ediyor. Kurulum bitince tekrar deneyin.", "error")
        return redirect(url_for("main.servers", _anchor="balance-servers"))
    active = db.execute(
        """SELECT COUNT(*) FROM download_job
           WHERE worker_server_id = ? AND status IN ('downloading', 'paused', 'cancelling')""",
        (server_id,),
    ).fetchone()[0]
    if active:
        flash("Bu sunucuda çalışan iş var. Önce işi tamamlatın veya sunucunun bağlantısının kesilmesini bekleyin.", "error")
        return redirect(url_for("main.servers", _anchor="balance-servers"))
    if not row:
        flash("Silinecek sunucu bulunamadı.", "error")
    else:
        db.execute(
            """UPDATE download_job SET worker_server_id = NULL
               WHERE worker_server_id = ? AND status IN ('queued', 'pending_confirmation')""",
            (server_id,),
        )
        db.execute("DELETE FROM balance_server WHERE id = ?", (server_id,))
        db.commit()
        flash("Denge sunucusu kayıtlardan silindi.", "success")
    return redirect(url_for("main.servers", _anchor="balance-servers"))


@bp.post("/servers/balance/<int:server_id>/retry")
@login_required
def server_retry(server_id):
    db = get_db()
    row = db.execute(
        """SELECT id, name, ssh_host, ssh_port, ssh_username, agent_token_hash, install_status
           FROM balance_server WHERE id = ?""",
        (server_id,),
    ).fetchone()
    password = request.form.get("ssh_password", "")
    if not row:
        flash("Sunucu bulunamadı.", "error")
        return redirect(url_for("main.servers", _anchor="balance-servers"))
    if row["agent_token_hash"]:
        flash("Ajan bu sunucuyla daha önce eşleşmiş. Güvenli yeniden kurulum için kaydı kaldırıp sunucuyu tekrar ekleyin.", "error")
        return redirect(url_for("main.servers", _anchor="balance-servers"))
    if row["install_status"] != "failed" or not row["ssh_host"]:
        flash("Bu sunucu SSH üzerinden tekrar kuruluma uygun değil.", "error")
        return redirect(url_for("main.servers", _anchor="balance-servers"))
    if not password or len(password) > 4096:
        flash("SSH parolasını girin.", "error")
        return redirect(url_for("main.servers", _anchor="balance-servers"))
    token = secrets.token_urlsafe(36)
    expires = (datetime.now(timezone.utc) + timedelta(minutes=20)).strftime("%Y-%m-%d %H:%M:%S")
    db.execute(
        """UPDATE balance_server SET enrollment_token_hash = ?, enrollment_expires_at = ?,
           install_status = 'queued', install_log = '', last_error = '', last_status = 'installing'
           WHERE id = ?""",
        (_token_hash(token), expires, server_id),
    )
    db.commit()
    app = current_app._get_current_object()
    threading.Thread(
        target=_provision_agent,
        args=(app, server_id, row["ssh_host"], row["ssh_port"], row["ssh_username"], password, token),
        daemon=True,
        name=f"balance-install-{server_id}",
    ).start()
    flash("SSH üzerinden otomatik kurulum yeniden başlatıldı.", "success")
    return redirect(url_for("main.servers", _anchor="balance-servers"))


@bp.get("/api/balance/servers/status")
@login_required
def server_status():
    rows = get_db().execute(
        """SELECT id, last_status, install_status, install_log, last_error, last_seen_at
           FROM balance_server ORDER BY id"""
    ).fetchall()
    return jsonify(servers=[dict(row) for row in rows])


@bp.post("/api/balance/agent/enroll")
@csrf.exempt
def agent_enroll():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify(error="Geçersiz istek."), 400
    name = payload.get("name", "")
    enrollment_token = payload.get("enrollment_token", "")
    if not isinstance(name, str) or not isinstance(enrollment_token, str):
        return jsonify(error="Sunucu adı veya kayıt anahtarı geçersiz."), 400
    row = get_db().execute(
        """SELECT id, name, enrollment_expires_at FROM balance_server
           WHERE enrollment_token_hash = ?""",
        (_token_hash(enrollment_token),),
    ).fetchone()
    if not row or not secrets.compare_digest(row["name"], name):
        return jsonify(error="Kayıt anahtarı geçersiz veya daha önce kullanılmış."), 403
    if not row["enrollment_expires_at"] or row["enrollment_expires_at"] < _now_utc():
        return jsonify(error="Kayıt anahtarının süresi dolmuş. Panelden yeni komut oluşturun."), 410

    agent_token = secrets.token_urlsafe(48)
    db = get_db()
    db.execute(
        """UPDATE balance_server SET enrollment_token_hash = '', enrollment_expires_at = '',
           agent_token_hash = ?, last_status = 'offline', last_error = '', last_checked_at = ?
           WHERE id = ?""",
        (_token_hash(agent_token), _now_utc(), row["id"]),
    )
    db.commit()
    return jsonify(ok=True, agent_token=agent_token)


@bp.post("/api/balance/agent/heartbeat")
@csrf.exempt
def agent_heartbeat():
    server = _agent_from_request()
    if not server:
        return jsonify(error="Ajan anahtarı geçersiz veya devre dışı."), 401
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify(error="Geçersiz ölçüm verisi."), 400
    db = get_db()
    db.execute(
        """UPDATE balance_server SET
           last_status = 'online', last_error = '', last_seen_at = ?, last_checked_at = ?,
           last_version = ?, hostname = ?, platform = ?, cpu_cores = ?, load_1m = ?,
           ram_total_gib = ?, ram_used_percent = ?, disk_total_gib = ?, disk_free_gib = ?,
           gpu_name = ?, gpu_driver = ?, gpu_status = ?, active_jobs = ?,
           network_rx_mbps = ?, network_tx_mbps = ?,
           install_status = CASE WHEN install_status IN ('waiting_agent', 'installing', 'connecting')
                                 THEN 'complete' ELSE install_status END
           WHERE id = ?""",
        (
            _now_utc(), _now_utc(),
            str(payload.get("agent_version") or "1")[:32],
            str(payload.get("hostname") or "")[:120],
            str(payload.get("platform") or "")[:200],
            _number(payload, "cpu_cores", 1, 1024, True),
            _number(payload, "load_1m", 0, 100000),
            _number(payload, "ram_total_gib", 0, 1000000),
            _number(payload, "ram_used_percent", 0, 100, True),
            _number(payload, "disk_total_gib", 0, 100000000),
            _number(payload, "disk_free_gib", 0, 100000000),
            str(payload.get("gpu_name") or "")[:160],
            str(payload.get("gpu_driver") or "")[:40],
            str(payload.get("gpu_status") or "unknown")[:40],
            _number(payload, "active_jobs", 0, 1, True) or 0,
            _number(payload, "network_rx_mbps", 0, 1000000),
            _number(payload, "network_tx_mbps", 0, 1000000),
            server["id"],
        ),
    )
    db.commit()
    # A newly online worker can pick up queued work that was waiting on the main server.
    from .downloader import _choose_worker_server
    queued_jobs = db.execute(
        """SELECT id, source_type FROM download_job
           WHERE status = 'queued' AND worker_server_id IS NULL
           ORDER BY priority DESC, id LIMIT 50"""
    ).fetchall()
    for queued_job in queued_jobs:
        worker_server_id = _choose_worker_server(db, queued_job["source_type"])
        if worker_server_id is not None:
            db.execute(
                """UPDATE download_job SET worker_server_id = ?, updated_at = CURRENT_TIMESTAMP
                   WHERE id = ? AND status = 'queued' AND worker_server_id IS NULL""",
                (worker_server_id, queued_job["id"]),
            )
    db.commit()
    return jsonify(ok=True, server_id=server["id"])


@bp.post("/api/balance/agent/jobs/claim")
@csrf.exempt
def agent_claim():
    server = _agent_from_request()
    if not server:
        return jsonify(error="Ajan anahtarı geçersiz veya devre dışı."), 401
    db = get_db()
    row = db.execute(
        """SELECT * FROM download_job
           WHERE status = 'queued' AND worker_server_id = ?
           ORDER BY priority DESC, id LIMIT 1""",
        (server["id"],),
    ).fetchone()
    if not row:
        return jsonify(job=None)
    changed = db.execute(
        """UPDATE download_job SET status = 'downloading', priority = 0,
           worker_active = 1, process_pid = NULL, updated_at = CURRENT_TIMESTAMP
           WHERE id = ? AND status = 'queued' AND worker_server_id = ?""",
        (row["id"], server["id"]),
    ).rowcount
    db.commit()
    if not changed:
        return jsonify(job=None)
    job = dict(row)
    job["status"] = "downloading"
    return jsonify(job=job)


def _owned_job(server, job_id):
    return get_db().execute(
        """SELECT * FROM download_job WHERE id = ? AND worker_server_id = ?
           AND status = 'downloading'""",
        (job_id, server["id"]),
    ).fetchone()


@bp.get("/api/balance/agent/jobs/<int:job_id>/control")
@csrf.exempt
def agent_control(job_id):
    server = _agent_from_request()
    if not server:
        return jsonify(error="Ajan anahtarı geçersiz."), 401
    row = get_db().execute(
        """SELECT status, pause_requested, cancel_requested FROM download_job
           WHERE id = ? AND worker_server_id = ?""",
        (job_id, server["id"]),
    ).fetchone()
    if not row:
        return jsonify(active=False, status="reassigned")
    return jsonify(
        active=True, status=row["status"],
        pause_requested=bool(row["pause_requested"]),
        cancel_requested=bool(row["cancel_requested"]),
    )


@bp.post("/api/balance/agent/jobs/<int:job_id>/cancelled")
@csrf.exempt
def agent_cancelled(job_id):
    server = _agent_from_request()
    if not server:
        return jsonify(error="Ajan anahtarı geçersiz."), 401
    db = get_db()
    row = db.execute(
        "SELECT * FROM download_job WHERE id = ? AND worker_server_id = ?",
        (job_id, server["id"]),
    ).fetchone()
    if row:
        try:
            from .downloader import _target_directory
            (_target_directory(row) / f".selo-balance-{job_id}.part").unlink(missing_ok=True)
        except OSError:
            pass
    changed = db.execute(
        """UPDATE download_job SET status = 'cancelled', worker_active = 0,
           process_pid = NULL, pause_requested = 0, cancel_requested = 0,
           speed = '', eta_seconds = NULL, error = 'İndirme iptal edildi.',
           error_report = 'İş denge sunucusunda kullanıcı tarafından iptal edildi.',
           updated_at = CURRENT_TIMESTAMP
           WHERE id = ? AND worker_server_id = ? AND status IN ('downloading', 'paused', 'cancelling')""",
        (job_id, server["id"]),
    ).rowcount
    db.commit()
    if not changed:
        return jsonify(error="İş bu ajana ait değil veya artık etkin değil."), 409
    return jsonify(ok=True, status="cancelled")


@bp.post("/api/balance/agent/jobs/<int:job_id>/progress")
@csrf.exempt
def agent_progress(job_id):
    server = _agent_from_request()
    if not server:
        return jsonify(error="Ajan anahtarı geçersiz."), 401
    job = _owned_job(server, job_id)
    if not job:
        return jsonify(error="İş bu ajana ait değil veya artık etkin değil."), 409
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify(error="Geçersiz ilerleme verisi."), 400
    progress = _number(payload, "progress", 0, 99.9)
    if progress is None:
        return jsonify(error="İlerleme değeri geçersiz."), 400
    speed = str(payload.get("speed") or "")[:80]
    eta = _number(payload, "eta_seconds", 0, 365 * 24 * 3600, True)
    db = get_db()
    db.execute(
        """UPDATE download_job SET progress = ?, speed = ?, eta_seconds = ?,
           updated_at = CURRENT_TIMESTAMP WHERE id = ? AND worker_server_id = ? AND status = 'downloading'""",
        (progress, speed, eta, job_id, server["id"]),
    )
    db.commit()
    return jsonify(ok=True)


@bp.put("/api/balance/agent/jobs/<int:job_id>/chunks")
@csrf.exempt
def agent_upload_chunk(job_id):
    server = _agent_from_request()
    if not server:
        return jsonify(error="Ajan anahtarı geçersiz."), 401
    job = _owned_job(server, job_id)
    if not job:
        return jsonify(error="İş bu ajana ait değil veya artık etkin değil."), 409
    if request.content_length is None or request.content_length > MAX_CHUNK_BYTES:
        return jsonify(error="Dosya parçası boyutu geçersiz."), 413
    offset = request.headers.get("X-Chunk-Offset", "")
    total = request.headers.get("X-Chunk-Total", "")
    try:
        offset = int(offset)
        total = int(total)
    except (TypeError, ValueError):
        return jsonify(error="Dosya aktarım bilgisi eksik."), 400
    if offset < 0 or total <= 0 or total > MAX_REMOTE_FILE_BYTES or offset >= total:
        return jsonify(error="Dosya aktarım bilgisi geçersiz."), 400
    data = request.get_data(cache=False)
    if not data or len(data) > MAX_CHUNK_BYTES or offset + len(data) > total:
        return jsonify(error="Dosya parçası geçersiz."), 400

    from .downloader import _target_directory
    try:
        target_dir = _target_directory(job)
        target_dir.mkdir(parents=True, exist_ok=True)
        free_bytes = shutil.disk_usage(target_dir).free
    except OSError as error:
        return jsonify(error=f"Medya klasörü yazılamıyor: {error.strerror or error}"), 507
    if offset == 0 and total > max(0, free_bytes - 256 * 1024 * 1024):
        return jsonify(error="Ana sunucuda dosya aktarımı için yeterli boş disk alanı yok."), 507
    target = target_dir / f".selo-balance-{job_id}.part"
    if offset == 0:
        mode = "wb"
    else:
        try:
            if target.stat().st_size != offset:
                return jsonify(error="Dosya parçası sırası tutmuyor."), 409
        except OSError:
            return jsonify(error="Önceki dosya parçası bulunamadı."), 409
        mode = "ab"
    with target.open(mode) as output:
        output.write(data)
        output.flush()
    return jsonify(ok=True, received=offset + len(data), total=total)


@bp.post("/api/balance/agent/jobs/<int:job_id>/finish")
@csrf.exempt
def agent_finish(job_id):
    server = _agent_from_request()
    if not server:
        return jsonify(error="Ajan anahtarı geçersiz."), 401
    row = _owned_job(server, job_id)
    if not row:
        return jsonify(error="İş bu ajana ait değil veya artık etkin değil."), 409
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify(error="Dosya bilgisi geçersiz."), 400
    size = _number(payload, "size", 1, MAX_REMOTE_FILE_BYTES, True)
    filename = payload.get("filename", "")
    if size is None or not isinstance(filename, str):
        return jsonify(error="Dosya boyutu veya adı geçersiz."), 400
    filename = Path(filename.replace("\\", "/")).name
    filename = secure_filename(filename)[:240]
    from .downloader import (
        VIDEO_EXTENSIONS, _register_media_file, _register_series_episode,
        _safe_component, _target_directory, _unique_path,
    )
    suffix = Path(filename).suffix.lower()
    if suffix not in VIDEO_EXTENSIONS:
        return jsonify(error="Ajan desteklenmeyen dosya biçimi gönderdi."), 400
    try:
        target_dir = _target_directory(row)
        source = target_dir / f".selo-balance-{job_id}.part"
        if not source.is_file() or source.stat().st_size != size:
            return jsonify(error="Aktarılan dosyanın boyutu uyuşmuyor."), 409
        target_dir.mkdir(parents=True, exist_ok=True)
        target = _unique_path(target_dir / _safe_component(filename))
        source.replace(target)
        app = current_app._get_current_object()
        _register_media_file(app, row, target)
        _register_series_episode(app, row, target)
        db = get_db()
        db.execute(
            """UPDATE download_job SET status = 'completed', progress = 100, file_path = ?,
               error = '', error_report = '', process_pid = NULL, worker_active = 0,
               speed = '', eta_seconds = 0, downloaded_bytes = ?, updated_at = CURRENT_TIMESTAMP
               WHERE id = ? AND worker_server_id = ?""",
            (str(target), size, job_id, server["id"]),
        )
        db.commit()
        return jsonify(ok=True, status="completed")
    except Exception as error:
        current_app.logger.exception("Balanced download job %s could not be finalized.", job_id)
        return jsonify(error=str(error)[:500]), 500


@bp.post("/api/balance/agent/jobs/<int:job_id>/fail")
@csrf.exempt
def agent_fail(job_id):
    server = _agent_from_request()
    if not server:
        return jsonify(error="Ajan anahtarı geçersiz."), 401
    row = _owned_job(server, job_id)
    if not row:
        return jsonify(error="İş bu ajana ait değil veya artık etkin değil."), 409
    payload = request.get_json(silent=True) or {}
    reason = str(payload.get("error") or "Denge sunucusunda indirme başarısız oldu.")[:1200]
    row = _owned_job(server, job_id)
    if row:
        try:
            from .downloader import _target_directory
            (_target_directory(row) / f".selo-balance-{job_id}.part").unlink(missing_ok=True)
        except OSError:
            pass
    db = get_db()
    db.execute(
        """UPDATE download_job SET status = 'queued', worker_server_id = NULL,
           worker_active = 0, process_pid = NULL, progress = 0, speed = '', eta_seconds = NULL,
           downloaded_bytes = 0, error = 'Denge sunucusu başarısız oldu; ana sunucuda yeniden deneniyor.',
           error_report = ?, updated_at = CURRENT_TIMESTAMP
           WHERE id = ? AND worker_server_id = ? AND status = 'downloading'""",
        (reason, job_id, server["id"]),
    )
    db.commit()
    return jsonify(ok=True, status="queued_on_main")
