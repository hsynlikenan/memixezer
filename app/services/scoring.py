from datetime import datetime

from sqlalchemy import func, select

from ..extensions import db
from ..models import Event, Setting, Solve, User


def frozen_at() -> datetime | None:
    """Freeze time set by an admin (naive UTC ISO string), or None."""
    raw = Setting.get("scoreboard_frozen_at")
    try:
        return datetime.fromisoformat(raw) if raw else None
    except ValueError:
        return None


def leaderboard(event_id: int | None, limit: int = 100) -> list[dict]:
    """Ranked players for one event. Ties go to whoever reached the score first. Honors the freeze."""
    if event_id is None:
        return []
    score = func.coalesce(func.sum(Solve.points_awarded), 0)
    last = func.max(Solve.solved_at)
    join_on = (Solve.user_id == User.id) & (Solve.event_id == event_id)
    if (cutoff := frozen_at()) is not None:
        join_on = join_on & (Solve.solved_at <= cutoff)
    who = [User.role == "user", User.is_enabled.is_(True)]
    ev = db.session.get(Event, event_id)
    if ev is None or not ev.is_dry_run:
        who.append(User.is_test.is_(False))  # TEST accounts only rank in dry runs
    rows = db.session.execute(
        select(User.id, User.display_name, score, last, func.count(Solve.id))
        .outerjoin(Solve, join_on)
        .where(*who)
        .group_by(User.id)
        .having(func.count(Solve.id) > 0)
        .order_by(score.desc(), last.asc(), User.id)
        .limit(limit)
    ).all()
    return [
        {"rank": i, "user_id": uid, "name": name, "score": int(pts), "solves": n,
         "last_solve": ts.isoformat() if ts else None}
        for i, (uid, name, pts, ts, n) in enumerate(rows, 1)
    ]


def user_score(user_id: int, event_id: int | None) -> int:
    if event_id is None:
        return 0
    return int(db.session.scalar(
        select(func.coalesce(func.sum(Solve.points_awarded), 0))
        .where(Solve.user_id == user_id, Solve.event_id == event_id)
    ))
