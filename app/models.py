import secrets
from datetime import datetime, timezone

from flask_login import UserMixin
from sqlalchemy import CheckConstraint, UniqueConstraint, text

from .extensions import db, login_manager

CATEGORIES = ("Web", "Crypto", "Forensics", "Linux", "Networking", "Misc")
DIFFICULTIES = ("Easy", "Medium", "Hard", "Insane")
ROLES = ("admin", "user")


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)  # stored as naive UTC


def _in(column: str, values) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


class User(UserMixin, db.Model):
    __tablename__ = "users"
    __table_args__ = (CheckConstraint(_in("role", ROLES), name="ck_users_role"),)

    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(32), unique=True, nullable=False, index=True)
    # Public name on the scoreboard. Players may change it; it resets to default_name
    # on every login and logout, so a temporary nickname never outlives the session.
    display_name = db.Column(db.String(80), nullable=False)
    default_name = db.Column(db.String(80), default=lambda ctx: ctx.get_current_parameters()["display_name"])
    label = db.Column(db.String(80))  # admin-only note, e.g. the player's real name
    password_hash = db.Column(db.String(255), nullable=False)
    role = db.Column(db.String(10), nullable=False, default="user")
    is_enabled = db.Column(db.Boolean, nullable=False, default=True)
    must_change_password = db.Column(db.Boolean, nullable=False, default=True)
    # Rotated on password change/reset/disable; part of the session id, so old sessions die.
    auth_token = db.Column(db.String(32), nullable=False, default=lambda: secrets.token_hex(16))
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    last_login_at = db.Column(db.DateTime)
    last_seen_at = db.Column(db.DateTime)  # throttled; used to expire temporary display names
    # Throwaway accounts for dry runs; one admin action wipes them with all their results.
    is_test = db.Column(db.Boolean, nullable=False, default=False, server_default="0")

    solves = db.relationship("Solve", back_populates="user", cascade="all, delete-orphan")
    submissions = db.relationship("Submission", back_populates="user", cascade="all, delete-orphan")

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"

    @property
    def is_active(self) -> bool:  # Flask-Login: disabled users cannot keep a session
        return self.is_enabled

    def get_id(self) -> str:
        return f"{self.id}:{self.auth_token}"

    def rotate_token(self) -> None:
        self.auth_token = secrets.token_hex(16)

    def reset_display_name(self) -> None:
        if self.default_name:
            self.display_name = self.default_name


@login_manager.user_loader
def load_user(session_id: str):
    try:
        raw_id, token = session_id.split(":", 1)
        user = db.session.get(User, int(raw_id))
    except (ValueError, AttributeError):
        return None
    if user is None or not user.is_enabled or not secrets.compare_digest(user.auth_token, token):
        return None
    return user


class Challenge(db.Model):
    __tablename__ = "challenges"
    __table_args__ = (
        CheckConstraint(_in("category", CATEGORIES), name="ck_challenges_category"),
        CheckConstraint(_in("difficulty", DIFFICULTIES), name="ck_challenges_difficulty"),
        CheckConstraint("points > 0", name="ck_challenges_points"),
    )

    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(120), nullable=False)
    category = db.Column(db.String(20), nullable=False, index=True)
    difficulty = db.Column(db.String(10), nullable=False)
    points = db.Column(db.Integer, nullable=False)
    description = db.Column(db.Text, nullable=False, default="")
    flag_salt = db.Column(db.String(32), nullable=False)
    flag_hash = db.Column(db.String(64), nullable=False)  # never sent to the browser
    file_path = db.Column(db.String(255))  # stored name inside uploads/
    file_name = db.Column(db.String(255))  # original name shown to users
    is_visible = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    hint = db.Column(db.Text)  # optional, shown to players in the challenge modal
    # When set, flags are hashed and compared lower-cased.
    case_insensitive = db.Column(db.Boolean, nullable=False, default=False, server_default="0")
    # Additional accepted answers: JSON list of [salt, hash] pairs (never plaintext).
    extra_flags = db.Column(db.Text, nullable=False, default="[]", server_default="[]")
    # Optional Azerbaijani translations; players on the AZ locale see these when present.
    title_az = db.Column(db.String(120))
    description_az = db.Column(db.Text)

    solves = db.relationship("Solve", back_populates="challenge", cascade="all, delete-orphan")
    submissions = db.relationship("Submission", back_populates="challenge", cascade="all, delete-orphan")

    # -- flags -------------------------------------------------------------------------------
    def _norm(self, flag: str) -> str:
        flag = (flag or "").strip()
        return flag.lower() if self.case_insensitive else flag

    def flag_pairs(self) -> list[tuple[str, str]]:
        import json
        try:
            extra = [tuple(p) for p in json.loads(self.extra_flags or "[]") if len(p) == 2]
        except (ValueError, TypeError):
            extra = []
        return [(self.flag_salt, self.flag_hash), *extra]

    def set_flags(self, primary: str | None, extra: list[str] | None) -> None:
        """Hash and store answers. primary=None keeps the current main flag; extra=None keeps extras."""
        import json
        from .security import hash_flag, new_salt
        if primary:
            self.flag_salt = new_salt()
            self.flag_hash = hash_flag(self._norm(primary), self.flag_salt)
        if extra is not None:
            pairs = []
            for f in extra:
                if f.strip():
                    salt = new_salt()
                    pairs.append([salt, hash_flag(self._norm(f), salt)])
            self.extra_flags = json.dumps(pairs)

    def check_flag(self, submitted: str) -> bool:
        from .security import check_flag
        value = self._norm(submitted)
        if not value:
            return False
        # Check every pair (no early exit) so timing doesn't reveal which answer matched.
        results = [check_flag(value, salt, h) for salt, h in self.flag_pairs()]
        return any(results)

    @property
    def extra_flag_count(self) -> int:
        return len(self.flag_pairs()) - 1

    def localized(self, lang: str) -> tuple[str, str]:
        if lang == "az":
            return (self.title_az or self.title, self.description_az or self.description)
        return self.title, self.description


