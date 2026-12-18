"""Paid hints for challenges and quiz questions.

* A hint's text leaves the server only after the user unlocked it (``visible_hints``).
* ``unlock`` is atomic: it takes SQLite's write lock first, then inserts one ``HintUnlock``.
  The unique key ``uq_hint_unlock(event_id, user_id, hint_id)`` is the final guard, so a
  double click or parallel requests charge exactly once.
* The charge is capped by what is left of the item's reward, so the costs recorded for one
  item never add up to more than its points: the net reward never goes below 0.
  ``net_points`` applies the same floor for callers that compute a reward.
* A CTF challenge already solved costs nothing to open (its points are already fixed).
  A quiz hint needs an open attempt; it is refused once the attempt is submitted.
"""
from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError

from ..extensions import db
from ..models import Challenge, Event, Hint, HintUnlock, QuizQuestion, Solve, audit
from . import access


class HintError(Exception):
    """The hint cannot be opened here: not in this event, item locked, or no open attempt."""


@dataclass
class UnlockResult:
    unlock: HintUnlock
    charged: bool   # False when the hint was already open (nothing new charged)
    cost: int       # points charged by this call (0 if already open)


# --------------------------------------------------------------------------- helpers
def net_points(base: int, cost: int) -> int:
    """Reward after hint costs, never below 0."""
    return max(0, int(base or 0) - int(cost or 0))


def item_of(hint: Hint):
    """The challenge or quiz question the hint belongs to."""
    if hint.challenge_id is not None:
        return db.session.get(Challenge, hint.challenge_id)
    return db.session.get(QuizQuestion, hint.question_id)


def _item_hint_ids(item) -> list[int]:
    col = Hint.question_id if isinstance(item, QuizQuestion) else Hint.challenge_id
    return list(db.session.scalars(select(Hint.id).where(col == item.id)).all())


def _belongs(ev: Event, hint: Hint, item) -> bool:
    if item is None:
        return False
    if isinstance(item, QuizQuestion):
        return ev.is_quiz and item.event_id == ev.id
    return not ev.is_quiz and any(c.id == item.id for c in access.ordered_challenges(ev))


def unlocked_hint_ids(ev: Event, user_id: int) -> set[int]:
    return set(db.session.scalars(select(HintUnlock.hint_id).where(
        HintUnlock.event_id == ev.id, HintUnlock.user_id == user_id)).all())


def hint_cost_total(ev: Event, user_id: int, item) -> int:
    """Points charged for this user's opened hints of one item in this event."""
    ids = _item_hint_ids(item)
    if not ids:
        return 0
    return int(db.session.scalar(select(func.coalesce(func.sum(HintUnlock.cost_charged), 0)).where(
        HintUnlock.event_id == ev.id, HintUnlock.user_id == user_id, HintUnlock.hint_id.in_(ids))) or 0)


def solve_cost(ev: Event, user_id: int, item) -> int:
    """``hint_cost_total`` read under SQLite's write lock, for callers about to insert a Solve.

    The no-op UPDATE (matches no row) takes the write lock before the read, the same lock
    ``unlock`` takes, so a hint opened in parallel is either counted here or sees the Solve and
    is charged 0. The caller's commit (or rollback) releases the lock.
    """
    db.session.execute(update(HintUnlock).where(HintUnlock.id == -1)
                       .values(cost_charged=HintUnlock.cost_charged))
    return hint_cost_total(ev, user_id, item)


def cost_by_challenge(event_id: int, user_id: int | None = None) -> dict[tuple[int, int], int]:
    """(user_id, challenge_id) -> total charged. For scoring CTF events."""
    q = (select(HintUnlock.user_id, Hint.challenge_id, func.sum(HintUnlock.cost_charged))
         .join(Hint, Hint.id == HintUnlock.hint_id)
         .where(HintUnlock.event_id == event_id, Hint.challenge_id.is_not(None))
         .group_by(HintUnlock.user_id, Hint.challenge_id))
    if user_id is not None:
        q = q.where(HintUnlock.user_id == user_id)
    return {(u, c): int(s or 0) for u, c, s in db.session.execute(q).all()}


def cost_by_question(event_id: int, user_id: int | None = None) -> dict[tuple[int, int], int]:
    """(user_id, question_id) -> total charged. For grading quiz answers."""
    q = (select(HintUnlock.user_id, Hint.question_id, func.sum(HintUnlock.cost_charged))
         .join(Hint, Hint.id == HintUnlock.hint_id)
         .where(HintUnlock.event_id == event_id, Hint.question_id.is_not(None))
         .group_by(HintUnlock.user_id, Hint.question_id))
    if user_id is not None:
        q = q.where(HintUnlock.user_id == user_id)
    return {(u, qid): int(s or 0) for u, qid, s in db.session.execute(q).all()}


