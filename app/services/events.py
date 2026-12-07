"""Event lifecycle: at most one active event; scheduled start/end is applied lazily by tick()."""
from datetime import datetime, timedelta, timezone, tzinfo

from flask import current_app

from sqlalchemy import delete, select

from ..extensions import db
from ..i18n import N_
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


def _close_quiz(ev: Event) -> None:
    """A quiz that ends submits its open attempts, so answers saved so far are graded and counted."""
    if ev.is_quiz:
        from . import quiz as quiz_svc  # local import: quiz service is optional for plain CTF events
        n = quiz_svc.submit_open(ev)
        if n:
            audit("quiz.auto_submit", f"#{ev.id} {n} attempt(s)")


def _end_active(now: datetime, except_id: int | None = None) -> None:
    ev = active_event()
    if ev is not None and ev.id != except_id:
        if ev.paused_at is not None:
            ev.paused_seconds = (ev.paused_seconds or 0) + max(0, int((now - ev.paused_at).total_seconds()))
            ev.paused_at = None
        ev.status, ev.ended_at = "ended", now
        db.session.flush()  # the one-active unique index must see this before the next start
        _close_quiz(ev)


def start(ev: Event, now: datetime | None = None) -> None:
    now = now or utcnow()
    _end_active(now, except_id=ev.id)
    if ev.ends_at is not None and ev.ends_at <= now:
        ev.ends_at = None  # restarting after the scheduled end: drop the stale end time
    if ev.ends_at is None and ev.duration_minutes:
        ev.ends_at = now + timedelta(minutes=ev.duration_minutes)
    ev.status = "active"
    ev.started_at = ev.started_at or now
    ev.ended_at = None
    ev.paused_at = None
    db.session.flush()


def stop(ev: Event, now: datetime | None = None) -> None:
    if ev.status == "active":
        now = now or utcnow()
        if ev.paused_at is not None:
            ev.paused_seconds = (ev.paused_seconds or 0) + max(0, int((now - ev.paused_at).total_seconds()))
            ev.paused_at = None
        ev.status, ev.ended_at = "ended", now
        db.session.flush()
        _close_quiz(ev)


def pause(ev: Event, now: datetime | None = None) -> bool:
    """Freeze a running event: submissions are refused and the clock stops."""
    if not ev.is_running:
        return False
    ev.paused_at = now or utcnow()
    db.session.flush()
    return True


def resume(ev: Event, now: datetime | None = None) -> bool:
    """Continue a paused event; the paused time is added to the end so no playing time is lost."""
    if not ev.is_paused:
        return False
    now = now or utcnow()
    gap = max(timedelta(0), now - ev.paused_at)
    if ev.ends_at is not None:
        ev.ends_at = ev.ends_at + gap
    ev.paused_seconds = (ev.paused_seconds or 0) + int(gap.total_seconds())
    ev.paused_at = None
    db.session.flush()
    return True


MAX_ADJUST_MINUTES = 7 * 24 * 60


def adjust_time(ev: Event, minutes: int, now: datetime | None = None) -> datetime | None:
    """Add (or with a negative value, subtract) minutes from the event's end.

    Active event without an end: the end becomes now (or the pause start) + minutes.
    Not started: changes the planned end, or the duration when only a duration is set.
    The new end is never earlier than now for an active event (so subtracting a lot ends it
    at the next tick). Returns the new ends_at.
    """
    now = now or utcnow()
    delta = timedelta(minutes=minutes)
    if ev.status == "ended":
        raise ValueError("finished")
    if ev.status == "draft" and ev.ends_at is None:
        if ev.duration_minutes:
            ev.duration_minutes = max(1, ev.duration_minutes + minutes)
            db.session.flush()
            return None
        base = ev.starts_at or now
        ev.ends_at = base + max(delta, timedelta(minutes=1))
    else:
        base = ev.ends_at or (ev.paused_at or now)
        new = base + delta
        if ev.status == "active":
            floor = ev.paused_at or now
            new = max(new, floor)
        elif ev.starts_at is not None:
            new = max(new, ev.starts_at + timedelta(minutes=1))
        ev.ends_at = new
    db.session.flush()
    return ev.ends_at


def remaining_seconds(ev: Event, now: datetime | None = None) -> int | None:
    """ADMIN ONLY. Seconds of playing time left (frozen while paused); None without an end."""
    if ev.status != "active" or ev.ends_at is None:
        return None
    ref = ev.paused_at or now or utcnow()
    return max(0, int((ev.ends_at - ref).total_seconds()))


