import os
import sqlite3
from pathlib import Path

from flask import Flask, current_app, g
from flask_login import LoginManager
from flask_wtf.csrf import CSRFProtect
from werkzeug.middleware.proxy_fix import ProxyFix

csrf = CSRFProtect()
login_manager = LoginManager()
login_manager.login_view = "main.login"
login_manager.login_message = "Devam etmek için giriş yapın."
login_manager.login_message_category = "info"


def get_db():
    if "db" not in g:
        db_path = Path(current_app.config["DATABASE_PATH"])
        db_path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(db_path)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        g.db = connection
    return g.db


def _init_db(app):
    db_path = Path(app.config["DATABASE_PATH"])
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(db_path) as connection:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute(
            """CREATE TABLE IF NOT EXISTS admin_user (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )"""
        )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS app_setting (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )"""
        )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS balance_server (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL COLLATE NOCASE UNIQUE,
                base_url TEXT NOT NULL COLLATE NOCASE UNIQUE,
                last_status TEXT NOT NULL DEFAULT 'unknown',
                last_version TEXT NOT NULL DEFAULT '',
                last_error TEXT NOT NULL DEFAULT '',
                last_checked_at TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                enrollment_token_hash TEXT NOT NULL DEFAULT '',
                enrollment_expires_at TEXT NOT NULL DEFAULT '',
                agent_token_hash TEXT NOT NULL DEFAULT '',
                agent_enabled INTEGER NOT NULL DEFAULT 1,
                last_seen_at TEXT NOT NULL DEFAULT '',
                hostname TEXT NOT NULL DEFAULT '',
                platform TEXT NOT NULL DEFAULT '',
                cpu_cores INTEGER,
                load_1m REAL,
                ram_total_gib REAL,
                ram_used_percent INTEGER,
                disk_total_gib REAL,
                disk_free_gib REAL,
                gpu_name TEXT NOT NULL DEFAULT '',
                gpu_driver TEXT NOT NULL DEFAULT '',
                gpu_status TEXT NOT NULL DEFAULT 'unknown',
                gpu_test_detail TEXT NOT NULL DEFAULT '',
                active_jobs INTEGER NOT NULL DEFAULT 0,
                network_rx_mbps REAL,
                network_tx_mbps REAL,
                ssh_host TEXT NOT NULL DEFAULT '',
                ssh_port INTEGER NOT NULL DEFAULT 22,
                ssh_username TEXT NOT NULL DEFAULT 'root',
                ssh_fingerprint TEXT NOT NULL DEFAULT '',
                install_status TEXT NOT NULL DEFAULT '',
                install_log TEXT NOT NULL DEFAULT ''
            )"""
        )
        balance_columns = {
            row[1] for row in connection.execute("PRAGMA table_info(balance_server)").fetchall()
        }
        for name, declaration in (
            ("enrollment_token_hash", "TEXT NOT NULL DEFAULT ''"),
            ("enrollment_expires_at", "TEXT NOT NULL DEFAULT ''"),
            ("agent_token_hash", "TEXT NOT NULL DEFAULT ''"),
            ("agent_enabled", "INTEGER NOT NULL DEFAULT 1"),
            ("last_seen_at", "TEXT NOT NULL DEFAULT ''"),
            ("hostname", "TEXT NOT NULL DEFAULT ''"),
            ("platform", "TEXT NOT NULL DEFAULT ''"),
            ("cpu_cores", "INTEGER"),
            ("load_1m", "REAL"),
            ("ram_total_gib", "REAL"),
            ("ram_used_percent", "INTEGER"),
            ("disk_total_gib", "REAL"),
            ("disk_free_gib", "REAL"),
            ("gpu_name", "TEXT NOT NULL DEFAULT ''"),
            ("gpu_driver", "TEXT NOT NULL DEFAULT ''"),
            ("gpu_status", "TEXT NOT NULL DEFAULT 'unknown'"),
            ("gpu_test_detail", "TEXT NOT NULL DEFAULT ''"),
            ("active_jobs", "INTEGER NOT NULL DEFAULT 0"),
            ("network_rx_mbps", "REAL"),
            ("network_tx_mbps", "REAL"),
            ("ssh_host", "TEXT NOT NULL DEFAULT ''"),
            ("ssh_port", "INTEGER NOT NULL DEFAULT 22"),
            ("ssh_username", "TEXT NOT NULL DEFAULT 'root'"),
            ("ssh_fingerprint", "TEXT NOT NULL DEFAULT ''"),
            ("install_status", "TEXT NOT NULL DEFAULT ''"),
            ("install_log", "TEXT NOT NULL DEFAULT ''"),
            ("agent_updated_at", "TEXT NOT NULL DEFAULT ''"),
            ("agent_previous_version", "TEXT NOT NULL DEFAULT ''"),
        ):
            if name not in balance_columns:
                connection.execute(f"ALTER TABLE balance_server ADD COLUMN {name} {declaration}")
        connection.execute(
            """CREATE TABLE IF NOT EXISTS movie_category (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL COLLATE NOCASE UNIQUE,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )"""
        )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS movie (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                relative_path TEXT NOT NULL UNIQUE,
                category_id INTEGER REFERENCES movie_category(id) ON DELETE SET NULL,
                release_year INTEGER,
                file_size INTEGER NOT NULL DEFAULT 0,
                duration_seconds REAL,
                width INTEGER,
                height INTEGER,
                container TEXT NOT NULL DEFAULT '',
                file_mtime_ns INTEGER NOT NULL DEFAULT 0,
                present INTEGER NOT NULL DEFAULT 1,
                metadata_error TEXT NOT NULL DEFAULT '',
                scanned_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )"""
        )
        movie_columns = {row[1] for row in connection.execute("PRAGMA table_info(movie)").fetchall()}
        for name, declaration in (
            ("tmdb_id", "INTEGER"),
            ("overview", "TEXT NOT NULL DEFAULT ''"),
            ("poster_path", "TEXT NOT NULL DEFAULT ''"),
        ):
            if name not in movie_columns:
                connection.execute(f"ALTER TABLE movie ADD COLUMN {name} {declaration}")
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_movie_title ON movie(title COLLATE NOCASE)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_movie_category ON movie(category_id)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_movie_present ON movie(present)"
        )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS series_category (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL COLLATE NOCASE UNIQUE,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )"""
        )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS tv_series (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                category_id INTEGER REFERENCES series_category(id) ON DELETE SET NULL,
                tmdb_id INTEGER NOT NULL UNIQUE,
                name TEXT NOT NULL,
                original_name TEXT NOT NULL DEFAULT '',
                overview TEXT NOT NULL DEFAULT '',
                first_air_date TEXT NOT NULL DEFAULT '',
                poster_path TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )"""
        )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS series_season (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                series_id INTEGER NOT NULL REFERENCES tv_series(id) ON DELETE CASCADE,
                tmdb_season_id INTEGER,
                season_number INTEGER NOT NULL,
                name TEXT NOT NULL,
                overview TEXT NOT NULL DEFAULT '',
                air_date TEXT NOT NULL DEFAULT '',
                episode_count INTEGER NOT NULL DEFAULT 0,
                poster_path TEXT NOT NULL DEFAULT '',
                UNIQUE(series_id, season_number)
            )"""
        )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS series_episode (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                series_id INTEGER NOT NULL REFERENCES tv_series(id) ON DELETE CASCADE,
                season_id INTEGER NOT NULL REFERENCES series_season(id) ON DELETE CASCADE,
                tmdb_episode_id INTEGER,
                episode_number INTEGER NOT NULL,
                name TEXT NOT NULL,
                air_date TEXT NOT NULL DEFAULT '',
                still_path TEXT NOT NULL DEFAULT '',
                relative_path TEXT NOT NULL UNIQUE,
                file_size INTEGER NOT NULL DEFAULT 0,
                duration_seconds REAL,
                width INTEGER,
                height INTEGER,
                video_bitrate INTEGER,
                audio_bitrate INTEGER,
                video_codec TEXT NOT NULL DEFAULT '',
                audio_codec TEXT NOT NULL DEFAULT '',
                container TEXT NOT NULL DEFAULT '',
                added_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(season_id, episode_number)
            )"""
        )
        series_columns = {row[1] for row in connection.execute("PRAGMA table_info(tv_series)")}
        if "broadcast_channel" not in series_columns:
            connection.execute("ALTER TABLE tv_series ADD COLUMN broadcast_channel TEXT NOT NULL DEFAULT ''")
        connection.execute(
            """CREATE TABLE IF NOT EXISTS series_air_day (
                series_id INTEGER NOT NULL REFERENCES tv_series(id) ON DELETE CASCADE,
                weekday INTEGER NOT NULL CHECK(weekday BETWEEN 0 AND 6),
                PRIMARY KEY (series_id, weekday)
            )"""
        )
        connection.execute("CREATE INDEX IF NOT EXISTS idx_series_air_day_weekday ON series_air_day(weekday)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_series_episode_season ON series_episode(season_id, episode_number)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_tv_series_category ON tv_series(category_id)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_series_season_series ON series_season(series_id)")


def create_app(test_config=None):
    app = Flask(__name__, instance_relative_config=True)
    # The bundled Nginx connects to Gunicorn over loopback and sets X-Forwarded-Proto.
    # Preserve the existing client-IP handling and trust the scheme only from loopback.
    original_wsgi = app.wsgi_app
    proxy_wsgi = ProxyFix(original_wsgi, x_for=0, x_proto=1, x_host=0, x_port=0, x_prefix=0)

    def trusted_proxy_wsgi(environ, start_response):
        if environ.get("REMOTE_ADDR") in {"127.0.0.1", "::1"}:
            return proxy_wsgi(environ, start_response)
        return original_wsgi(environ, start_response)

    app.wsgi_app = trusted_proxy_wsgi
    app.config.from_mapping(
        SECRET_KEY=os.environ.get("SECRET_KEY", "development-key-change-before-deploy"),
        DATABASE_PATH=os.environ.get(
            "DATABASE_PATH", str(Path(app.instance_path) / "app.db")
        ),
        APP_VERSION=Path(__file__).resolve().parent.parent.joinpath("VERSION").read_text().strip()
        if Path(__file__).resolve().parent.parent.joinpath("VERSION").exists()
        else "1.0.0",
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=os.environ.get("SESSION_COOKIE_SECURE", "false").lower()
        in {"1", "true", "yes", "on"},
    )
    if test_config:
        app.config.update(test_config)

    Path(app.instance_path).mkdir(parents=True, exist_ok=True)
    from .backups import apply_pending, install_upload_limit
    apply_pending(app.config)
    install_upload_limit(app)
    _init_db(app)
    csrf.init_app(app)
    login_manager.init_app(app)

    from .security import bp as security_bp, install as install_security
    from .backups import bp as backups_bp, ensure_worker as ensure_backup_worker
    from .audit import bp as audit_bp, install as install_audit
    from .notifications import bp as notifications_bp, init_db as init_notifications_db, ensure_worker as ensure_notifications_worker
    from .system_health import bp as health_bp, init_db as init_health_db, ensure_worker as ensure_health_worker
    from .error_center import bp as error_center_bp, install as install_error_center
    from .routes import bp
    from .balance import bp as balance_bp
    from .movies import bp as movies_bp
    from .series import bp as series_bp
    from .downloader import bp as downloader_bp, ensure_worker as ensure_downloader_worker, init_db as init_downloads_db
    from .youtube_session import bp as youtube_session_bp
    from .youtube_pot import ensure_worker as ensure_youtube_pot_worker
    from .bouquets import bp as bouquets_bp, init_db as init_bouquets_db
    from .packages import bp as packages_bp, init_db as init_packages_db
    from .customers import bp as customers_bp, init_db as init_customers_db
    from .tv_runtime import bp as tv_runtime_bp, init_db as init_tv_runtime_db, ensure_worker as ensure_tv_worker
    from .tv_epg_library import ensure_worker as ensure_tv_epg_worker
    from .tv_channels import bp as tv_channels_bp, init_db as init_tv_channels_db
    from .radio_live import bp as radio_live_bp, init_db as init_radio_live_db
    from .radio_engine import ensure_worker as ensure_radio_worker
    from .stream_checks import bp as stream_checks_bp, init_db as init_stream_checks_db, ensure_worker as ensure_stream_checks_worker
    from .viewer_monitor import bp as viewer_monitor_bp
    from .transcodes import bp as transcodes_bp, ensure_worker as ensure_transcode_worker, init_db as init_transcodes_db
    from .vod_channels import bp as vod_channels_bp, ensure_worker as ensure_vod_channels_worker, init_db as init_vod_channels_db

    app.register_blueprint(security_bp)
    install_security(app)
    app.register_blueprint(backups_bp)
    app.register_blueprint(audit_bp)
    install_audit(app)
    app.register_blueprint(notifications_bp)
    init_notifications_db(app)
    app.register_blueprint(health_bp)
    init_health_db(app)
    app.register_blueprint(error_center_bp)
    install_error_center(app)
    app.register_blueprint(bp)
    app.register_blueprint(balance_bp)
    app.register_blueprint(movies_bp)
    app.register_blueprint(series_bp)
    app.register_blueprint(downloader_bp)
    app.register_blueprint(youtube_session_bp)
    app.register_blueprint(bouquets_bp)
    app.register_blueprint(packages_bp)
    app.register_blueprint(customers_bp)
    app.register_blueprint(radio_live_bp)
    app.register_blueprint(tv_channels_bp)
    app.register_blueprint(tv_runtime_bp)
    app.register_blueprint(viewer_monitor_bp)
    app.register_blueprint(stream_checks_bp)
    app.register_blueprint(transcodes_bp)
    app.register_blueprint(vod_channels_bp)

    @app.teardown_appcontext
    def close_db(_error=None):
        connection = g.pop("db", None)
        if connection is not None:
            connection.close()

    init_downloads_db(app)
    init_bouquets_db(app)
    init_radio_live_db(app)
    init_packages_db(app)
    init_customers_db(app)
    init_transcodes_db(app)
    init_tv_channels_db(app)
    init_tv_runtime_db(app)
    init_vod_channels_db(app)
    init_stream_checks_db(app)
    if not app.testing:
        ensure_stream_checks_worker(app)
        ensure_backup_worker(app)
        ensure_notifications_worker(app)
        ensure_health_worker(app)
        ensure_downloader_worker(app)
        ensure_transcode_worker(app)
        ensure_vod_channels_worker(app)
        ensure_radio_worker(app)
        ensure_tv_worker(app)
        ensure_tv_epg_worker(app)
        ensure_youtube_pot_worker(app)

    return app


