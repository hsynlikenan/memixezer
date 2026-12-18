"""Quiz mode, competitor side: start an attempt, autosave answers, reveal hints, upload files, submit.

Every write needs a running (not paused) quiz event and an open attempt of the current user.
No route ever returns correct answers or any time information.
"""
from __future__ import annotations

import json

from flask import (Blueprint, abort, current_app, flash, jsonify, redirect, render_template, request,
                   send_file, url_for)
from flask_login import current_user, login_required

from .. import uploads
from ..extensions import client_ip, db, limiter
from ..ratelimit import cooldown
from ..i18n import N_, current_lang, t
from ..models import Hint, QuestionFile, QuizAnswer, QuizQuestion
from ..services import access
from ..services import hints as hint_svc
from ..services import quiz as quiz_svc
from ..services.events import active_event
from .admin import QTYPE_LABELS
from .challenges import closed_message

bp = Blueprint("quiz", __name__, url_prefix="/quiz")

LOCKED = N_("This item is locked. Solve the previous one first.")


@bp.errorhandler(access.Locked)
def _locked(_e):
    # Generic answer: never says which question it is or what it contains.
    return jsonify(ok=False, locked=True, message=t(LOCKED)), 403



@bp.app_template_filter("fromjson_list")
def _fromjson_list(raw) -> list:
    try:
        v = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return []
    return [x for x in v if isinstance(x, int)] if isinstance(v, list) else []


@bp.app_template_filter("human_size")
def _human_size(n) -> str:
    return uploads.human_size(n)


def _file_cfg():
    cfg = current_app.config
    return cfg["SUBMISSION_FILE_EXTENSIONS"], cfg["SUBMISSION_FILE_MAX_MB"]


def _live_quiz():
    """(event, None) while a quiz runs, else (None, refusal message)."""
    ev = active_event()
    msg = closed_message(ev)
    if msg:
        return None, msg
    if not ev.is_quiz:
        return None, t("The running event is not a quiz.")
    return ev, None


def _refuse(msg: str, code: int = 403):
    return jsonify(ok=False, message=msg), code


def _question(ev, question_id: int) -> QuizQuestion:
    q = db.session.get(QuizQuestion, question_id)
    if q is None or q.event_id != ev.id:
        abort(404)
    if not current_user.is_admin:
        access.require_unlocked(ev, current_user, q)
    return q


def _attachment(resp):
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Cache-Control"] = "private, no-store"
    return resp


@bp.get("/")
@login_required
def index():
    ev = active_event()
    msg = closed_message(ev)
    if not msg and not ev.is_quiz:
        msg = t("The running event is not a quiz.")
    if msg:
        return render_template("quiz/page.html", ev=None, closed=msg)
    all_questions = list(ev.questions)
    questions, items, locked_items = all_questions, [], []
    if not current_user.is_admin:
        items = access.item_states(ev, current_user)
        open_ids = {it["id"] for it in items if not it["locked"]}
        number = {it["id"]: it["number"] for it in items}
        questions = sorted((q for q in all_questions if q.id in open_ids), key=lambda q: number.get(q.id, 0))
        items = [access.locked_stub(it["number"]) if it["locked"] else it for it in items]
        locked_items = [it for it in items if it.get("locked")]
    att = None if current_user.is_admin else quiz_svc.open_attempt(ev, current_user.id)
    history = [] if current_user.is_admin else [a for a in quiz_svc.attempts_of(ev, current_user.id)
                                                 if a.submitted_at is not None]
    pending = {h.id: any(x.is_correct is None and (x.value or x.stored_name)
                         for x in h.answers if x.question and not x.question.auto_graded) for h in history}
    can_start = (not current_user.is_admin) and att is None and quiz_svc.can_start(ev, current_user.id)
    types, mb = _file_cfg()
    return render_template("quiz/page.html", ev=ev, closed=None, questions=questions, att=att,
                           answers=quiz_svc.answers_map(att), editable=att is not None, labels=QTYPE_LABELS,
                           history=history, pending=pending, can_start=can_start,
                           attempts_left=max(0, max(1, ev.quiz_attempts or 1) - len(history) - (1 if att else 0)),
                           file_types=", ".join(types), file_mb=mb, max_score=sum(q.points for q in all_questions),
                           items=items, locked_items=locked_items, sequential=bool(ev.sequential_mode),
                           hints={q.id: hint_svc.visible_hints(ev, current_user, q, current_lang()) for q in questions})


