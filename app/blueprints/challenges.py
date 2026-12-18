from pathlib import Path

from ..i18n import N_, current_lang, localized, t
from flask import (Blueprint, abort, current_app, jsonify, render_template, request, send_file,
                   send_from_directory, url_for)
from flask_login import current_user, login_required
from sqlalchemy.exc import IntegrityError

from .. import uploads
from ..extensions import client_ip, db, limiter
from ..ratelimit import cooldown
from ..models import (CATEGORIES, DIFFICULTIES, AnswerFile, AnswerSubmission, Challenge, ChallengeFile,
                      FlagProgress, Hint, Solve, Submission, event_challenges)
from ..services import access
from ..services import hints as hint_svc
from ..services.events import active_event, current_or_last

bp = Blueprint("challenges", __name__, url_prefix="/challenges")

NO_EVENT = N_("No active event right now.")
EVENT_ENDED = N_("The event has ended.")
EVENT_PAUSED = N_("Submissions are paused for a moment. Try again shortly.")
LOCKED = N_("This item is locked. Solve the previous one first.")


@bp.errorhandler(access.Locked)
def _locked(_e):
    # Only a fixed message: nothing about the locked item (title, text, hints, files) is sent.
    return jsonify(ok=False, correct=False, points=0, locked=True, message=t(LOCKED)), 403


def closed_message(ev) -> str | None:
    """Why submissions are refused right now, or None while the event is running."""
    if ev is None:
        last = current_or_last()
        return t(EVENT_ENDED) if last is not None and last.status == "ended" else t(NO_EVENT)
    if ev.is_paused:
        return t(EVENT_PAUSED)
    return None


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
    if not current_user.is_admin:
        if not ch.is_visible or not _in_event(ev, ch.id):
            abort(404)
        # Sequential mode: an existing but still locked challenge answers 403 (see _locked).
        access.require_unlocked(ev, current_user, ch)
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
    # Sequential mode: players get full data only for unlocked challenges (in event order);
    # locked ones are passed as number + lock stubs, never as Challenge objects.
    items, locked_items = [], []
    if ev is not None and not current_user.is_admin:
        items = access.item_states(ev, current_user)
        open_ids = {s["id"] for s in items if not s["locked"]}
        challenges = [c for c in challenges if c.id in open_ids]
        if ev.sequential_mode:
            rank = {s["id"]: s["number"] for s in items}
            challenges.sort(key=lambda c: rank.get(c.id, 0))
        locked_items = [access.locked_stub(s["number"]) for s in items if s["locked"]]
        items = [s if not s["locked"] else access.locked_stub(s["number"]) for s in items]
    event_ids = set()
    if ev is not None and current_user.is_admin:
        event_ids = {c.id for c in ev.challenges}
    return render_template("challenges/list.html", challenges=challenges, event=ev, event_ids=event_ids,
                           categories=CATEGORIES, difficulties=DIFFICULTIES, category=category,
                           difficulty=difficulty, solved=solved, items=items, locked_items=locked_items,
                           sequential=bool(ev is not None and ev.sequential_mode))


@bp.get("/<int:challenge_id>")
@login_required
def detail(challenge_id: int):
    ev = active_event()
    ch = _get_challenge(challenge_id, ev)
    files = [{"id": f.id, "name": f.original_name, "size": f.size, "size_h": uploads.human_size(f.size),
              "url": url_for("challenges.file_download", challenge_id=ch.id, file_id=f.id)} for f in ch.files]
    found = len(_found_indexes(ev, ch.id)) if ch.flag_mode == "all" else 0
    return jsonify(id=ch.id, title=localized(ch, "title"), category=ch.category, difficulty=ch.difficulty,
                   points=ch.points, description=localized(ch, "description"), solved=_is_solved(ev, ch.id),
                   has_file=bool(ch.file_path), file_name=ch.file_name, files=files,
                   hints=hint_svc.visible_hints(ev, current_user, ch, current_lang()) if ev is not None else [],
                   flag_mode=ch.flag_mode, flag_total=ch.flag_count if ch.flag_mode == "all" else 1,
                   flag_found=found, accepts_flags=ch.accepts_flags, accepts_answers=ch.accepts_answers)


def _found_indexes(ev, challenge_id: int) -> set[int]:
    if ev is None:
        return set()
    return set(db.session.scalars(db.select(FlagProgress.flag_index).where(
        FlagProgress.event_id == ev.id, FlagProgress.user_id == current_user.id,
        FlagProgress.challenge_id == challenge_id)))


