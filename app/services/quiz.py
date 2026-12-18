"""Quiz mode: attempts, autosave, hints, grading and results.

Rules
* answers are accepted only while the quiz event is running (callers check ``closed_message``);
* an attempt is open until "Submit all"; after that it is read-only;
* auto-graded types (short / single / multi) are scored on submit:
  correct -> points - paid hint costs (services.hints, floor 0), wrong or empty -> -negative_points;
  the legacy hint_penalty / hint_used pair is no longer used for scoring;
* long text and file answers start ungraded (is_correct None) and are scored by an admin;
  a positive manual grade is reduced by the same hint costs (floor 0);
* attempt.score = sum of the awarded points of its graded answers, recomputed after manual grading;
* double submit is impossible: submit() only acts on an attempt whose submitted_at is NULL, using a
  conditional UPDATE so two concurrent requests cannot both grade it.
"""
from __future__ import annotations

import csv
import io
import json

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError

from ..extensions import db
from ..models import QuizAnswer, QuizAttempt, QuizQuestion, User, utcnow


# --------------------------------------------------------------------------- attempts
def attempts_of(ev, user_id: int) -> list[QuizAttempt]:
    return db.session.scalars(select(QuizAttempt).where(
        QuizAttempt.event_id == ev.id, QuizAttempt.user_id == user_id).order_by(QuizAttempt.number)).all()


def open_attempt(ev, user_id: int) -> QuizAttempt | None:
    return db.session.scalar(select(QuizAttempt).where(
        QuizAttempt.event_id == ev.id, QuizAttempt.user_id == user_id, QuizAttempt.submitted_at.is_(None)))


def can_start(ev, user_id: int) -> bool:
    done = db.session.scalar(select(func.count(QuizAttempt.id)).where(
        QuizAttempt.event_id == ev.id, QuizAttempt.user_id == user_id))
    return done < max(1, ev.quiz_attempts or 1)


def start_attempt(ev, user_id: int) -> QuizAttempt | None:
    """The open attempt, or a new one if attempts remain. None when all attempts are used."""
    att = open_attempt(ev, user_id)
    if att is not None:
        return att
    if not can_start(ev, user_id):
        return None
    number = (db.session.scalar(select(func.max(QuizAttempt.number)).where(
        QuizAttempt.event_id == ev.id, QuizAttempt.user_id == user_id)) or 0) + 1
    att = QuizAttempt(event_id=ev.id, user_id=user_id, number=number)
    db.session.add(att)
    try:
        db.session.flush()
    except IntegrityError:
        # A parallel request created this attempt number first (uq_quiz_attempt): use its attempt.
        db.session.rollback()
        return open_attempt(ev, user_id)
    return att


def still_open(att: QuizAttempt) -> bool:
    """Re-check, under SQLite's write lock, that the attempt was not submitted meanwhile.

    The no-op conditional UPDATE takes the write lock and matches only while submitted_at is NULL,
    so a hint/upload/save cannot change an attempt that a parallel "Submit all" already graded."""
    res = db.session.execute(update(QuizAttempt).where(
        QuizAttempt.id == att.id, QuizAttempt.submitted_at.is_(None)).values(submitted_at=None)
        .execution_options(synchronize_session=False))
    return res.rowcount == 1


def answer_for(att: QuizAttempt, q: QuizQuestion, create: bool = True) -> QuizAnswer | None:
    a = db.session.scalar(select(QuizAnswer).where(QuizAnswer.attempt_id == att.id,
                                                   QuizAnswer.question_id == q.id))
    if a is None and create:
        att_id = att.id
        a = QuizAnswer(attempt_id=att_id, question_id=q.id, value="")
        db.session.add(a)
        try:
            db.session.flush()
        except IntegrityError:
            # A parallel request inserted this answer row first (uq_quiz_answer): load that row.
            db.session.rollback()
            a = db.session.scalar(select(QuizAnswer).where(QuizAnswer.attempt_id == att_id,
                                                           QuizAnswer.question_id == q.id))
    return a


def answers_map(att: QuizAttempt | None) -> dict[int, QuizAnswer]:
    if att is None:
        return {}
    return {a.question_id: a for a in att.answers}


