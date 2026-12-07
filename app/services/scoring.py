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
    """Ranked players for one event. Ties go to whoever reached the score first. Honors the freeze.

    In a quiz event each player's best submitted attempt is added to their challenge points."""
    if event_id is None:
        return []
    score = func.coalesce(func.sum(Solve.points_awarded), 0)
    last = func.max(Solve.solved_at)
    join_on = (Solve.user_id == User.id) & (Solve.event_id == event_id)
    cutoff = frozen_at()
    if cutoff is not None:
        join_on = join_on & (Solve.solved_at <= cutoff)
    who = [User.role == "user", User.is_enabled.is_(True)]
    ev = db.session.get(Event, event_id)
    if ev is None or not ev.is_dry_run:
        who.append(User.is_test.is_(False))  # TEST accounts only rank in dry runs
    quiz = _quiz_best(event_id, cutoff) if ev is not None and ev.is_quiz else {}
    q = (select(User.id, User.display_name, score, last, func.count(Solve.id))
         .outerjoin(Solve, join_on).where(*who).group_by(User.id))
    if quiz:
        q = q.having((func.count(Solve.id) > 0) | User.id.in_(list(quiz)))
    else:
        q = q.having(func.count(Solve.id) > 0).order_by(score.desc(), last.asc(), User.id).limit(limit)
    rows = []
    for uid, name, pts, ts, n in db.session.execute(q).all():
        pts = int(pts)
        if uid in quiz:
            qpts, qts = quiz[uid]
            pts += qpts
            ts = max(ts, qts) if ts else qts
        rows.append((uid, name, pts, ts, n))
    if quiz:
        rows.sort(key=lambda r: (-r[2], r[3] or datetime.max, r[0]))
        rows = rows[:limit]
    return [
        {"rank": i, "user_id": uid, "name": name, "score": pts, "solves": n,
         "last_solve": ts.isoformat() if ts else None}
        for i, (uid, name, pts, ts, n) in enumerate(rows, 1)
    ]


def _quiz_best(event_id: int, cutoff: datetime | None) -> dict:
    from . import quiz as quiz_svc
    return quiz_svc.best_scores(event_id, until=cutoff)


def user_score(user_id: int, event_id: int | None) -> int:
    if event_id is None:
        return 0
    pts = int(db.session.scalar(
        select(func.coalesce(func.sum(Solve.points_awarded), 0))
        .where(Solve.user_id == user_id, Solve.event_id == event_id)
    ))
    ev = db.session.get(Event, event_id)
    if ev is not None and ev.is_quiz:
        best = _quiz_best(event_id, None).get(user_id)
        if best:
            pts += best[0]
    return pts
