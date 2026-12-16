"""Submit cooldown: at most one action per SUBMIT_COOLDOWN_SECONDS per key, enforced in the database.

Flask-Limiter (memory://) counts per process, so on a host with several workers it can be bypassed.
This limiter keeps its state in the SQLite table rate_limits and decides with ONE statement:

    INSERT ... ON CONFLICT(key) DO UPDATE ... WHERE last_at <= now - window

SQLite serialises writers, so of two parallel requests for the same key exactly one changes a row
(rowcount 1, allowed) and the other changes nothing (rowcount 0, blocked). No read-then-write gap.
"""
from __future__ import annotations

import math
import time
from functools import wraps

from flask import current_app, flash, jsonify, render_template, request
from flask_login import current_user
from sqlalchemy import text

from .extensions import client_ip, db
from .i18n import N_, t

WAIT_MSG = N_("Please wait {n} seconds before submitting again.")

_UPSERT = text(
    "INSERT INTO rate_limits (key, last_at) VALUES (:k, :now) "
    "ON CONFLICT(key) DO UPDATE SET last_at = excluded.last_at "
    "WHERE rate_limits.last_at <= :cutoff")
_LAST = text("SELECT last_at FROM rate_limits WHERE key = :k")
_DELETE = text("DELETE FROM rate_limits WHERE key = :k")


def enabled() -> bool:
    return bool(current_app.config.get("SUBMIT_COOLDOWN_ENABLED", True))


def window() -> float:
    return float(current_app.config.get("SUBMIT_COOLDOWN_SECONDS", 10))


def user_key(scope: str) -> str:
    return f"u:{current_user.id}:{scope}"


def ip_key(scope: str) -> str:
    return f"ip:{client_ip()}:{scope}"[:160]


def hit(key: str) -> int:
    """Claim the slot for key. Returns 0 if allowed, else the whole seconds left to wait (>= 1).

    Commits the current session: call it before the route changes anything.
    """
    if not enabled():
        return 0
    w = window()
    now = time.time()
    res = db.session.execute(_UPSERT, {"k": key, "now": now, "cutoff": now - w})
    if res.rowcount == 1:
        db.session.commit()
        return 0
    last = db.session.execute(_LAST, {"k": key}).scalar()
    db.session.commit()
    if last is None:  # removed in between (a refund); be strict and ask for a short wait
        return 1
    return max(1, math.ceil(w - (now - float(last))))


def remaining(key: str) -> int:
    """Seconds left on key without claiming it (for the button countdown). 0 when free."""
    if not enabled():
        return 0
    last = db.session.execute(_LAST, {"k": key}).scalar()
    if last is None:
        return 0
    return max(0, math.ceil(window() - (time.time() - float(last))))


def refund(key: str) -> None:
    """Forget key (used after a successful login so people behind one NAT don't block each other)."""
    db.session.execute(_DELETE, {"k": key})
    db.session.commit()


def message(wait: int) -> str:
    return t(WAIT_MSG, n=wait)


def wants_json() -> bool:
    if request.headers.get("X-Requested-With") == "XMLHttpRequest" or request.is_json:
        return True
    best = request.accept_mimetypes.best_match(["application/json", "text/html"])
    return best == "application/json" and request.accept_mimetypes[best] > request.accept_mimetypes["text/html"]


def with_retry(resp, wait: int):
    """Turn any view return value into a 429 response carrying Retry-After."""
    resp = current_app.make_response(resp)
    resp.status_code = 429
    resp.headers["Retry-After"] = str(wait)
    return resp


def blocked(wait: int, html=None):
    """The 429 response: JSON for fetch() callers, otherwise html() or the error page."""
    msg = message(wait)
    if wants_json():
        return with_retry(jsonify(ok=False, correct=False, points=0, message=msg, retry_after=wait), wait)
    if html is not None:
        flash(msg, "error")
        return with_retry(html(), wait)
    return with_retry(render_template("errors/error.html", code=429, message=msg,
                                      back_url=request.referrer if _same_origin(request.referrer) else None),
                      wait)


def _same_origin(url: str | None) -> bool:
    from .security import is_safe_next
    if not url:
        return False
    host = request.host_url
    return url.startswith(host) and is_safe_next("/" + url[len(host):])


def cooldown(scope: str, html=None):
    """Decorator: one POST per window per logged-in user for this scope (shared by all its URLs)."""
    def deco(view):
        @wraps(view)
        def wrapper(*args, **kwargs):
            if request.method == "POST" and current_user.is_authenticated:
                wait = hit(user_key(scope))
                if wait:
                    return blocked(wait, html)
            return view(*args, **kwargs)
        return wrapper
    return deco