# --------------------------------------------------------------------------- values
def parse_choice(q: QuizQuestion, raw: list[str]) -> list[int]:
    n = len(q.option_list())
    out = []
    for x in raw:
        try:
            i = int(x)
        except (TypeError, ValueError):
            continue
        if 0 <= i < n and i not in out:
            out.append(i)
    if q.qtype == "single":
        out = out[:1]
    return sorted(out)


def stored_value(q: QuizQuestion, a: QuizAnswer | None):
    """The answer in the shape grade() expects: str for short/long, list[int] for choices."""
    if a is None:
        return [] if q.qtype in ("single", "multi") else ""
    if q.qtype in ("single", "multi"):
        try:
            v = json.loads(a.value or "[]")
            return [int(x) for x in v] if isinstance(v, list) else []
        except (ValueError, TypeError):
            return []
    return a.value or ""


def set_value(q: QuizQuestion, a: QuizAnswer, form_values: list[str]) -> None:
    if q.qtype in ("single", "multi"):
        a.value = json.dumps(parse_choice(q, form_values))
    elif q.qtype in ("short", "long"):
        limit = 500 if q.qtype == "short" else 20000
        a.value = (form_values[0] if form_values else "")[:limit]


def is_answered(q: QuizQuestion, a: QuizAnswer | None) -> bool:
    if a is None:
        return False
    if q.qtype == "file":
        return bool(a.stored_name)
    v = stored_value(q, a)
    return bool(v.strip()) if isinstance(v, str) else bool(v)


# --------------------------------------------------------------------------- grading
def _hint_costs(att: QuizAttempt) -> dict[tuple[int, int], int]:
    from . import hints as hint_svc  # lazy: hints -> access -> quiz
    return hint_svc.cost_by_question(att.event_id, att.user_id)


def grade_answer(q: QuizQuestion, a: QuizAnswer, hint_cost: int = 0) -> None:
    """``hint_cost``: points charged for this user's opened hints of ``q`` (HintUnlock)."""
    from .hints import net_points
    if not q.auto_graded:
        a.is_correct, a.points = None, None
        return
    ok = is_answered(q, a) and q.grade(stored_value(q, a))
    a.is_correct = ok
    if ok:
        a.points = net_points(q.points, hint_cost)
    else:
        a.points = -abs(q.negative_points or 0) if is_answered(q, a) else 0


def recompute(att: QuizAttempt) -> int:
    att.score = sum(a.points or 0 for a in att.answers if a.points is not None)
    return att.score


def submit(ev, att: QuizAttempt, rollback: bool = True) -> bool:
    """Grade and close an open attempt. False if it was already submitted (no double award)."""
    res = db.session.execute(update(QuizAttempt).where(
        QuizAttempt.id == att.id, QuizAttempt.submitted_at.is_(None)).values(submitted_at=utcnow()))
    if res.rowcount != 1:
        if rollback:
            db.session.rollback()
        return False
    db.session.refresh(att)
    have = answers_map(att)
    costs = _hint_costs(att)  # read after the conditional UPDATE above took the write lock
    for q in ev.questions:
        a = have.get(q.id)
        if a is None:  # unanswered questions are recorded so results show them
            a = QuizAnswer(attempt_id=att.id, question_id=q.id, value="")
            db.session.add(a)
            att.answers.append(a)
        grade_answer(q, a, costs.get((att.user_id, q.id), 0))
    recompute(att)
    return True


def submit_open(ev) -> int:
    """Submit every attempt still open when the quiz ends, so typed answers count. Returns how many."""
    open_ = db.session.scalars(select(QuizAttempt).where(
        QuizAttempt.event_id == ev.id, QuizAttempt.submitted_at.is_(None))).all()
    return sum(1 for att in open_ if submit(ev, att, rollback=False))


def manual_grade(a: QuizAnswer, points: int | None, comment: str) -> None:
    q = a.question
    if points is None:
        a.is_correct, a.points = None, None
    else:
        from .hints import net_points
        points = max(-abs(q.negative_points or 0), min(q.points, points))
        a.is_correct = points > 0  # correctness (and sequential unlock) uses the grade itself
        if points > 0:
            points = net_points(points, _hint_costs(a.attempt).get((a.attempt.user_id, q.id), 0))
        a.points = points
    a.comment = comment[:2000] or None
    recompute(a.attempt)