# --------------------------------------------------------------------------- display
def visible_hints(ev: Event, user, item, lang: str = "en") -> list[dict]:
    """Hints of an item for the page / JSON. Text is included only for opened hints
    (admins see all). A locked item yields nothing at all."""
    is_admin = bool(getattr(user, "is_admin", False))
    if not access.is_unlocked(ev, user, item):
        return []
    opened = unlocked_hint_ids(ev, user.id)
    out = []
    for n, h in enumerate(item.hints, start=1):
        is_open = h.id in opened
        row = {"id": h.id, "number": n, "cost": int(h.cost or 0), "unlocked": is_open}
        if is_open or is_admin:
            row["text"] = h.localized_text(lang)
        out.append(row)
    return out


def unlocks_for_admin(ev: Event) -> list[HintUnlock]:
    """Who opened which hint in this event, newest first."""
    return list(db.session.scalars(select(HintUnlock).where(HintUnlock.event_id == ev.id)
                                   .order_by(HintUnlock.created_at.desc(), HintUnlock.id.desc())).all())


# --------------------------------------------------------------------------- unlock
def legacy_question_hint(q: QuizQuestion) -> Hint | None:
    """The Hint row behind the legacy one-hint-per-question button: the question's first hint.

    A question saved after m007 with only the legacy ``hint`` field gets that row now, copied
    the way m007 copies it (cost = hint_penalty). The write lock is taken before the check, so
    parallel requests create one row. Does not commit; ``unlock`` commits.
    """
    def first() -> Hint | None:
        return db.session.scalar(select(Hint).where(Hint.question_id == q.id)
                                 .order_by(Hint.position, Hint.id).limit(1))

    found = first()
    if found is not None or not (q.hint or "").strip():
        return found
    db.session.execute(update(QuizQuestion).where(QuizQuestion.id == q.id).values(points=QuizQuestion.points))
    found = first()
    if found is None:
        found = Hint(question_id=q.id, text=q.hint, cost=max(0, int(q.hint_penalty or 0)), position=0)
        db.session.add(found)
        db.session.flush()
    return found


def _existing(ev: Event, user_id: int, hint_id: int) -> HintUnlock | None:
    return db.session.scalar(select(HintUnlock).where(
        HintUnlock.event_id == ev.id, HintUnlock.user_id == user_id, HintUnlock.hint_id == hint_id))


def unlock(ev: Event, user, hint: Hint, ip: str | None = None) -> UnlockResult:
    """Open a hint for the user and charge its cost once. Commits.

    Raises HintError if the hint is not part of this event, its item is locked, or (quiz)
    the user has no open attempt. Event status checks (running / paused) stay in the route.
    """
    item = item_of(hint)
    if not _belongs(ev, hint, item):
        raise HintError("not in event")
    if not access.is_unlocked(ev, user, item):
        raise HintError("locked")

    # Take SQLite's write lock before reading anything we decide on: parallel unlocks of the
    # same or of different hints of this user are serialized, so the cap below is exact.
    db.session.execute(update(Hint).where(Hint.id == hint.id).values(cost=Hint.cost))

    found = _existing(ev, user.id, hint.id)
    if found is not None:
        db.session.rollback()
        return UnlockResult(found, charged=False, cost=0)

    if isinstance(item, QuizQuestion):
        from . import quiz as quiz_svc  # local import: quiz service is only needed for quiz events
        att = quiz_svc.open_attempt(ev, user.id)
        if att is None or not quiz_svc.still_open(att):
            db.session.rollback()
            raise HintError("no open attempt")
        free = False
    else:
        free = db.session.scalar(select(Solve.id).where(
            Solve.event_id == ev.id, Solve.user_id == user.id, Solve.challenge_id == item.id)) is not None

    left = net_points(item.points, hint_cost_total(ev, user.id, item))
    cost = 0 if free else min(max(0, int(hint.cost or 0)), left)

    row = HintUnlock(event_id=ev.id, user_id=user.id, hint_id=hint.id, cost_charged=cost, ip=ip)
    try:
        with db.session.begin_nested():
            db.session.add(row)
    except IntegrityError:  # a parallel request got there first: uq_hint_unlock keeps one charge
        db.session.rollback()
        found = _existing(ev, user.id, hint.id)
        if found is None:
            raise
        return UnlockResult(found, charged=False, cost=0)

    kind = "question" if isinstance(item, QuizQuestion) else "challenge"
    audit("hint.unlock", f"event #{ev.id} {kind} #{item.id} hint #{hint.id} cost {cost}",
          actor=user, ip=ip)
    db.session.commit()
    return UnlockResult(row, charged=True, cost=cost)