EVENT_STATUSES = ("draft", "active", "ended")

event_challenges = db.Table(
    "event_challenges",
    db.Column("event_id", db.Integer, db.ForeignKey("events.id", ondelete="CASCADE"), primary_key=True),
    db.Column("challenge_id", db.Integer, db.ForeignKey("challenges.id", ondelete="CASCADE"), primary_key=True),
)


class Event(db.Model):
    """A competition window. Points and the scoreboard are per event; at most one is active."""
    __tablename__ = "events"
    __table_args__ = (
        CheckConstraint(_in("status", EVENT_STATUSES), name="ck_events_status"),
        # The database itself guarantees a single active event.
        db.Index("uq_events_one_active", "status", unique=True,
                 sqlite_where=text("status = 'active'"), postgresql_where=text("status = 'active'")),
    )

    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(120), nullable=False)
    description = db.Column(db.Text, nullable=False, default="")
    status = db.Column(db.String(10), nullable=False, default="draft")
    starts_at = db.Column(db.DateTime)  # scheduled auto-start (naive UTC)
    ends_at = db.Column(db.DateTime)    # scheduled auto-end; drives the countdown banner
    started_at = db.Column(db.DateTime)
    ended_at = db.Column(db.DateTime)
    is_dry_run = db.Column(db.Boolean, nullable=False, default=False)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)

    challenges = db.relationship("Challenge", secondary=event_challenges, order_by="Challenge.id")

    @property
    def is_active(self) -> bool:
        return self.status == "active"


class Solve(db.Model):
    """One row per (event, user, challenge). Points are awarded only by existence of this row."""
    __tablename__ = "solves"
    __table_args__ = (UniqueConstraint("event_id", "user_id", "challenge_id", name="uq_solve_event_user_challenge"),)

    id = db.Column(db.Integer, primary_key=True)
    event_id = db.Column(db.Integer, db.ForeignKey("events.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    challenge_id = db.Column(db.Integer, db.ForeignKey("challenges.id", ondelete="CASCADE"), nullable=False, index=True)
    points_awarded = db.Column(db.Integer, nullable=False)  # snapshot at solve time
    solved_at = db.Column(db.DateTime, nullable=False, default=utcnow, index=True)

    user = db.relationship("User", back_populates="solves")
    challenge = db.relationship("Challenge", back_populates="solves")


class Submission(db.Model):
    """Every flag attempt. The submitted text is stored (truncated) for auditing."""
    __tablename__ = "submissions"

    id = db.Column(db.Integer, primary_key=True)
    event_id = db.Column(db.Integer, db.ForeignKey("events.id", ondelete="CASCADE"), index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    challenge_id = db.Column(db.Integer, db.ForeignKey("challenges.id", ondelete="CASCADE"), nullable=False, index=True)
    submitted = db.Column(db.String(200), nullable=False)
    is_correct = db.Column(db.Boolean, nullable=False, default=False)
    ip = db.Column(db.String(64))
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow, index=True)

    user = db.relationship("User", back_populates="submissions")
    challenge = db.relationship("Challenge", back_populates="submissions")


class Setting(db.Model):
    __tablename__ = "settings"

    key = db.Column(db.String(50), primary_key=True)
    value = db.Column(db.String(255), nullable=False)

    DEFAULTS = {"scoreboard_visible": "1", "scoreboard_frozen_at": ""}

    @classmethod
    def get(cls, key: str) -> str:
        row = db.session.get(cls, key)
        return row.value if row else cls.DEFAULTS.get(key, "")

    @classmethod
    def set(cls, key: str, value: str) -> None:
        row = db.session.get(cls, key)
        if row:
            row.value = value
        else:
            db.session.add(cls(key=key, value=value))

    @classmethod
    def get_bool(cls, key: str) -> bool:
        return cls.get(key) == "1"


class AuditLog(db.Model):
    """Admin actions and security-relevant events."""
    __tablename__ = "audit_log"

    id = db.Column(db.Integer, primary_key=True)
    actor_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))
    action = db.Column(db.String(60), nullable=False, index=True)
    detail = db.Column(db.String(500), default="")
    ip = db.Column(db.String(64))
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow, index=True)

    actor = db.relationship("User")


def audit(action: str, detail: str = "", actor=None, ip: str | None = None) -> None:
    """Queue an audit row on the session; the caller commits."""
    db.session.add(AuditLog(actor_id=getattr(actor, "id", None), action=action, detail=detail[:500], ip=ip))


class Announcement(db.Model):
    """Admin-editable news item shown on the home page (newest active three)."""
    __tablename__ = "announcements"

    id = db.Column(db.Integer, primary_key=True)
    tag = db.Column(db.String(40), nullable=False, default="News")
    title = db.Column(db.String(160), nullable=False)
    title_az = db.Column(db.String(160))
    summary = db.Column(db.String(500), nullable=False, default="")
    summary_az = db.Column(db.String(500))
    published_on = db.Column(db.Date, nullable=False, default=lambda: utcnow().date())
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
