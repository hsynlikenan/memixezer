"""Application factory."""
import os
from pathlib import Path

from dotenv import load_dotenv
from flask import Flask, render_template, request, redirect, url_for
from flask_login import current_user
from sqlalchemy import event
from sqlalchemy.engine import Engine

from .extensions import csrf, db, limiter, login_manager

BASE_DIR = Path(__file__).resolve().parent.parent

_ALLOWED_WHEN_PW_CHANGE = {"auth.change_password", "auth.logout", "static"}


@event.listens_for(Engine, "connect")
def _sqlite_pragmas(dbapi_conn, _record):
    if dbapi_conn.__class__.__module__.startswith("sqlite3"):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        # Wait (up to 5 s) for a lock instead of failing at once with "database is locked" (M3).
        cur.execute("PRAGMA busy_timeout=5000")
        if os.environ.get("SQLITE_WAL") == "1":  # opt-in: WAL is unsafe on network file systems
            cur.execute("PRAGMA journal_mode=WAL")
        cur.close()


def create_app(test_config: dict | None = None) -> Flask:
    load_dotenv(BASE_DIR / ".env")
    from config import Config  # imported late: reads env at import time

    app = Flask(__name__, instance_relative_config=True)
    app.config.from_object(Config)
    if test_config:
        app.config.update(test_config)

    for key in ("SECRET_KEY", "FLAG_PEPPER"):
        value = app.config.get(key) or ""
        if len(value) < 16:
            raise RuntimeError(f"{key} is missing or too short. Run `python setup_env.py` to generate a .env file.")

    os.makedirs(app.instance_path, exist_ok=True)
    if not app.config.get("SQLALCHEMY_DATABASE_URI"):
        app.config["SQLALCHEMY_DATABASE_URI"] = "sqlite:///" + (Path(app.instance_path) / "ctf.db").as_posix()

    # H1: behind a reverse proxy remote_addr is the proxy. Trust exactly N X-Forwarded-For hops
    # (PythonAnywhere: 1), taken from the right, so a client-sent X-Forwarded-For cannot spoof its IP.
    proxies = int(app.config.get("TRUSTED_PROXY_COUNT") or 0)
    if proxies > 0:
        from werkzeug.middleware.proxy_fix import ProxyFix
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=proxies, x_proto=proxies)
    if not app.config.get("SESSION_COOKIE_SECURE") and not (app.debug or app.testing):
        app.logger.warning("SESSION_COOKIE_SECURE is off: set SESSION_COOKIE_SECURE=1 when served over HTTPS.")

    db.init_app(app)
    csrf.init_app(app)
    login_manager.init_app(app)
    limiter.init_app(app)

    from .blueprints.admin import bp as admin_bp
    from .blueprints.auth import bp as auth_bp
    from .blueprints.challenges import bp as challenges_bp
    from .blueprints.main import bp as main_bp
    from .blueprints.quiz import bp as quiz_bp
    from .blueprints.scoreboard import bp as scoreboard_bp
    from .cli import register_cli

    app.register_blueprint(auth_bp)
    app.register_blueprint(main_bp)
    app.register_blueprint(challenges_bp)
    app.register_blueprint(scoreboard_bp)
    app.register_blueprint(admin_bp)
    app.register_blueprint(quiz_bp)
    register_cli(app)
    from . import i18n
    i18n.init_app(app)

    name, accent = app.config["APP_NAME"], app.config.get("APP_NAME_ACCENT") or ""
    if accent and name.endswith(accent) and name != accent:
        logo_parts = (name[: -len(accent)].rstrip(), accent)
    else:
        head, _, tail = name.partition(" ")
        logo_parts = (head, tail)

    @app.context_processor
    def _globals():
        from .services.events import active_event as _active

        cache = {}

        def active_event():  # lazy: only queried when a template asks
            if "ev" not in cache:
                try:
                    cache["ev"] = _active()
                except Exception:  # never let the banner break an error page
                    db.session.rollback()
                    cache["ev"] = None
            return cache["ev"]
        def event_banner():  # status-only: competitors never get times
            if "banner" not in cache:
                try:
                    from .i18n import current_lang
                    from .services.events import public_state
                    cache["banner"] = public_state(current_lang())
                except Exception:
                    db.session.rollback()
                    cache["banner"] = {"status": None}
            return cache["banner"]
        def cooldown_remaining(scope):
            """Seconds the current visitor must still wait before this kind of submit (0 = ready).
            Only for the live countdown on buttons: the server checks the cooldown on submit."""
            key = "cd:" + scope
            if key not in cache:
                try:
                    from flask_login import current_user as _cu
                    from . import ratelimit as _rl
                    if scope == "login":
                        cache[key] = _rl.remaining(_rl.ip_key("login"))
                    elif _cu.is_authenticated:
                        cache[key] = _rl.remaining(_rl.user_key(scope))
                    else:
                        cache[key] = 0
                except Exception:
                    db.session.rollback()
                    cache[key] = 0
            return cache[key]

        return {"app_name": name, "logo_parts": logo_parts, "active_event": active_event,
                "event_banner": event_banner, "cooldown_remaining": cooldown_remaining,
                "submit_cooldown": app.config.get("SUBMIT_COOLDOWN_SECONDS", 10)
                if app.config.get("SUBMIT_COOLDOWN_ENABLED", True) else 0}

    @app.before_request
    def _event_tick():
        if request.endpoint in (None, "static"):
            return
        from .services.events import tick
        tick()

    @app.before_request
    def _force_password_change():
        if (current_user.is_authenticated and current_user.must_change_password
                and request.endpoint is not None
                and request.endpoint not in _ALLOWED_WHEN_PW_CHANGE):
            return redirect(url_for("auth.change_password"))

    @app.before_request
    def _presence():
        if request.endpoint in (None, "static"):
            return
        from datetime import timedelta
        from .services.users import touch_presence
        touch_presence(current_user, app.config["PERMANENT_SESSION_LIFETIME"],
                       timedelta(seconds=app.config.get("PRESENCE_INTERVAL", 60)))

    @app.after_request
    def _headers(resp):
        resp.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' data:; script-src 'self'; style-src 'self'; "
            "frame-ancestors 'none'; base-uri 'self'; form-action 'self'")
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("Referrer-Policy", "same-origin")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("Permissions-Policy", "geolocation=(), microphone=(), camera=()")
        if app.config.get("SESSION_COOKIE_SECURE"):
            resp.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        if request.endpoint != "static":
            resp.headers.setdefault("Cache-Control", "no-store")
        return resp

    from .i18n import N_, t
    messages = {400: N_("Bad request."), 403: N_("You do not have access to this page."),
                404: N_("Page not found."), 405: N_("Method not allowed."),
                413: N_("Upload too large."), 429: N_("Too many requests. Slow down.")}

    def _make_handler(code):
        def handler(_err):
            if code == 500:
                db.session.rollback()
            if code == 429:
                from .ratelimit import wants_json
                if wants_json():  # fetch() callers get JSON they can show; Retry-After is added by Flask-Limiter
                    from flask import jsonify
                    return jsonify(ok=False, correct=False, points=0, message=t(messages[429])), 429
            return render_template("errors/error.html", code=code,
                                   message=t(messages.get(code, N_("Something went wrong.")))), code
        return handler

    for code in (400, 403, 404, 405, 413, 429, 500):
        app.register_error_handler(code, _make_handler(code))

    with app.app_context():
        from . import models  # noqa: F401
        from .migrations import run_migrations
        db.create_all()
        run_migrations(app)

    return app
