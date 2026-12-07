from flask import Blueprint, abort, jsonify, render_template, request
from flask_login import current_user, login_required

from sqlalchemy import func

from ..extensions import db
from ..models import Announcement, Challenge, Setting, User
from ..services import events, scoring

bp = Blueprint("main", __name__)


@bp.get("/")
def index():
    stats = {
        "players": db.session.scalar(db.select(func.count(User.id)).where(
            User.role == "user", User.is_enabled.is_(True), User.is_test.is_(False))) or 0,
        "challenges": db.session.scalar(db.select(func.count(Challenge.id)).where(
            Challenge.is_visible.is_(True))) or 0,
        "points": db.session.scalar(db.select(func.coalesce(func.sum(Challenge.points), 0)).where(
            Challenge.is_visible.is_(True))) or 0,
    }
    news = db.session.scalars(db.select(Announcement).where(Announcement.is_active.is_(True))
                              .order_by(Announcement.published_on.desc(), Announcement.id.desc()).limit(3)).all()
    return render_template("index.html", stats=stats, news=news,
                           scoreboard_visible=Setting.get_bool("scoreboard_visible"))


@bp.get("/rules")
def rules():
    return render_template("rules.html")


@bp.get("/contact")
def contact():
    return render_template("contact.html")


@bp.get("/scoreboard.json")
@login_required
def scoreboard():
    if not Setting.get_bool("scoreboard_visible") and not current_user.is_admin:
        abort(404)
    frozen = scoring.frozen_at()
    try:
        ev = events.for_scoreboard(request.args.get("event", type=int), current_user.is_admin)
    except LookupError:
        abort(404)
    if ev is not None and not ev.scoreboard_visible and not current_user.is_admin:
        abort(404)
    ev_id = ev.id if ev else None
    return jsonify(
        frozen_at=frozen.isoformat() if frozen else None,
        event=({"id": ev.id, "title": ev.title, "status": ev.public_status} if ev else None),
        you=scoring.user_score(current_user.id, ev_id),
        entries=scoring.leaderboard(ev_id),
    )


@bp.get("/event/status.json")
@login_required
def event_status():
    """Polled by competitor pages. Status and the optional "ending soon" text only: no times."""
    from ..i18n import current_lang
    state = events.public_state(current_lang())
    return jsonify(state), 200, {"Cache-Control": "no-store"}