@bp.post("/start")
@login_required
@limiter.limit("10 per minute")
@cooldown("quiz-start")
def start():
    ev, msg = _live_quiz()
    if msg:
        flash(msg, "error")
        return redirect(url_for("quiz.index"))
    if current_user.is_admin:
        flash(t("Admins cannot take the quiz. Use the preview instead."), "error")
        return redirect(url_for("quiz.index"))
    if not ev.questions:
        flash(t("This quiz has no questions yet."), "error")
        return redirect(url_for("quiz.index"))
    att = quiz_svc.start_attempt(ev, current_user.id)
    if att is None:
        flash(t("You have used all your attempts."), "error")
    else:
        db.session.commit()
    return redirect(url_for("quiz.index"))


def _open(ev):
    if current_user.is_admin:
        return None
    return quiz_svc.open_attempt(ev, current_user.id)


@bp.post("/save")
@login_required
@limiter.limit("120 per minute")
def save():
    ev, msg = _live_quiz()
    if msg:
        return _refuse(msg)
    att = _open(ev)
    if att is None:
        return _refuse(t("You have no open attempt."), 409)
    try:
        qid = int(request.form.get("question_id", ""))
    except ValueError:
        abort(400)
    q = _question(ev, qid)
    if q.qtype == "file":
        abort(400)
    a = quiz_svc.answer_for(att, q)
    quiz_svc.set_value(q, a, request.form.getlist("value"))
    if not quiz_svc.still_open(att):
        db.session.rollback()
        return _refuse(t("This attempt was already submitted."), 409)
    db.session.commit()
    return jsonify(ok=True, message=t("Saved"), answered=quiz_svc.is_answered(q, a))


@bp.post("/hint/<int:question_id>")
@login_required
@limiter.limit("30 per minute")
@cooldown("quiz-hint")
def hint(question_id: int):
    ev, msg = _live_quiz()
    if msg:
        return _refuse(msg)
    att = _open(ev)
    if att is None:
        return _refuse(t("You have no open attempt."), 409)
    q = _question(ev, question_id)
    h = hint_svc.legacy_question_hint(q)
    if h is None:
        abort(404)
    # Charged once through the hint system (uq_hint_unlock); scoring reads HintUnlock, not hint_used.
    try:
        res = hint_svc.unlock(ev, current_user, h, client_ip())
    except hint_svc.HintError as e:
        db.session.rollback()
        if str(e) == "no open attempt":
            return _refuse(t("This attempt was already submitted."), 409)
        if str(e) == "locked":
            raise access.Locked(q.id)
        abort(404)
    a = quiz_svc.answer_for(att, q)
    a.hint_used = True  # display flag only
    if not quiz_svc.still_open(att):
        db.session.rollback()
        return _refuse(t("This attempt was already submitted."), 409)
    db.session.commit()
    charged = int(res.unlock.cost_charged or 0)
    return jsonify(ok=True, id=h.id, hint=h.localized_text(current_lang()), penalty=charged, cost=charged,
                   charged=bool(res.charged), charged_now=int(res.cost or 0))


@bp.post("/hints/<int:hint_id>/unlock")
@login_required
@limiter.limit("30 per minute")
@cooldown("quiz-hint")
def hint_unlock(hint_id: int):
    ev, msg = _live_quiz()
    if msg:
        return _refuse(msg)
    hint = db.session.get(Hint, hint_id)
    if hint is None or hint.question_id is None:
        abort(404)
    q = _question(ev, hint.question_id)  # 404 outside the event, 403 if locked
    try:
        res = hint_svc.unlock(ev, current_user, hint, client_ip())
    except hint_svc.HintError as e:
        db.session.rollback()
        if str(e) == "locked":
            raise access.Locked(q.id)
        if str(e) == "no open attempt":
            return _refuse(t("You have no open attempt."), 409)
        abort(404)
    return jsonify(ok=True, id=hint.id, hint=hint.localized_text(current_lang()),
                   cost=int(res.unlock.cost_charged or 0), charged=bool(res.charged),
                   charged_now=int(res.cost or 0))


