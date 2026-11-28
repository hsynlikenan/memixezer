"""Event lifecycle: at most one active event; scheduled start/end is applied lazily by tick()."""
from datetime import datetime, timedelta

from sqlalchemy import delete, select

from ..extensions import db
from ..models import Event, Solve, Submission, audit, utcnow

TICK_INTERVAL = timedelta(seconds=5)
_last_tick: datetime | None = None  # module-global throttle; tests reset it


def active_event() -> Event | None:
    return db.session.scalar(select(Event).where(Event.status == "active"))


def current_or_last() -> Event | None:
    """The active event, else the most recently ended real (non dry-run) event."""
    ev = active_event()
    if ev is not None:
        return ev
    return db.session.scalar(
        select(Event).where(Event.status == "ended", Event.is_dry_run.is_(False))
        .order_by(Event.ended_at.desc().nulls_last(), Event.id.desc()))


def for_scoreboard(requested_id: int | None, is_admin: bool) -> Event | None:
    """The event a scoreboard should show: ?event=<id> for a started event, else current_or_last().

    Raises LookupError for drafts, unknown ids, and (to non-admins) dry-run events.
    """
    if requested_id is None:
        return current_or_last()
    ev = db.session.get(Event, requested_id)
    if ev is None or ev.status == "draft" or (ev.is_dry_run and not is_admin):
        raise LookupError(requested_id)
    return ev


def _end_active(now: datetime, except_id: int | None = None) -> None:
    ev = active_event()
    if ev is not None and ev.id != except_id:
        ev.status, ev.ended_at = "ended", now
        db.session.flush()  # the one-active unique index must see this before the next start


def start(ev: Event, now: datetime | None = None) -> None:
    now = now or utcnow()
    _end_active(now, except_id=ev.id)
    if ev.ends_at is not None and ev.ends_at <= now:
        ev.ends_at = None  # restarting after the scheduled end: drop the stale end time
    ev.status = "active"
    ev.started_at = ev.started_at or now
    ev.ended_at = None
    db.session.flush()


def stop(ev: Event, now: datetime | None = None) -> None:
    if ev.status == "active":
        ev.status, ev.ended_at = "ended", now or utcnow()
        db.session.flush()


def duplicate(ev: Event) -> Event:
    copy = Event(title=f"{ev.title} (copy)"[:120], description=ev.description, status="draft",
                 is_dry_run=ev.is_dry_run)
    copy.challenges = list(ev.challenges)
    db.session.add(copy)
    db.session.flush()
    return copy


def reset(ev: Event) -> tuple[int, int]:
    """Delete this event's solves and submissions. Returns (solves, submissions) removed."""
    s = db.session.execute(delete(Solve).where(Solve.event_id == ev.id)).rowcount
    sub = db.session.execute(delete(Submission).where(Submission.event_id == ev.id)).rowcount
    return s, sub


def tick(force: bool = False) -> list[str]:
    """Apply due schedules. Cheap and throttled; called before requests."""
    global _last_tick
    now = utcnow()
    if not force and _last_tick is not None and now - _last_tick < TICK_INTERVAL:
        return []
    _last_tick = now
    changes = []
    ev = active_event()
    if ev is not None and ev.ends_at is not None and ev.ends_at <= now:
        stop(ev, ev.ends_at)
        audit("event.auto_end", f"#{ev.id} {ev.title}")
        changes.append(f"ended #{ev.id}")
    due = db.session.scalars(
        select(Event).where(Event.status == "draft", Event.starts_at.is_not(None), Event.starts_at <= now)
        .order_by(Event.starts_at.desc(), Event.id.desc())).all()
    due = [e for e in due if e.ends_at is None or e.ends_at > now]
    if due:
        winner, missed = due[0], due[1:]
        start(winner, now)
        audit("event.auto_start", f"#{winner.id} {winner.title}")
        changes.append(f"started #{winner.id}")
        for e in missed:  # overlapping schedules: the latest start wins, others lose their slot
            e.starts_at = None
            audit("event.schedule_skipped", f"#{e.id} {e.title}")
    if changes:
        db.session.commit()
    return changes