@bp.post("/<int:challenge_id>/submit")
@login_required
@limiter.limit("10 per minute")
@cooldown("flag")
def submit(challenge_id: int):
    ev = active_event()
    # Enforced server-side for everyone: points only exist while an event is running.
    msg = closed_message(ev)
    if msg:
        return jsonify(correct=False, points=0, message=msg), 403
    ch = _get_challenge(challenge_id, ev)
    if current_user.is_admin and not _in_event(ev, ch.id):
        return jsonify(correct=False, points=0, message=t("This challenge is not part of the active event.")), 403
    if _is_solved(ev, ch.id):
        return jsonify(correct=True, points=0, message=t("Already solved."))

    if not ch.accepts_flags:
        return jsonify(correct=False, points=0, message=t("This challenge takes a written answer, not a flag.")), 403

    submitted = (request.form.get("flag") or "").strip()[:200]
    index = ch.match_flag(submitted) if submitted else None
    correct = index is not None
    db.session.add(Submission(event_id=ev.id, user_id=current_user.id, challenge_id=ch.id,
                              submitted=submitted, is_correct=correct, ip=client_ip()))
    if correct and ch.flag_mode == "all" and ch.flag_count > 1:
        return _submit_partial(ev, ch, index)
    awarded = 0
    if correct:
        awarded = hint_svc.net_points(ch.points, hint_svc.solve_cost(ev, current_user.id, ch))
        db.session.add(Solve(event_id=ev.id, user_id=current_user.id, challenge_id=ch.id,
                             points_awarded=awarded))
    try:
        db.session.commit()
    except IntegrityError:  # concurrent duplicate solve: unique constraint blocks double points
        db.session.rollback()
        return jsonify(correct=True, points=0, message=t("Already solved."))
    if not correct:
        return jsonify(correct=False, points=0, message=t("Incorrect flag.")), 200
    return jsonify(correct=True, points=awarded, message=t("Correct! +{n} points.", n=awarded))


def _submit_partial(ev, ch: Challenge, index: int):
    """flag_mode='all': remember which flag was found; award points once every flag is in."""
    total = ch.flag_count
    already = index in _found_indexes(ev, ch.id)
    if not already:
        db.session.add(FlagProgress(event_id=ev.id, user_id=current_user.id, challenge_id=ch.id,
                                    flag_index=index))
    try:
        db.session.commit()
    except IntegrityError:  # the same flag sent twice at once: the unique constraint keeps one row
        db.session.rollback()
    found = _found_indexes(ev, ch.id)
    if len(found & set(range(total))) < total:
        msg = (t("You already found this flag. {n}/{m} flags found.", n=len(found), m=total) if already
               else t("Correct flag! {n}/{m} flags found.", n=len(found), m=total))
        return jsonify(correct=True, partial=True, progress=len(found), total=total, points=0, message=msg)
    awarded = hint_svc.net_points(ch.points, hint_svc.solve_cost(ev, current_user.id, ch))
    db.session.add(Solve(event_id=ev.id, user_id=current_user.id, challenge_id=ch.id, points_awarded=awarded))
    try:
        db.session.commit()
    except IntegrityError:  # another request completed the set first: points are awarded once
        db.session.rollback()
        return jsonify(correct=True, progress=total, total=total, points=0, message=t("Already solved."))
    return jsonify(correct=True, progress=total, total=total, points=awarded,
                   message=t("Correct! +{n} points.", n=awarded))


@bp.get("/<int:challenge_id>/files/<int:file_id>")
@login_required
def file_download(challenge_id: int, file_id: int):
    ch = _get_challenge(challenge_id, active_event())
    f = db.session.get(ChallengeFile, file_id)
    if f is None or f.challenge_id != ch.id:
        abort(404)
    try:
        path = uploads.safe_path(f.stored_name)
    except uploads.UploadError:
        abort(404)
    if not path.is_file():
        abort(404)
    return _attachment(send_file(path, as_attachment=True, download_name=f.original_name,
                                 mimetype="application/octet-stream"))


def _attachment(resp):
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Cache-Control"] = "private, no-store"
    return resp


@bp.post("/<int:challenge_id>/hints/<int:hint_id>/unlock")
@login_required
@limiter.limit("30 per minute")
@cooldown("ctf-hint")
def hint_unlock(challenge_id: int, hint_id: int):
    """Open a paid hint. The text is sent only here, after the unlock row exists."""
    ev = active_event()
    msg = closed_message(ev)
    if msg:
        return jsonify(ok=False, message=msg), 403
    ch = _get_challenge(challenge_id, ev)          # 404 outside the event, 403 while locked
    hint = db.session.get(Hint, hint_id)
    if hint is None or hint.challenge_id != ch.id:
        abort(404)
    try:
        res = hint_svc.unlock(ev, current_user, hint, client_ip())
    except hint_svc.HintError as e:
        if str(e) == "locked":
            raise access.Locked(ch.id)
        abort(404)
    return jsonify(ok=True, id=hint.id, hint=hint.localized_text(current_lang()),
                   cost=int(res.unlock.cost_charged or 0), charged=bool(res.charged),
                   charged_now=int(res.cost or 0))


