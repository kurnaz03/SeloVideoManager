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
from .ssh_host_key import PinnedHostKeyPolicy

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
            client.set_missing_host_key_policy(PinnedHostKeyPolicy(server["ssh_fingerprint"]))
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

def _update_agent_remote(app, server_id, password):
    client = None
    sftp = None
    remote_script = None
    with app.app_context():
        db = get_db()
        server = db.execute(
            "SELECT name, ssh_host, ssh_port, ssh_username, ssh_fingerprint FROM balance_server WHERE id=?",
            (server_id,),
        ).fetchone()
        if not server:
            password = ""
            return
        try:
            import paramiko

            _install_log(db, server_id, "Ajan güncellemesi için SSH bağlantısı kuruluyor.", "connecting", "")
            client = paramiko.SSHClient()
            client.set_missing_host_key_policy(PinnedHostKeyPolicy(server["ssh_fingerprint"]))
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
            if not server["ssh_fingerprint"] or server["ssh_fingerprint"] != fingerprint:
                raise RuntimeError("SSH sunucu parmak izi uyuşmuyor; ajan güncellemesi güvenlik nedeniyle durduruldu.")

            local_script = Path(__file__).resolve().parent / "deploy" / "update_balance_agent.sh"
            script_text = local_script.read_text(encoding="utf-8")
            remote_script = f"/tmp/selovideomanager-agent-update-{server_id}-{secrets.token_hex(6)}.sh"
            sftp = client.open_sftp()
            with sftp.file(remote_script, "w") as remote_file:
                remote_file.write(script_text)
            sftp.chmod(remote_script, 0o700)

            release_tag = "v" + str(app.config.get("APP_VERSION", "1.0.0"))
            username = server["ssh_username"]
            command = (
                ("bash " if username == "root" else "sudo -S -p '' bash ")
                + shlex.quote(remote_script)
                + " "
                + shlex.quote(release_tag)
            )
            _install_log(db, server_id, f"Resmî {release_tag} ajan güncellemesi başlatılıyor.", "updating")
            stdin, stdout, stderr = client.exec_command(command, get_pty=username != "root")
            if username != "root":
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
                detail = stderr.read().decode("utf-8", "replace").replace(password, "[gizli]").strip()
                raise RuntimeError(detail[:900] or f"Uzak ajan güncellemesi başarısız oldu (çıkış kodu {exit_code}).")

            _install_log(
                db, server_id,
                f"{release_tag} ajan dosyası kuruldu; yeni çevrimiçi sinyal bekleniyor.",
                "waiting_agent", "",
            )
        except Exception as error:
            message = str(error).replace(password, "[gizli]")[:1000]
            current_app.logger.exception("Balance server agent update failed for server %s.", server_id)
            _install_log(db, server_id, "Ajan güncellemesi tamamlanamadı: " + message, "failed", message)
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
        try:
            import ipaddress
            host = str(ipaddress.ip_address(request.form.get("host", "").strip()))
            port = int(request.form.get("ssh_port", "22"))
        except (ValueError, TypeError):
            flash("Geçerli bir IP adresi ve SSH portu girin.", "error")
            return redirect(url_for("main.servers", _anchor="balance-servers"))
        username = request.form.get("ssh_username", "").strip()
        if not username or len(username) > 120 or not 1 <= port <= 65535:
            flash("SSH kullanıcı adı ve 1–65535 arası port gerekli.", "error")
            return redirect(url_for("main.servers", _anchor="balance-servers"))
        row = db.execute(
            "SELECT id, name, ssh_host, ssh_port, ssh_username, install_status FROM balance_server WHERE id = ?",
            (server_id,),
        ).fetchone()
        if not row:
            flash("Düzenlenecek sunucu bulunamadı.", "error")
        elif row["install_status"] in {"queued", "connecting", "installing", "updating", "restarting"}:
            flash("Kurulum, güncelleme veya yeniden başlatma sürerken sunucu bilgileri değiştirilemez.", "error")
        elif db.execute(
            "SELECT id FROM balance_server WHERE name = ? COLLATE NOCASE AND id != ?",
            (name, server_id),
        ).fetchone():
            flash("Bu sunucu adı zaten kayıtlı.", "error")
        else:
            endpoint_changed = (
                host != row["ssh_host"] or port != row["ssh_port"] or username != row["ssh_username"]
            )
            db.execute(
                """UPDATE balance_server SET name = ?, ssh_host = ?, ssh_port = ?,
                   ssh_username = ?, ssh_fingerprint = CASE WHEN ? THEN '' ELSE ssh_fingerprint END
                   WHERE id = ?""",
                (name, host, port, username, int(endpoint_changed), server_id),
            )
            db.commit()
            flash(
                "Sunucu bilgileri güncellendi. SSH adresi değiştiği için yeni sunucu parmak izi ilk bağlantıda alınacak."
                if endpoint_changed else "Sunucu bilgileri güncellendi.",
                "success",
            )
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
                  agent_token_hash, install_status, install_log, active_jobs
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
        # A previous release could leave an empty-log update stuck before its worker started.
        orphaned_update = row["install_status"] == "updating" and not str(row["install_log"] or "").strip()
        if not orphaned_update:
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
           install_log='Ajan güncellemesi panelden başlatıldı.', last_error='' WHERE id=?""",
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




def _repair_nvidia_gpu_remote(app, server_id, password):
    client = None
    sftp = None
    remote_script = None
    with app.app_context():
        db = get_db()
        server = db.execute(
            "SELECT name, ssh_host, ssh_port, ssh_username, ssh_fingerprint FROM balance_server WHERE id=?",
            (server_id,),
        ).fetchone()
        if not server:
            password = ""
            return
        try:
            import paramiko

            _install_log(db, server_id, "NVIDIA sürücü onarımı için SSH bağlantısı kuruluyor.", "repairing_gpu", "")
            client = paramiko.SSHClient()
            client.set_missing_host_key_policy(PinnedHostKeyPolicy(server["ssh_fingerprint"]))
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
            if not server["ssh_fingerprint"] or server["ssh_fingerprint"] != fingerprint:
                raise RuntimeError("SSH sunucu parmak izi uyuşmuyor; GPU onarımı güvenlik nedeniyle durduruldu.")

            local_script = Path(__file__).resolve().parent / "deploy" / "repair_nvidia_gpu.sh"
            script_text = local_script.read_text(encoding="utf-8")
            remote_script = f"/tmp/selovideomanager-gpu-repair-{server_id}-{secrets.token_hex(6)}.sh"
            sftp = client.open_sftp()
            with sftp.file(remote_script, "w") as remote_file:
                remote_file.write(script_text)
            sftp.chmod(remote_script, 0o700)

            username = server["ssh_username"]
            command = (
                ("bash " if username == "root" else "sudo -S -p '' bash ")
                + shlex.quote(remote_script)
                + " 2>&1"
            )
            _install_log(db, server_id, "Debian çekirdek başlıkları ve NVIDIA DKMS sürücüsü kuruluyor.", "repairing_gpu")
            stdin, stdout, _stderr = client.exec_command(command, get_pty=username != "root")
            if username != "root":
                stdin.write(password + "\n")
                stdin.flush()
            stdin.channel.shutdown_write()

            gpu_ready = False
            log_buffer = []
            for line in iter(stdout.readline, ""):
                clean = line.rstrip().replace(password, "[gizli]")
                if "GPU_STATUS_READY=1" in clean:
                    gpu_ready = True
                if clean:
                    log_buffer.append(clean)
                if len(log_buffer) >= 20:
                    _install_log(db, server_id, "\n".join(log_buffer), "repairing_gpu")
                    log_buffer.clear()
            if log_buffer:
                _install_log(db, server_id, "\n".join(log_buffer), "repairing_gpu")
            exit_code = stdout.channel.recv_exit_status()
            if exit_code:
                raise RuntimeError(f"NVIDIA sürücü onarımı başarısız oldu (çıkış kodu {exit_code}). Ayrıntılar sunucu günlüğünde.")

            if gpu_ready:
                _install_log(
                    db, server_id,
                    "nvidia-smi GPU'yu doğruladı; sürücü hazır, yeniden başlatma gerekmedi.",
                    "complete", "",
                )
            else:
                _install_log(
                    db, server_id,
                    "GPU sürücüsü kuruldu; modülün etkinleşmesi için sunucu yeniden başlatılıyor.",
                    "restarting", "",
                )
        except Exception as error:
            message = str(error).replace(password, "[gizli]")[:1000]
            current_app.logger.exception("NVIDIA GPU repair failed for server %s.", server_id)
            _install_log(db, server_id, "GPU sürücü onarımı tamamlanamadı: " + message, "failed", message)
        finally:
            if sftp is not None:
                try:
                    if remote_script:
                        sftp.remove(remote_script)
                except OSError:
                    pass
                sftp.close()
            if client is not None:
                client.close()
            password = ""



@bp.post("/servers/balance/<int:server_id>/repair-gpu")
@login_required
def server_gpu_repair(server_id):
    db = get_db()
    row = db.execute(
        """SELECT id, name, ssh_host, ssh_port, ssh_username, ssh_fingerprint,
                  agent_token_hash, gpu_name, gpu_status, install_status, active_jobs
           FROM balance_server WHERE id=?""",
        (server_id,),
    ).fetchone()
    if not row or not row["agent_token_hash"]:
        flash("GPU onarımı için eşleştirilmiş denge sunucusu bulunamadı.", "error")
        return redirect(url_for("main.servers", _anchor="balance-servers"))
    if not row["ssh_host"] or not row["ssh_fingerprint"]:
        flash("Kayıtlı SSH adresi veya güvenli sunucu parmak izi eksik.", "error")
        return redirect(url_for("main.servers", _anchor="balance-servers"))
    if "nvidia" not in str(row["gpu_name"] or "").lower():
        flash("Bu sunucuda NVIDIA GPU algılanmıyor.", "error")
        return redirect(url_for("main.servers", _anchor="balance-servers"))
    busy_states = {"queued", "connecting", "installing", "updating", "repairing_gpu", "restarting", "shutting_down"}
    if row["install_status"] in busy_states:
        flash("Sunucuda başka bir kurulum veya yönetim işlemi sürüyor.", "info")
        return redirect(url_for("main.servers", _anchor="balance-servers"))
    active_downloads = db.execute(
        """SELECT COUNT(*) FROM download_job
           WHERE worker_server_id=? AND status IN ('downloading', 'paused', 'cancelling')""",
        (server_id,),
    ).fetchone()[0]
    if row["active_jobs"] or active_downloads:
        flash("Sunucuda aktif medya işi var. Önce işlerin bitmesini bekleyin.", "error")
        return redirect(url_for("main.servers", _anchor="balance-servers"))

    password = request.form.get("ssh_password", "")
    if not password:
        return render_template(
            "balance_gpu_repair.html",
            server_name=row["name"],
            server_id=server_id,
        )
    if len(password) > 4096:
        flash("SSH parolası geçersiz.", "error")
        return redirect(url_for("main.servers", _anchor="balance-servers"))

    db.execute(
        "UPDATE balance_server SET install_status='repairing_gpu', install_log='', last_error='' WHERE id=?",
        (server_id,),
    )
    db.commit()
    app = current_app._get_current_object()
    threading.Thread(
        target=_repair_nvidia_gpu_remote,
        args=(app, server_id, password),
        daemon=True,
        name=f"balance-gpu-repair-{server_id}",
    ).start()
    password = ""
    flash("NVIDIA sürücü ve nvidia-smi kurulumu panelden başlatıldı. GPU hazır olursa yeniden başlatma gerekmez; gerekirse sunucu otomatik yeniden başlar.", "success")
    return redirect(url_for("main.servers", _anchor="balance-servers"))




def _diagnose_nvidia_gpu_remote(app, server_id, password):
    client = None
    sftp = None
    remote_script = None
    with app.app_context():
        db = get_db()
        server = db.execute(
            "SELECT name, ssh_host, ssh_port, ssh_username, ssh_fingerprint FROM balance_server WHERE id=?",
            (server_id,),
        ).fetchone()
        if not server:
            password = ""
            return
        try:
            import paramiko

            _install_log(db, server_id, "GPU tanısı için SSH bağlantısı kuruluyor.", "diagnosing_gpu", "")
            client = paramiko.SSHClient()
            client.set_missing_host_key_policy(PinnedHostKeyPolicy(server["ssh_fingerprint"]))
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
            if not server["ssh_fingerprint"] or server["ssh_fingerprint"] != fingerprint:
                raise RuntimeError("SSH sunucu parmak izi uyuşmuyor; GPU tanısı güvenlik nedeniyle durduruldu.")

            local_script = Path(__file__).resolve().parent / "deploy" / "diagnose_nvidia_gpu.sh"
            script_text = local_script.read_text(encoding="utf-8")
            remote_script = f"/tmp/selovideomanager-gpu-diagnose-{server_id}-{secrets.token_hex(6)}.sh"
            sftp = client.open_sftp()
            with sftp.file(remote_script, "w") as remote_file:
                remote_file.write(script_text)
            sftp.chmod(remote_script, 0o700)

            username = server["ssh_username"]
            command = (
                ("bash " if username == "root" else "sudo -S -p '' bash ")
                + shlex.quote(remote_script)
                + " 2>&1"
            )
            _install_log(db, server_id, "Çekirdek, Secure Boot, DKMS ve NVIDIA modül durumu okunuyor.", "diagnosing_gpu")
            stdin, stdout, _stderr = client.exec_command(command, get_pty=username != "root")
            if username != "root":
                stdin.write(password + "\\n")
                stdin.flush()
            stdin.channel.shutdown_write()

            log_buffer = []
            for line in iter(stdout.readline, ""):
                clean = line.rstrip().replace(password, "[gizli]")
                if clean:
                    log_buffer.append(clean)
                if len(log_buffer) >= 20:
                    _install_log(db, server_id, "\\n".join(log_buffer), "diagnosing_gpu")
                    log_buffer.clear()
            if log_buffer:
                _install_log(db, server_id, "\\n".join(log_buffer), "diagnosing_gpu")
            exit_code = stdout.channel.recv_exit_status()
            if exit_code:
                raise RuntimeError(f"GPU tanı komutu başarısız oldu (çıkış kodu {exit_code}).")
            _install_log(db, server_id, "GPU tanısı tamamlandı; ayrıntılar bu sunucunun işlem günlüğünde.", "complete", "")
        except Exception as error:
            message = str(error).replace(password, "[gizli]")[:1000]
            current_app.logger.exception("NVIDIA GPU diagnosis failed for server %s.", server_id)
            _install_log(db, server_id, "GPU tanısı tamamlanamadı: " + message, "failed", message)
        finally:
            if sftp is not None:
                try:
                    if remote_script:
                        sftp.remove(remote_script)
                except OSError:
                    pass
                sftp.close()
            if client is not None:
                client.close()
            password = ""



@bp.post("/servers/balance/<int:server_id>/diagnose-gpu")
@login_required
def server_gpu_diagnose(server_id):
    db = get_db()
    row = db.execute(
        """SELECT id, name, ssh_host, ssh_port, ssh_username, ssh_fingerprint,
                  agent_token_hash, gpu_name, install_status, active_jobs
           FROM balance_server WHERE id=?""",
        (server_id,),
    ).fetchone()
    if not row or not row["agent_token_hash"]:
        flash("GPU tanısı için eşleştirilmiş denge sunucusu bulunamadı.", "error")
        return redirect(url_for("main.servers", _anchor="balance-servers"))
    if not row["ssh_host"] or not row["ssh_fingerprint"]:
        flash("Kayıtlı SSH adresi veya güvenli sunucu parmak izi eksik.", "error")
        return redirect(url_for("main.servers", _anchor="balance-servers"))
    if "nvidia" not in str(row["gpu_name"] or "").lower():
        flash("Bu sunucuda NVIDIA GPU algılanmıyor.", "error")
        return redirect(url_for("main.servers", _anchor="balance-servers"))
    busy_states = {"queued", "connecting", "installing", "updating", "repairing_gpu", "diagnosing_gpu", "restarting", "shutting_down"}
    if row["install_status"] in busy_states:
        flash("Sunucuda başka bir kurulum veya yönetim işlemi sürüyor.", "info")
        return redirect(url_for("main.servers", _anchor="balance-servers"))
    active_downloads = db.execute(
        """SELECT COUNT(*) FROM download_job
           WHERE worker_server_id=? AND status IN ('downloading', 'paused', 'cancelling')""",
        (server_id,),
    ).fetchone()[0]
    if row["active_jobs"] or active_downloads:
        flash("Sunucuda aktif medya işi var. Önce işlerin bitmesini bekleyin.", "error")
        return redirect(url_for("main.servers", _anchor="balance-servers"))

    password = request.form.get("ssh_password", "")
    if not password:
        return render_template("balance_gpu_diagnose.html", server_name=row["name"], server_id=server_id)
    if len(password) > 4096:
        flash("SSH parolası geçersiz.", "error")
        return redirect(url_for("main.servers", _anchor="balance-servers"))

    db.execute(
        "UPDATE balance_server SET install_status='diagnosing_gpu', install_log='', last_error='' WHERE id=?",
        (server_id,),
    )
    db.commit()
    app = current_app._get_current_object()
    threading.Thread(
        target=_diagnose_nvidia_gpu_remote,
        args=(app, server_id, password),
        daemon=True,
        name=f"balance-gpu-diagnose-{server_id}",
    ).start()
    password = ""
    flash("GPU tanısı panel üzerinden başlatıldı. Sunucu yeniden başlatılmayacak.", "success")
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


def _remote_power_action(app, server_id, action, password):
    client = None
    with app.app_context():
        db = get_db()
        row = db.execute(
            """SELECT name, ssh_host, ssh_port, ssh_username, ssh_fingerprint
               FROM balance_server WHERE id = ?""",
            (server_id,),
        ).fetchone()
        if not row:
            return
        try:
            import paramiko
            client = paramiko.SSHClient()
            client.set_missing_host_key_policy(PinnedHostKeyPolicy(row["ssh_fingerprint"]))
            client.connect(
                hostname=row["ssh_host"], port=row["ssh_port"], username=row["ssh_username"],
                password=password, timeout=20, banner_timeout=20, auth_timeout=20,
                allow_agent=False, look_for_keys=False,
            )
            remote_key = client.get_transport().get_remote_server_key()
            fingerprint = "SHA256:" + base64.b64encode(
                hashlib.sha256(remote_key.asbytes()).digest()
            ).decode("ascii").rstrip("=")
            if not row["ssh_fingerprint"] or row["ssh_fingerprint"] != fingerprint:
                raise RuntimeError("SSH sunucu parmak izi uyuşmuyor; güç komutu güvenlik nedeniyle durduruldu.")
            command = "systemctl reboot" if action == "restart" else "systemctl poweroff"
            if row["ssh_username"] != "root":
                command = "sudo -S -p '' " + command
            _install_log(db, server_id, "Panelden güç komutu gönderiliyor: " + action)
            stdin, stdout, stderr = client.exec_command(command, get_pty=row["ssh_username"] != "root")
            if row["ssh_username"] != "root":
                stdin.write(password + "\n")
                stdin.flush()
            stdin.channel.shutdown_write()
            try:
                exit_code = stdout.channel.recv_exit_status()
            except Exception:
                exit_code = -1
            if exit_code not in (0, -1):
                message = stderr.read().decode("utf-8", "replace").replace(password, "[gizli]").strip()
                raise RuntimeError(message or f"Uzak güç komutu başarısız oldu (çıkış kodu {exit_code}).")
            result = "Sunucunun yeniden başlatma komutu kabul edildi." if action == "restart" else "Sunucunun kapatma komutu kabul edildi."
            _install_log(db, server_id, result)
        except Exception as error:
            message = str(error).replace(password, "[gizli]")[:1000]
            current_app.logger.exception("Balance server power action failed for server %s.", server_id)
            _install_log(db, server_id, "Güç işlemi tamamlanamadı: " + message, error=message)
            db.execute(
                "UPDATE balance_server SET install_status = 'complete' WHERE id = ?",
                (server_id,),
            )
            db.commit()
        finally:
            if client is not None:
                client.close()
            password = ""


@bp.post("/servers/balance/<int:server_id>/power")
@login_required
def server_power(server_id):
    action = request.form.get("action", "").strip()
    if action not in {"restart", "shutdown"}:
        flash("Sunucu işlemi geçersiz.", "error")
        return redirect(url_for("main.servers", _anchor="balance-servers"))
    db = get_db()
    row = db.execute(
        """SELECT id, name, ssh_host, ssh_port, ssh_username, ssh_fingerprint,
                  agent_token_hash, install_status, active_jobs
           FROM balance_server WHERE id = ?""",
        (server_id,),
    ).fetchone()
    if not row:
        flash("Sunucu bulunamadı.", "error")
        return redirect(url_for("main.servers", _anchor="balance-servers"))
    if not row["ssh_host"] or not row["ssh_fingerprint"]:
        flash("SSH adresi veya kayıtlı sunucu parmak izi eksik. Sunucuya güvenli bağlantı doğrulanmadan komut gönderilemez.", "error")
        return redirect(url_for("main.servers", _anchor="balance-servers"))
    busy_states = {"queued", "connecting", "installing", "updating", "restarting", "shutting_down"}
    if row["install_status"] in busy_states:
        flash("Sunucuda başka bir kurulum veya yönetim işlemi sürüyor.", "error")
        return redirect(url_for("main.servers", _anchor="balance-servers"))
    active = db.execute(
        """SELECT COUNT(*) FROM download_job
           WHERE worker_server_id = ? AND status IN ('downloading', 'paused', 'cancelling')""",
        (server_id,),
    ).fetchone()[0]
    if active:
        flash("Sunucuda medya işi çalışıyor. İş bitmeden yeniden başlatma veya kapatma yapılamaz.", "error")
        return redirect(url_for("main.servers", _anchor="balance-servers"))
    password = request.form.get("ssh_password", "")
    if not password:
        return render_template(
            "balance_server_power.html",
            server_id=server_id,
            server_name=row["name"],
            action=action,
            action_label="yeniden başlatma" if action == "restart" else "kapatma",
        )
    if len(password) > 4096:
        flash("SSH parolası geçersiz.", "error")
        return redirect(url_for("main.servers", _anchor="balance-servers"))
    if action == "shutdown" and request.form.get("confirm_shutdown") != "yes":
        flash("Sunucuyu kapatma işlemi onaylanmadı.", "error")
        return redirect(url_for("main.servers", _anchor="balance-servers"))
    state = "restarting" if action == "restart" else "shutting_down"
    db.execute(
        "UPDATE balance_server SET install_status = ?, install_log = '', last_error = '' WHERE id = ?",
        (state, server_id),
    )
    db.commit()
    app = current_app._get_current_object()
    threading.Thread(
        target=_remote_power_action,
        args=(app, server_id, action, password),
        daemon=True,
        name=f"balance-power-{server_id}",
    ).start()
    password = ""
    flash(
        "Yeniden başlatma panelden gönderildi." if action == "restart"
        else "Kapatma komutu panelden gönderildi. Sunucuyu yeniden açmak için sağlayıcı panelini kullanın.",
        "success",
    )
    return redirect(url_for("main.servers", _anchor="balance-servers"))


@bp.post("/servers/balance/<int:server_id>/delete")
@login_required
def server_delete(server_id):
    db = get_db()
    row = db.execute(
        "SELECT id, install_status FROM balance_server WHERE id = ?", (server_id,)
    ).fetchone()
    if row and row["install_status"] in {"queued", "connecting", "installing", "updating", "restarting"}:
        flash("Bu sunucuda kurulum veya yeniden başlatma sürüyor. İşlem bitince tekrar deneyin.", "error")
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
        """SELECT id, last_status, install_status, install_log, last_error, last_seen_at,
                  last_version, agent_updated_at, agent_previous_version,
                  gpu_name, gpu_driver, gpu_status, gpu_test_detail, cpu_cores, load_1m, ram_total_gib,
                  ram_used_percent, disk_total_gib, disk_free_gib, network_rx_mbps,
                  network_tx_mbps, active_jobs
           FROM balance_server ORDER BY id"""
    ).fetchall()
    from .balance_agent import AGENT_SOFTWARE_VERSION
    main_network = None
    if request.args.get("network") == "1":
        from .routes import _network_io_metrics
        main_network = _network_io_metrics(sample_seconds=0.5)
    return jsonify(servers=[dict(row) for row in rows], agent_target_version=AGENT_SOFTWARE_VERSION,
                   main_network=main_network)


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


@bp.get("/api/balance/agent/software")
@csrf.exempt
def agent_software():
    if not _agent_from_request():
        return jsonify(error="Ajan anahtarı geçersiz veya devre dışı."), 401
    from .balance_agent import AGENT_SOFTWARE_VERSION
    try:
        installed = int(request.args.get("version", "0"))
    except (TypeError, ValueError):
        return jsonify(error="Ajan sürümü geçersiz."), 400
    if installed < 0:
        return jsonify(error="Ajan sürümü geçersiz."), 400
    if installed >= AGENT_SOFTWARE_VERSION:
        response = jsonify(update=False, version=AGENT_SOFTWARE_VERSION)
    else:
        source = Path(__file__).with_name("balance_agent.py").read_bytes()
        response = jsonify(update=True, version=AGENT_SOFTWARE_VERSION,
                           sha256=hashlib.sha256(source).hexdigest(),
                           source=base64.b64encode(source).decode("ascii"))
    response.headers["Cache-Control"] = "no-store"
    return response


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
    previous = str(server["last_version"] or "")
    reported = str(payload.get("agent_version") or "")[:32]
    if previous.isdecimal() and reported.isdecimal() and int(reported) > int(previous):
        db.execute(
            "UPDATE balance_server SET agent_previous_version=?, agent_updated_at=? WHERE id=?",
            (previous, _now_utc(), server["id"]),
        )
    db.execute(
        """UPDATE balance_server SET
           last_status = 'online', last_error = '', last_seen_at = ?, last_checked_at = ?,
           last_version = ?, hostname = ?, platform = ?, cpu_cores = ?, load_1m = ?,
           ram_total_gib = ?, ram_used_percent = ?, disk_total_gib = ?, disk_free_gib = ?,
           gpu_name = ?, gpu_driver = ?, gpu_status = ?, gpu_test_detail = ?, active_jobs = ?,
           network_rx_mbps = ?, network_tx_mbps = ?,
           install_status = CASE WHEN install_status IN ('waiting_agent', 'installing', 'connecting', 'repairing_gpu', 'diagnosing_gpu', 'restarting', 'shutting_down')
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
            str(payload.get("gpu_test_detail") or "")[:4000],
            _number(payload, "active_jobs", 0, 1, True) or 0,
            _number(payload, "network_rx_mbps", 0, 1000000),
            _number(payload, "network_tx_mbps", 0, 1000000),
            server["id"],
        ),
    )
    if isinstance(payload.get("ffmpeg_available"), bool):
        db.execute("""INSERT INTO health_agent_status(server_id,ffmpeg) VALUES(?,?)
                      ON CONFLICT(server_id) DO UPDATE SET ffmpeg=excluded.ffmpeg, updated_at=CURRENT_TIMESTAMP""",
                   (server["id"], int(payload["ffmpeg_available"])))
    db.commit()
    # A newly online worker can pick up queued work that was waiting on the main server.
    from .downloader import _choose_worker_server
    queued_jobs = db.execute(
        """SELECT id, source_type FROM download_job
           WHERE status = 'queued' AND worker_server_id IS NULL AND requested_server_id IS NULL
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
    metadata = job.pop("torrent_metadata", None)
    if metadata:
        job["torrent_metadata_b64"] = base64.b64encode(bytes(metadata)).decode("ascii")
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
    if row["source_type"] == "torrent" and filename == "torrent-bundle.zip":
        try:
            target_dir = _target_directory(row)
            source = target_dir / f".selo-balance-{job_id}.part"
            if not source.is_file() or source.stat().st_size != size:
                return jsonify(error="Aktarılan dosyanın boyutu uyuşmuyor."), 409
            return _finish_torrent_bundle(row, source, target_dir, job_id, server["id"])
        except Exception as error:
            current_app.logger.exception("Torrent bundle %s could not be finalized.", job_id)
            return jsonify(error=str(error)[:500]), 500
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
    if row["requested_server_id"] is not None:
        db.execute(
            """UPDATE download_job SET status = 'failed', worker_active = 0, process_pid = NULL,
               error = 'Seçilen denge sunucusunda indirme başarısız oldu.', error_report = ?,
               updated_at = CURRENT_TIMESTAMP WHERE id = ? AND worker_server_id = ? AND status = 'downloading'""",
            (reason, job_id, server["id"]),
        )
        db.commit()
        return jsonify(ok=True, status="failed")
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


def _finish_torrent_bundle(row, source, target_dir, job_id, server_id):
    import stat
    import tempfile
    import zipfile
    from .downloader import (
        VIDEO_EXTENSIONS, _register_media_file, _register_series_episode,
        _safe_component, _unique_path,
    )
    from .download_torrent import _episode_number

    db = get_db()
    season = None
    if row["target_type"] == "series" and row["season_id"]:
        item = db.execute(
            "SELECT season_number FROM series_season WHERE id=? AND series_id=?",
            (row["season_id"], row["series_id"]),
        ).fetchone()
        if not item:
            raise ValueError("Seçilen sezon bulunamadı.")
        season = item["season_number"]
    target_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".selo-torrent-unpack-", dir=target_dir) as temporary:
        entries = []
        numbers = set()
        total = 0
        with zipfile.ZipFile(source) as bundle:
            members = bundle.infolist()
            if not 1 <= len(members) <= 200 or (len(members) > 1 and season is None):
                raise ValueError("Torrent paketi için geçerli dizi/sezon seçin.")
            for index, member in enumerate(members):
                name = member.filename
                if (member.is_dir() or "/" in name or "\\" in name
                    or Path(name).suffix.lower() not in VIDEO_EXTENSIONS
                    or stat.S_ISLNK(member.external_attr >> 16)
                    or member.compress_type != zipfile.ZIP_STORED
                    or member.file_size <= 0):
                    raise ValueError("Torrent paketinde geçersiz dosya var.")
                total += member.file_size
                if total > MAX_REMOTE_FILE_BYTES:
                    raise ValueError("Torrent paketi boyut sınırını aşıyor.")
                number = row["episode_number"] if season is not None else None
                if len(members) > 1:
                    number = _episode_number(Path(name), season)
                    if not number or number in numbers:
                        raise ValueError("Bölüm numaraları eksik veya tekrarlı.")
                numbers.add(number)
                if season is not None and db.execute(
                    "SELECT 1 FROM series_episode WHERE season_id=? AND episode_number=?",
                    (row["season_id"], number),
                ).fetchone():
                    raise ValueError(f"Bölüm {number} zaten kayıtlı.")
                staged = Path(temporary) / (str(index) + Path(name).suffix.lower())
                with bundle.open(member) as inp, staged.open("wb") as out:
                    shutil.copyfileobj(inp, out, length=1024 * 1024)
                if staged.stat().st_size != member.file_size:
                    raise ValueError("Torrent paketindeki video eksik.")
                entries.append((staged, name, number))
        app = current_app._get_current_object()
        first = None
        for staged, name, number in entries:
            stem = f"S{season:02d}E{number:02d}" if len(entries) > 1 else Path(name).stem
            target = _unique_path(target_dir / f"{_safe_component(stem)} [job{job_id}]{staged.suffix}")
            staged.replace(target)
            item = dict(row)
            if number is not None:
                item["episode_number"] = number
                if len(entries) > 1:
                    item["episode_name"] = ""
            _register_media_file(app, item, target)
            _register_series_episode(app, item, target)
            first = first or target
        db.execute(
            """UPDATE download_job SET status='completed', progress=100, file_path=?,
               error='', error_report='', process_pid=NULL, worker_active=0, speed='',
               eta_seconds=0, downloaded_bytes=?, updated_at=CURRENT_TIMESTAMP
               WHERE id=? AND worker_server_id=?""",
            (str(first), total, job_id, server_id),
        )
        db.commit()
    source.unlink(missing_ok=True)
    return jsonify(ok=True, status="completed")