def planned_end(ev: Event) -> datetime | None:
    """ADMIN ONLY. The end time if known (ends_at, else starts_at + duration)."""
    if ev.ends_at is not None:
        return ev.ends_at
    if ev.duration_minutes and ev.starts_at is not None:
        return ev.starts_at + timedelta(minutes=ev.duration_minutes)
    return None


def ending_soon(ev: Event | None, lang: str = "en", now: datetime | None = None) -> str | None:
    """The admin's "ending soon" text when the warning window is reached, else None.

    Only the message leaves the server; never the time.
    """
    if ev is None or not ev.is_running or not ev.ending_soon_enabled or ev.ends_at is None:
        return None
    mins = ev.ending_soon_minutes or 5
    now = now or utcnow()
    if not (now < ev.ends_at <= now + timedelta(minutes=mins)):
        return None
    text_az = (ev.ending_soon_message_az or "").strip()
    text_en = (ev.ending_soon_message or "").strip()
    if lang == "az" and text_az:
        return text_az
    if text_en:
        return text_en
    from ..i18n import t
    return t("The event is ending soon")


FINISHED_BANNER_FOR = timedelta(hours=12)
PUBLIC_STATUS_LABELS = {"not_started": N_("Not started"), "running": N_("Running"), "finished": N_("Finished")}


def banner_event(now: datetime | None = None) -> Event | None:
    """The event competitors are told about: the running one, else the next scheduled real
    event, else one that finished recently. Dry runs are never announced."""
    now = now or utcnow()
    ev = active_event()
    if ev is not None:
        return None if ev.is_dry_run else ev
    nxt = db.session.scalar(
        select(Event).where(Event.status == "draft", Event.is_dry_run.is_(False),
                            Event.starts_at.is_not(None), Event.starts_at > now)
        .order_by(Event.starts_at.asc(), Event.id.asc()))
    if nxt is not None:
        return nxt
    last = db.session.scalar(
        select(Event).where(Event.status == "ended", Event.is_dry_run.is_(False))
        .order_by(Event.ended_at.desc().nulls_last(), Event.id.desc()))
    if last is not None and last.ended_at is not None and now - last.ended_at <= FINISHED_BANNER_FOR:
        return last
    return None


def public_state(lang: str = "en") -> dict:
    """Everything a competitor may learn about the event: title, status and the optional
    "ending soon" text. Deliberately no start, end, remaining or pause times."""
    from ..i18n import t
    ev = banner_event()
    if ev is None:
        return {"status": None, "title": None, "label": None, "message": None}
    status = ev.public_status
    return {"status": status, "title": ev.title,
            "label": t(PUBLIC_STATUS_LABELS[status]), "message": ending_soon(ev, lang)}


# --- timezone (Asia/Baku by default) -----------------------------------------------------
_FALLBACK = {"Asia/Baku": timezone(timedelta(hours=4), "Asia/Baku")}  # Baku has no DST since 2016


def tz() -> tzinfo:
    name = current_app.config.get("TIMEZONE", "Asia/Baku")
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name)
    except Exception:  # no tzdata (Windows) or unknown name
        return _FALLBACK.get(name, timezone(timedelta(hours=4), name))


def to_local(dt: datetime | None) -> datetime | None:
    """Naive UTC (DB) -> naive local wall time for admin forms/display."""
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc).astimezone(tz()).replace(tzinfo=None)


def from_local(dt: datetime | None) -> datetime | None:
    """Naive local wall time (admin form) -> naive UTC for the DB."""
    if dt is None:
        return None
    return dt.replace(tzinfo=tz()).astimezone(timezone.utc).replace(tzinfo=None)


def duplicate(ev: Event) -> Event:
    copy = Event(title=f"{ev.title} (copy)"[:120], description=ev.description, status="draft",
                 is_dry_run=ev.is_dry_run, duration_minutes=ev.duration_minutes,
                 ending_soon_enabled=ev.ending_soon_enabled, ending_soon_minutes=ev.ending_soon_minutes,
                 ending_soon_message=ev.ending_soon_message, ending_soon_message_az=ev.ending_soon_message_az,
                 scoreboard_visible=ev.scoreboard_visible, kind=ev.kind, quiz_one_by_one=ev.quiz_one_by_one,
                 quiz_attempts=ev.quiz_attempts)
    copy.challenges = list(ev.challenges)
    db.session.add(copy)
    db.session.flush()
    from . import quiz as quiz_svc
    for q in ev.questions:
        db.session.add(quiz_svc.copy_question(q, event_id=copy.id))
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
    if ev is not None and ev.paused_at is None and ev.ends_at is not None and ev.ends_at <= now:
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