@bp.get("/<int:challenge_id>/file")
@login_required
def download(challenge_id: int):
    ch = _get_challenge(challenge_id, active_event())
    if not ch.file_path:
        abort(404)
    folder = current_app.config.get("UPLOAD_FOLDER") or Path(current_app.root_path).parent / "uploads"
    return _attachment(send_from_directory(folder, ch.file_path, as_attachment=True,
                               download_name=ch.file_name or ch.file_path))


# ------------------------------------------------------------ written answers
def _answer_json(a: AnswerSubmission) -> dict:
    return {"id": a.id, "status": a.status, "points": a.points, "comment": a.comment or "",
            "writeup": a.writeup, "created_at": a.created_at.isoformat() + "Z",
            "files": [{"id": f.id, "name": f.original_name, "size_h": uploads.human_size(f.size),
                       "url": url_for("challenges.answer_file", file_id=f.id)} for f in a.files]}


@bp.get("/<int:challenge_id>/answers")
@login_required
def my_answers(challenge_id: int):
    ev = active_event()
    ch = _get_challenge(challenge_id, ev)
    rows = db.session.scalars(db.select(AnswerSubmission).where(
        AnswerSubmission.user_id == current_user.id, AnswerSubmission.challenge_id == ch.id)
        .order_by(AnswerSubmission.id.desc())).all()
    return jsonify(answers=[_answer_json(a) for a in rows])


@bp.post("/<int:challenge_id>/answer")
@login_required
@limiter.limit("5 per minute")
@cooldown("answer")
def answer(challenge_id: int):
    ev = active_event()
    msg = closed_message(ev)
    if msg:
        return jsonify(ok=False, message=msg), 403
    ch = _get_challenge(challenge_id, ev)
    if current_user.is_admin and not _in_event(ev, ch.id):
        return jsonify(ok=False, message=t("This challenge is not part of the active event.")), 403
    if not ch.accepts_answers:
        return jsonify(ok=False, message=t("This challenge takes a flag, not a written answer.")), 403
    if _is_solved(ev, ch.id):
        return jsonify(ok=False, message=t("Already solved.")), 409
    pending = db.session.scalar(db.select(AnswerSubmission.id).where(
        AnswerSubmission.event_id == ev.id, AnswerSubmission.user_id == current_user.id,
        AnswerSubmission.challenge_id == ch.id, AnswerSubmission.status == "pending"))
    if pending is not None:
        return jsonify(ok=False, message=t("Your previous answer is still waiting for review.")), 409

    cfg = current_app.config
    writeup = (request.form.get("writeup") or "").strip()[:20000]
    files = uploads.files_from(request, "files")
    max_files = cfg.get("SUBMISSION_MAX_FILES", 5)
    if len(files) > max_files:
        return jsonify(ok=False, message=t("You can attach at most {n} files.", n=max_files)), 400
    if not writeup and not files:
        return jsonify(ok=False, message=t("Write an answer or attach at least one file.")), 400

    saved = []
    try:
        for fs in files:
            saved.append(uploads.save(fs, cfg["SUBMISSION_FILE_EXTENSIONS"], cfg["SUBMISSION_FILE_MAX_MB"]))
    except uploads.UploadError as e:
        for s in saved:
            uploads.remove(s.stored_name)
        return jsonify(ok=False, message=t(e.msg, **e.args_)), 400

    sub = AnswerSubmission(event_id=ev.id, user_id=current_user.id, challenge_id=ch.id, writeup=writeup)
    for s in saved:
        sub.files.append(AnswerFile(stored_name=s.stored_name, original_name=s.original_name, ext=s.ext,
                                    size=s.size, sha256=s.sha256))
    db.session.add(sub)
    try:
        db.session.commit()
    except IntegrityError:  # H2: lost a race with a parallel request; uq_answer_pending kept one
        db.session.rollback()
        for s in saved:
            uploads.remove(s.stored_name)
        return jsonify(ok=False, message=t("Your previous answer is still waiting for review.")), 409
    except Exception:
        db.session.rollback()
        for s in saved:
            uploads.remove(s.stored_name)
        raise
    return jsonify(ok=True, message=t("Answer sent. An admin will review it."), answer=_answer_json(sub))


@bp.get("/answers/files/<int:file_id>")
@login_required
def answer_file(file_id: int):
    f = db.session.get(AnswerFile, file_id)
    if f is None or (f.submission.user_id != current_user.id and not current_user.is_admin):
        abort(404)
    try:
        path = uploads.safe_path(f.stored_name)
    except uploads.UploadError:
        abort(404)
    if not path.is_file():
        abort(404)
    return send_file(path, as_attachment=True, download_name=f.original_name, mimetype="application/octet-stream")
