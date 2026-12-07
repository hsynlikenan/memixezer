import secrets

from flask import Blueprint, abort, jsonify, render_template, request
from flask_login import current_user, login_required

from ..extensions import db, limiter
from ..models import Event, Setting
from ..services import events, scoring

bp = Blueprint("scoreboard", __name__)

LIVE_TOKEN_KEY = "live_token"
LIVE_REFRESH_SECONDS = 20
NOINDEX = "noindex, nofollow, noarchive"


def live_token(create: bool = True) -> str:
    """The secret that makes /live/<token> work; generated on first use."""
    tok = Setting.get(LIVE_TOKEN_KEY)
    if not tok and create:
        tok = secrets.token_urlsafe(24)
        Setting.set(LIVE_TOKEN_KEY, tok)
        db.session.commit()
    return tok


def regenerate_live_token() -> str:
    tok = secrets.token_urlsafe(24)
    Setting.set(LIVE_TOKEN_KEY, tok)
    return tok


def _check_token(token: str) -> None:
    current = live_token(create=False)
    if not current or not secrets.compare_digest(token.encode(), current.encode()):
        abort(404)


def _live_state() -> dict:
    """Public data only: no user ids, never dry runs, freeze respected by scoring."""
    frozen = scoring.frozen_at()
    if not Setting.get_bool("scoreboard_visible"):
        return {"hidden": True, "frozen_at": None, "event": None, "entries": []}
    ev = events.current_or_last()
    if ev and ev.is_dry_run:
        ev = None
    if ev is not None and not ev.scoreboard_visible:
        return {"hidden": True, "frozen_at": None, "event": None, "entries": []}
    entries = scoring.leaderboard(ev.id) if ev else []
    return {
        "hidden": False,
        "frozen_at": frozen.isoformat() if frozen else None,
        "event": {"title": ev.title, "status": ev.public_status} if ev else None,
        "entries": [{"rank": e["rank"], "name": e["name"], "score": e["score"], "solves": e["solves"]}
                    for e in entries],
    }


@bp.get("/scoreboard")
@login_required
def index():
    if not Setting.get_bool("scoreboard_visible") and not current_user.is_admin:
        abort(404)
    requested = request.args.get("event", type=int)
    try:
        ev = events.for_scoreboard(requested, current_user.is_admin)
    except LookupError:
        abort(404)
    if ev is not None and not ev.scoreboard_visible and not current_user.is_admin:
        abort(404)  # this event's scoreboard is hidden by the admin
    query = db.select(Event).where(Event.status != "draft", Event.is_dry_run.is_(False))
    if not current_user.is_admin:
        query = query.where(Event.scoreboard_visible.is_(True))
    past = db.session.scalars(
        query.order_by(Event.started_at.desc().nulls_last(), Event.id.desc())).all()
    ev_id = ev.id if ev else None
    return render_template("scoreboard.html", entries=scoring.leaderboard(ev_id), event=ev, past_events=past,
                           requested=requested, frozen=scoring.frozen_at(),
                           you=scoring.user_score(current_user.id, ev_id))


@bp.get("/live/<token>")
@limiter.limit("30/minute")
def live(token: str):
    _check_token(token)
    page = render_template("live.html", state=_live_state(), token=token, refresh=LIVE_REFRESH_SECONDS)
    return page, 200, {"X-Robots-Tag": NOINDEX, "Referrer-Policy": "no-referrer"}


@bp.get("/live/<token>/data.json")
@limiter.limit("30/minute")
def live_data(token: str):
    _check_token(token)
    return jsonify(_live_state()), 200, {"X-Robots-Tag": NOINDEX, "Referrer-Policy": "no-referrer"}
