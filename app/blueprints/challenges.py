from pathlib import Path

from ..i18n import N_, localized, t
from flask import Blueprint, abort, current_app, jsonify, render_template, request, send_from_directory
from flask_login import current_user, login_required
from sqlalchemy.exc import IntegrityError

from ..extensions import client_ip, db, limiter
from ..models import CATEGORIES, DIFFICULTIES, Challenge, Solve, Submission, event_challenges
from ..services.events import active_event

bp = Blueprint("challenges", __name__, url_prefix="/challenges")

NO_EVENT = N_("No active event right now.")


def _in_event(ev, challenge_id: int) -> bool:
    return ev is not None and db.session.execute(
        db.select(event_challenges.c.challenge_id).where(event_challenges.c.event_id == ev.id,
                                                          event_challenges.c.challenge_id == challenge_id)
    ).first() is not None


def _get_challenge(challenge_id: int, ev=None) -> Challenge:
    """Fetch a challenge. To players, hidden challenges and ones outside the active event don't exist."""
    ch = db.session.get(Challenge, challenge_id)
    if ch is None:
        abort(404)
    if not current_user.is_admin and (not ch.is_visible or not _in_event(ev, ch.id)):
        abort(404)
    return ch


def _is_solved(ev, challenge_id: int) -> bool:
    if ev is None:
        return False
    return db.session.query(Solve.id).filter_by(event_id=ev.id, user_id=current_user.id,
                                                challenge_id=challenge_id).first() is not None


@bp.get("/")
@login_required
def index():
    category = request.args.get("category")
    if category not in CATEGORIES:
        category = None
    difficulty = request.args.get("difficulty")
    if difficulty not in DIFFICULTIES:
        difficulty = None
    ev = active_event()
    query = db.select(Challenge).order_by(Challenge.category, Challenge.points, Challenge.id)
    if not current_user.is_admin:
        if ev is None:
            query = None
        else:
            query = (query.join(event_challenges, event_challenges.c.challenge_id == Challenge.id)
                     .where(event_challenges.c.event_id == ev.id, Challenge.is_visible.is_(True)))
    # All challenges are rendered; non-matching ones get a hidden class so the
    # page works without JS and challenges.js can re-filter instantly.
    solved = set()
    if ev is not None:
        solved = set(db.session.scalars(db.select(Solve.challenge_id).where(
            Solve.user_id == current_user.id, Solve.event_id == ev.id)))
    challenges = db.session.scalars(query).all() if query is not None else []
    event_ids = set()
    if ev is not None and current_user.is_admin:
        event_ids = {c.id for c in ev.challenges}
    return render_template("challenges/list.html", challenges=challenges, event=ev, event_ids=event_ids,
                           categories=CATEGORIES, difficulties=DIFFICULTIES, category=category,
                           difficulty=difficulty, solved=solved)


@bp.get("/<int:challenge_id>")
@login_required
def detail(challenge_id: int):
    ev = active_event()
    ch = _get_challenge(challenge_id, ev)
    return jsonify(id=ch.id, title=localized(ch, "title"), category=ch.category, difficulty=ch.difficulty,
                   points=ch.points, description=localized(ch, "description"), solved=_is_solved(ev, ch.id),
                   has_file=bool(ch.file_path), file_name=ch.file_name, hint=ch.hint or "")


@bp.post("/<int:challenge_id>/submit")
@login_required
@limiter.limit("10 per minute")
def submit(challenge_id: int):
    ev = active_event()
    # Enforced server-side for everyone: points only exist inside an active event.
    if ev is None:
        return jsonify(correct=False, points=0, message=t(NO_EVENT)), 403
    ch = _get_challenge(challenge_id, ev)
    if current_user.is_admin and not _in_event(ev, ch.id):
        return jsonify(correct=False, points=0, message=t("This challenge is not part of the active event.")), 403
    if _is_solved(ev, ch.id):
        return jsonify(correct=True, points=0, message=t("Already solved."))

    submitted = (request.form.get("flag") or "").strip()[:200]
    correct = bool(submitted) and ch.check_flag(submitted)
    db.session.add(Submission(event_id=ev.id, user_id=current_user.id, challenge_id=ch.id,
                              submitted=submitted, is_correct=correct, ip=client_ip()))
    awarded = 0
    if correct:
        db.session.add(Solve(event_id=ev.id, user_id=current_user.id, challenge_id=ch.id,
                             points_awarded=ch.points))
        awarded = ch.points
    try:
        db.session.commit()
    except IntegrityError:  # concurrent duplicate solve: unique constraint blocks double points
        db.session.rollback()
        return jsonify(correct=True, points=0, message=t("Already solved."))
    if not correct:
        return jsonify(correct=False, points=0, message=t("Incorrect flag.")), 200
    return jsonify(correct=True, points=awarded, message=t("Correct! +{n} points.", n=awarded))


@bp.get("/<int:challenge_id>/file")
@login_required
def download(challenge_id: int):
    ch = _get_challenge(challenge_id, active_event())
    if not ch.file_path:
        abort(404)
    folder = current_app.config.get("UPLOAD_FOLDER") or Path(current_app.root_path).parent / "uploads"
    return send_from_directory(folder, ch.file_path, as_attachment=True,
                               download_name=ch.file_name or ch.file_path)