def pending_count(ev) -> int:
    return db.session.scalar(select(func.count(QuizAnswer.id)).join(QuizAttempt).join(QuizQuestion).where(
        QuizAttempt.event_id == ev.id, QuizAttempt.submitted_at.is_not(None),
        QuizAnswer.is_correct.is_(None), QuizQuestion.qtype.in_(("long", "file")),
        ((QuizAnswer.value != "") | QuizAnswer.stored_name.is_not(None)))) or 0


# --------------------------------------------------------------------------- results
def best_scores(event_id: int, until=None) -> dict[int, tuple[int, object]]:
    """user_id -> (best submitted score, when that attempt was submitted). ``until`` honors a freeze."""
    cond = [QuizAttempt.event_id == event_id, QuizAttempt.submitted_at.is_not(None)]
    if until is not None:
        cond.append(QuizAttempt.submitted_at <= until)
    rows = db.session.execute(select(QuizAttempt.user_id, QuizAttempt.score, QuizAttempt.submitted_at)
                              .where(*cond)).all()
    best: dict[int, tuple[int, object]] = {}
    for uid, score, at in rows:
        score = score or 0
        cur = best.get(uid)
        if cur is None or score > cur[0] or (score == cur[0] and at < cur[1]):
            best[uid] = (score, at)
    return best


def results(ev) -> list[QuizAttempt]:
    return db.session.scalars(select(QuizAttempt).join(User).where(QuizAttempt.event_id == ev.id)
                              .order_by(QuizAttempt.score.desc().nulls_last(), User.username,
                                        QuizAttempt.number)).all()


def results_csv(ev) -> str:
    qs = list(ev.questions)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["username", "display_name", "attempt", "submitted_at_utc", "score"]
               + [f"Q{i}" for i in range(1, len(qs) + 1)])
    for att in results(ev):
        have = answers_map(att)
        cells = []
        for q in qs:
            a = have.get(q.id)
            cells.append("" if a is None or a.points is None else a.points)
        w.writerow([_csv_safe(att.user.username), _csv_safe(att.user.display_name), att.number,
                    att.submitted_at.isoformat(timespec="seconds") if att.submitted_at else "",
                    att.score if att.score is not None else ""] + cells)
    return buf.getvalue()


def _csv_safe(v: str) -> str:
    """Stop spreadsheet formula injection from user-chosen names."""
    v = v or ""
    return "'" + v if v[:1] in ("=", "+", "-", "@", "\t", "\r") else v


# --------------------------------------------------------------------------- builder
def renumber(ev) -> None:
    for i, q in enumerate(sorted(ev.questions, key=lambda x: (x.position, x.id))):
        q.position = i


def move(q: QuizQuestion, delta: int) -> None:
    ev = q.event
    renumber(ev)
    qs = sorted(ev.questions, key=lambda x: x.position)
    i = qs.index(q)
    j = i + delta
    if 0 <= j < len(qs):
        qs[i].position, qs[j].position = qs[j].position, qs[i].position


def copy_question(q: QuizQuestion, event_id: int | None = None, position: int | None = None) -> QuizQuestion:
    return QuizQuestion(event_id=event_id if event_id is not None else q.event_id,
                        position=q.position if position is None else position, qtype=q.qtype,
                        text=q.text, text_az=q.text_az, options=q.options, correct=q.correct, points=q.points,
                        negative_points=q.negative_points, hint=q.hint, hint_penalty=q.hint_penalty,
                        case_sensitive=q.case_sensitive)


def reset(ev) -> int:
    """Delete every attempt of the event (and its answer files). Returns attempts removed."""
    from .. import uploads
    atts = db.session.scalars(select(QuizAttempt).where(QuizAttempt.event_id == ev.id)).all()
    names = [a.stored_name for att in atts for a in att.answers if a.stored_name]
    for att in atts:
        db.session.delete(att)
    for n in names:
        uploads.remove(n)
    return len(atts)
