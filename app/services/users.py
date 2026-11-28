"""Bulk account creation and credential CSV export."""
import csv
import io
import re
from datetime import datetime, timedelta

from sqlalchemy import delete, or_, update
from sqlalchemy.exc import IntegrityError

from ..extensions import db
from ..migrations import USER_NUMBER_KEY
from ..models import AuditLog, Setting, Solve, Submission, User, audit, utcnow
from ..security import csv_safe, generate_password, hash_password

USER_NUM_RE = re.compile(r"user(\d+)")

MAX_BULK_USERS = 50
PASSWORD_LENGTH = 16
CSV_HEADER = ("display_name", "username", "password")


def parse_names(raw: str) -> list[str]:
    """One display name per line; blank lines dropped, whitespace collapsed."""
    names = []
    for line in (raw or "").splitlines():
        name = " ".join(line.split())
        if name:
            names.append(name)
    return names


def _next_numbers(count: int) -> list[str]:
    """Reserve `count` fresh userN names. Numbers only ever go up, so a deleted
    account's name is never handed out again."""
    taken = set()
    for row in db.session.query(User.username, User.display_name, User.default_name).all():
        taken.update((v or "").lower() for v in row)
    nums = [int(m.group(1)) for n in taken if (m := USER_NUM_RE.fullmatch(n))]
    try:
        counter = int(Setting.get(USER_NUMBER_KEY) or 1)
    except ValueError:
        counter = 1
    n = max(counter, max(nums, default=0) + 1)
    out = []
    while len(out) < count:
        name = f"user{n}"
        if name not in taken:
            out.append(name)
        n += 1
    Setting.set(USER_NUMBER_KEY, str(n))
    return out


def create_users(names: list[str], length: int = PASSWORD_LENGTH) -> list[dict]:
    """Stage one user per entry in the session (caller commits). Returns plaintext credentials.

    Login usernames are sequential (user1, user2, ...). The entered name is kept as an
    admin-only label and shown in the credentials sheet so handouts can be matched to people.
    """
    rows = []
    for label, username in zip(names, _next_numbers(len(names))):
        password = generate_password(length)
        db.session.add(User(username=username, display_name=username, default_name=username,
                            label=label or None, password_hash=hash_password(password),
                            role="user", must_change_password=True))
        rows.append({"display_name": label or username, "username": username, "password": password})
    return rows


def bulk_create_users(names: list[str], actor=None, ip: str | None = None) -> list[dict]:
    """Create one user per name (max MAX_BULK_USERS) in a single transaction.

    Returns [{"display_name", "username", "password"}]. The plaintext passwords exist
    only in this return value; only argon2 hashes are stored. All-or-nothing.
    """
    if not names:
        raise ValueError("No names given.")
    if len(names) > MAX_BULK_USERS:
        raise ValueError(f"At most {MAX_BULK_USERS} accounts can be created at once.")
    if any(len(n) > 80 for n in names):
        raise ValueError("Display names must be at most 80 characters.")

    try:
        created = create_users(names, PASSWORD_LENGTH)
        audit("users.bulk_create", f"count={len(created)}", actor=actor, ip=ip)
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    return created


TEST_NAME_RE = re.compile(r"test-(\d+)")
MAX_TEST_USERS = 20


def create_test_users(count: int, actor=None, ip: str | None = None) -> list[dict]:
    """Create `count` throwaway accounts (test-1, test-2, ...) for dry runs.

    They are flagged ``is_test``: hidden from real events' scoreboards and player counts,
    and removable in one go with wipe_test_users(). No forced password change, so they
    can be used straight away.
    """
    if not 1 <= count <= MAX_TEST_USERS:
        raise ValueError(f"Create between 1 and {MAX_TEST_USERS} test accounts.")
    taken = {u.lower() for u in db.session.scalars(db.select(User.username)).all()}
    n = max((int(m.group(1)) for u in taken if (m := TEST_NAME_RE.fullmatch(u))), default=0) + 1
    rows = []
    try:
        while len(rows) < count:
            name = f"test-{n}"
            n += 1
            if name in taken:
                continue
            password = generate_password(PASSWORD_LENGTH)
            db.session.add(User(username=name, display_name=name, default_name=name, label="TEST",
                                password_hash=hash_password(password), role="user",
                                must_change_password=False, is_test=True))
            rows.append({"display_name": name, "username": name, "password": password})
        audit("users.test_create", f"count={len(rows)}", actor=actor, ip=ip)
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    return rows


def wipe_test_users(actor=None, ip: str | None = None) -> int:
    """Delete every is_test account with its solves and submissions. Returns the count."""
    ids = list(db.session.scalars(db.select(User.id).where(User.is_test.is_(True))).all())
    if not ids:
        return 0
    try:
        db.session.execute(delete(Solve).where(Solve.user_id.in_(ids)))
        db.session.execute(delete(Submission).where(Submission.user_id.in_(ids)))
        db.session.execute(update(AuditLog).where(AuditLog.actor_id.in_(ids)).values(actor_id=None))
        db.session.execute(delete(User).where(User.id.in_(ids)))
        audit("users.test_wipe", f"count={len(ids)}", actor=actor, ip=ip)
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    db.session.expire_all()
    return len(ids)


_last_sweep: datetime | None = None


def touch_presence(user, idle_timeout: timedelta, interval: timedelta = timedelta(seconds=60)) -> None:
    """Record activity and expire temporary display names of idle accounts.

    A nickname lives only as long as the session: once an account has been idle for longer
    than the session lifetime, its display name falls back to the default userN name.
    Both writes are throttled so normal requests do not touch the database.
    """
    global _last_sweep
    now = utcnow()
    changed = False
    if _last_sweep is None or now - _last_sweep >= interval:
        _last_sweep = now
        res = db.session.execute(
            update(User)
            .where(User.default_name.is_not(None), User.display_name != User.default_name,
                   or_(User.last_seen_at.is_(None), User.last_seen_at < now - idle_timeout))
            .values(display_name=User.default_name)
            .execution_options(synchronize_session=False))
        changed = bool(res.rowcount)
        if changed and getattr(user, "is_authenticated", False):
            db.session.refresh(user)
    if getattr(user, "is_authenticated", False) and (
            user.last_seen_at is None or now - user.last_seen_at >= interval):
        user.last_seen_at = now
        changed = True
    if changed:
        try:
            db.session.commit()
        except IntegrityError:
            db.session.rollback()


def credentials_csv(rows: list[dict]) -> str:
    """CSV text of freshly created credentials, with formula-injection protection."""
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(CSV_HEADER)
    for r in rows:
        writer.writerow([csv_safe(r["display_name"]), csv_safe(r["username"]), csv_safe(r["password"])])
    return buf.getvalue()
