"""Sequential ("Bandit") mode: which challenges / quiz questions a user may see.

With ``Event.sequential_mode`` off everything in the event is unlocked. With it on, item N+1 is
unlocked only once items 1..N are all *done*:

* CTF challenge: the user has a ``Solve`` for it in this event. A flag solve creates the Solve
  at once; a manual / write-up answer creates it only when an admin approves the answer, so a
  pending or rejected answer keeps the next challenge locked.
* Quiz question: an answer of the user in this event is graded correct (``is_correct`` True).
  Auto-graded questions (short / single / multi) also count while the attempt is still open,
  by grading the saved value on the fly (nothing is written). Long / file questions need an
  admin grade with points > 0; ``is_correct`` None (pending) keeps the next question locked.

Admins bypass every lock. Routes must call ``require_*`` (or ``is_unlocked``) before sending a
title, text, hint or file of an item, and must render locked items from ``locked_stub`` only.
"""
from __future__ import annotations

from sqlalchemy import select

from ..extensions import db
from ..models import (Challenge, Event, QuizAnswer, QuizAttempt, QuizQuestion, Solve,
                      event_challenges)


class Locked(Exception):
    """The item exists but is still locked for this user (routes answer 403)."""


# --------------------------------------------------------------------------- order
def ordered_challenges(ev: Event, visible_only: bool = True) -> list[Challenge]:
    """The event's challenges in admin-defined order: event_challenges.position, then id."""
    q = (select(Challenge)
         .join(event_challenges, event_challenges.c.challenge_id == Challenge.id)
         .where(event_challenges.c.event_id == ev.id)
         .order_by(event_challenges.c.position, Challenge.id))
    if visible_only:
        q = q.where(Challenge.is_visible.is_(True))
    return list(db.session.scalars(q).all())


def ordered_questions(ev: Event) -> list[QuizQuestion]:
    return list(db.session.scalars(select(QuizQuestion).where(QuizQuestion.event_id == ev.id)
                                   .order_by(QuizQuestion.position, QuizQuestion.id)).all())


def ordered_items(ev: Event) -> list:
    return ordered_questions(ev) if ev.is_quiz else ordered_challenges(ev)


# --------------------------------------------------------------------------- done
def solved_challenge_ids(ev: Event, user_id: int) -> set[int]:
    return set(db.session.scalars(select(Solve.challenge_id).where(
        Solve.event_id == ev.id, Solve.user_id == user_id)).all())


def done_question_ids(ev: Event, user_id: int) -> set[int]:
    """Questions the user has answered correctly in any attempt of this event."""
    rows = db.session.execute(
        select(QuizAnswer, QuizAttempt.submitted_at)
        .join(QuizAttempt, QuizAttempt.id == QuizAnswer.attempt_id)
        .where(QuizAttempt.event_id == ev.id, QuizAttempt.user_id == user_id)).all()
    if not rows:
        return set()
    from . import quiz as quiz_svc  # local import: avoids a cycle if quiz ever imports access
    questions = {q.id: q for q in ordered_questions(ev)}
    done: set[int] = set()
    for a, submitted_at in rows:
        if a.is_correct is True:
            done.add(a.question_id)
            continue
        q = questions.get(a.question_id)
        # An open attempt is graded only at submit: grade auto-graded answers live (read-only).
        if submitted_at is None and q is not None and q.auto_graded and a.is_correct is None:
            if quiz_svc.is_answered(q, a) and q.grade(quiz_svc.stored_value(q, a)):
                done.add(q.id)
    return done


def done_ids(ev: Event, user_id: int) -> set[int]:
    return done_question_ids(ev, user_id) if ev.is_quiz else solved_challenge_ids(ev, user_id)


# --------------------------------------------------------------------------- locks
def _is_admin(user) -> bool:
    return bool(getattr(user, "is_admin", False))


def unlocked_ids(ev: Event, user, items: list | None = None) -> set[int]:
    """Ids of the event's items this user may open."""
    items = ordered_items(ev) if items is None else items
    if not ev.sequential_mode or _is_admin(user):
        return {it.id for it in items}
    done = done_ids(ev, user.id)
    out: set[int] = set()
    for it in items:
        out.add(it.id)          # the first not-done item is open ...
        if it.id not in done:
            break               # ... and everything after it stays locked
    return out


def is_unlocked(ev: Event, user, item) -> bool:
    items = ordered_items(ev)
    if item.id not in {it.id for it in items}:
        return False  # not part of this event (or a hidden challenge)
    return item.id in unlocked_ids(ev, user, items)


def require_unlocked(ev: Event, user, item) -> None:
    """Raise Locked unless the user may open the item. Routes map it to 403 (or 404 if not in event)."""
    if not is_unlocked(ev, user, item):
        raise Locked(item.id)


def item_states(ev: Event, user) -> list[dict]:
    """Per item, in order: number, id, and whether it is locked / done. Safe for templates and JSON:
    it carries no title, text, hint or file data, so locked items can be drawn as number + lock."""
    items = ordered_items(ev)
    unlocked = unlocked_ids(ev, user, items)
    done = done_ids(ev, user.id) if user is not None and getattr(user, "id", None) else set()
    return [{"number": n, "id": it.id, "locked": it.id not in unlocked, "done": it.id in done}
            for n, it in enumerate(items, start=1)]


def locked_stub(number: int) -> dict:
    """The only data a locked item may expose."""
    return {"number": number, "locked": True}