@bp.get("/questions/<int:question_id>/files/<int:file_id>")
@login_required
@limiter.limit("60 per minute")
def question_file(question_id: int, file_id: int):
    ev = active_event()
    if current_user.is_admin:
        # Admins may fetch any question file, even outside a running event.
        q = db.session.get(QuizQuestion, question_id)
        if q is None:
            abort(404)
    else:
        if closed_message(ev) or not ev.is_quiz:
            abort(404)  # event inactive: no downloads
        q = _question(ev, question_id)
    f = db.session.get(QuestionFile, file_id)
    if f is None or f.question_id != q.id:
        abort(404)
    try:
        path = uploads.safe_path(f.stored_name)
    except uploads.UploadError:
        abort(404)
    if not path.is_file():
        abort(404)
    return _attachment(send_file(path, as_attachment=True, download_name=f.original_name or path.name,
                                 mimetype="application/octet-stream", max_age=0))


@bp.post("/file/<int:question_id>")
@login_required
@limiter.limit("20 per minute")
@cooldown("quiz-upload")
def upload(question_id: int):
    ev, msg = _live_quiz()
    if msg:
        return _refuse(msg)
    att = _open(ev)
    if att is None:
        return _refuse(t("You have no open attempt."), 409)
    q = _question(ev, question_id)
    if q.qtype != "file":
        abort(400)
    files = uploads.files_from(request, "file")
    if len(files) != 1:
        return _refuse(t("Choose one file."), 400)
    types, mb = _file_cfg()
    try:
        saved = uploads.save(files[0], types, mb)
    except uploads.UploadError as e:
        return _refuse(t(e.msg, **e.args_), 400)
    a = quiz_svc.answer_for(att, q)
    old = a.stored_name
    a.stored_name, a.original_name = saved.stored_name, saved.original_name
    if not quiz_svc.still_open(att):
        db.session.rollback()
        uploads.remove(saved.stored_name)
        return _refuse(t("This attempt was already submitted."), 409)
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        uploads.remove(saved.stored_name)
        raise
    if old and old != saved.stored_name:
        uploads.remove(old)
    return jsonify(ok=True, message=t("Saved"), name=saved.original_name,
                   url=url_for("quiz.answer_file", answer_id=a.id))


@bp.get("/files/<int:answer_id>")
@login_required
def answer_file(answer_id: int):
    a = db.session.get(QuizAnswer, answer_id)
    if a is None or not a.stored_name or not (current_user.is_admin or a.attempt.user_id == current_user.id):
        abort(404)
    try:
        path = uploads.safe_path(a.stored_name)
    except uploads.UploadError:
        abort(404)
    if not path.is_file():
        abort(404)
    return _attachment(send_file(path, as_attachment=True, download_name=a.original_name or path.name,
                                 mimetype="application/octet-stream"))


@bp.post("/submit")
@login_required
@limiter.limit("10 per minute")
@cooldown("quiz-submit")
def submit():
    ev, msg = _live_quiz()
    if msg:
        flash(msg, "error")
        return redirect(url_for("quiz.index"))
    att = _open(ev)
    if att is None:
        flash(t("You have no open attempt."), "error")
        return redirect(url_for("quiz.index"))
    # Save the final state of the form first, so nothing typed after the last autosave is lost.
    open_ids = access.unlocked_ids(ev, current_user)
    for q in ev.questions:
        if q.id not in open_ids:
            continue
        key = f"q{q.id}"
        if q.qtype in ("short", "long") and key in request.form:
            quiz_svc.set_value(q, quiz_svc.answer_for(att, q), request.form.getlist(key))
        elif q.qtype in ("single", "multi") and request.form.get("_full") == "1":
            quiz_svc.set_value(q, quiz_svc.answer_for(att, q), request.form.getlist(key))
    db.session.flush()
    if quiz_svc.submit(ev, att):
        db.session.commit()
        flash(t("Your answers were submitted."), "success")
    else:
        flash(t("This attempt was already submitted."), "error")
    return redirect(url_for("quiz.index"))
