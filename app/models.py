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
    # "any": one correct flag solves it. "all": every flag must be found (progress n/m).
    flag_mode = db.Column(db.String(8), nullable=False, default="any", server_default="any")
    # "flag": flag box only; "manual": answer + files reviewed by an admin; "both": either.
    answer_type = db.Column(db.String(8), nullable=False, default="flag", server_default="flag")

    solves = db.relationship("Solve", back_populates="challenge", cascade="all, delete-orphan")
    submissions = db.relationship("Submission", back_populates="challenge", cascade="all, delete-orphan")
    files = db.relationship("ChallengeFile", back_populates="challenge", cascade="all, delete-orphan",
                            order_by="ChallengeFile.id")
    hints = db.relationship("Hint", cascade="all, delete-orphan", order_by="(Hint.position, Hint.id)",
                            primaryjoin="Challenge.id == Hint.challenge_id")

    @property
    def accepts_flags(self) -> bool:
        return self.answer_type in ("flag", "both")

    @property
    def accepts_answers(self) -> bool:
        return self.answer_type in ("manual", "both")

    @property
    def flag_count(self) -> int:
        return len(self.flag_pairs())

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
        return self.match_flag(submitted) is not None

    def match_flag(self, submitted: str) -> int | None:
        """Index of the matching flag (0 = primary), or None."""
        from .security import check_flag
        value = self._norm(submitted)
        if not value:
            return None
        # Check every pair (no early exit) so timing doesn't reveal which answer matched.
        results = [check_flag(value, salt, h) for salt, h in self.flag_pairs()]
        return next((i for i, ok in enumerate(results) if ok), None)

    def set_flag_list(self, flags: list[str]) -> None:
        """Replace all flags: the first becomes the primary, the rest extras."""
        flags = [f for f in flags if f and f.strip()]
        if not flags:
            raise ValueError("At least one flag is required.")
        self.set_flags(flags[0], flags[1:])

    def remove_flag(self, index: int) -> None:
        import json
        pairs = self.flag_pairs()
        if len(pairs) <= 1 or not 0 <= index < len(pairs):
            raise ValueError("A challenge needs at least one flag.")
        del pairs[index]
        self.flag_salt, self.flag_hash = pairs[0]
        self.extra_flags = json.dumps([list(p) for p in pairs[1:]])

    def replace_flag(self, index: int, value: str) -> None:
        import json
        from .security import hash_flag, new_salt
        pairs = self.flag_pairs()
        if not value.strip() or not 0 <= index < len(pairs):
            raise ValueError("Invalid flag.")
        salt = new_salt()
        pairs[index] = (salt, hash_flag(self._norm(value), salt))
        self.flag_salt, self.flag_hash = pairs[0]
        self.extra_flags = json.dumps([list(p) for p in pairs[1:]])

    def add_flag(self, value: str) -> None:
        import json
        from .security import hash_flag, new_salt
        if not value.strip():
            raise ValueError("Invalid flag.")
        pairs = [list(p) for p in self.flag_pairs()[1:]]
        salt = new_salt()
        pairs.append([salt, hash_flag(self._norm(value), salt)])
        self.extra_flags = json.dumps(pairs)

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
    # Order of the challenge inside the event (sequential mode); 0 = unordered, ties by id.
    db.Column("position", db.Integer, nullable=False, default=0, server_default="0"),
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
    ends_at = db.Column(db.DateTime)    # scheduled auto-end; admin-only; never sent to competitors
    started_at = db.Column(db.DateTime)
    ended_at = db.Column(db.DateTime)
    is_dry_run = db.Column(db.Boolean, nullable=False, default=False)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    # Pause: status stays "active" (the DB allows one active event); paused_at marks the pause.
    # When resumed, the pause length is added to ends_at so no playing time is lost.
    paused_at = db.Column(db.DateTime)
    paused_seconds = db.Column(db.Integer, nullable=False, default=0, server_default="0")
    duration_minutes = db.Column(db.Integer)  # alternative to ends_at: end = start + duration
    ending_soon_enabled = db.Column(db.Boolean, nullable=False, default=False, server_default="0")
    ending_soon_minutes = db.Column(db.Integer)
    ending_soon_message = db.Column(db.Text)
    ending_soon_message_az = db.Column(db.Text)
    scoreboard_visible = db.Column(db.Boolean, nullable=False, default=True, server_default="1")
    kind = db.Column(db.String(8), nullable=False, default="ctf", server_default="ctf")  # ctf | quiz
    quiz_one_by_one = db.Column(db.Boolean, nullable=False, default=False, server_default="0")
    quiz_attempts = db.Column(db.Integer, nullable=False, default=1, server_default="1")
    # Sequential ("Bandit") mode: item N+1 stays locked until item N is solved.
    sequential_mode = db.Column(db.Boolean, nullable=False, default=False, server_default="0")

    challenges = db.relationship("Challenge", secondary=event_challenges, order_by="Challenge.id")
    questions = db.relationship("QuizQuestion", back_populates="event", cascade="all, delete-orphan",
                                order_by="(QuizQuestion.position, QuizQuestion.id)")

    @property
    def is_active(self) -> bool:
        return self.status == "active"

    @property
    def is_paused(self) -> bool:
        return self.status == "active" and self.paused_at is not None

    @property
    def is_running(self) -> bool:
        return self.status == "active" and self.paused_at is None

    @property
    def is_quiz(self) -> bool:
        return self.kind == "quiz"

    @property
    def admin_status(self) -> str:
        """scheduled | running | paused | finished (admin vocabulary)."""
        if self.status == "ended":
            return "finished"
        if self.status == "active":
            return "paused" if self.paused_at else "running"
        return "scheduled"

    @property
    def public_status(self) -> str:
        """What competitors may know: not_started | running | finished. Paused shows as running
        (submissions are refused with a message); times are never exposed."""
        if self.status == "ended":
            return "finished"
        if self.status == "active":
            return "running"
        return "not_started"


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


class ChallengeFile(db.Model):
    """An attachment of a challenge. stored_name is random; original_name is for display only."""
    __tablename__ = "challenge_files"

    id = db.Column(db.Integer, primary_key=True)
    challenge_id = db.Column(db.Integer, db.ForeignKey("challenges.id", ondelete="CASCADE"), nullable=False, index=True)
    stored_name = db.Column(db.String(64), nullable=False, unique=True)
    original_name = db.Column(db.String(255), nullable=False)
    size = db.Column(db.Integer, nullable=False, default=0)
    sha256 = db.Column(db.String(64), nullable=False, default="")
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)

    challenge = db.relationship("Challenge", back_populates="files")


class FlagProgress(db.Model):
    """Flags found so far in a flag_mode='all' challenge. Stores only the flag index."""
    __tablename__ = "flag_progress"
    __table_args__ = (UniqueConstraint("event_id", "user_id", "challenge_id", "flag_index",
                                       name="uq_flag_progress"),)

    id = db.Column(db.Integer, primary_key=True)
    event_id = db.Column(db.Integer, db.ForeignKey("events.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    challenge_id = db.Column(db.Integer, db.ForeignKey("challenges.id", ondelete="CASCADE"), nullable=False, index=True)
    flag_index = db.Column(db.Integer, nullable=False)
    found_at = db.Column(db.DateTime, nullable=False, default=utcnow)


ANSWER_STATUSES = ("pending", "approved", "rejected")


class AnswerSubmission(db.Model):
    """A manually reviewed answer (write-up and/or files) to a challenge."""
    __tablename__ = "answer_submissions"

    id = db.Column(db.Integer, primary_key=True)
    event_id = db.Column(db.Integer, db.ForeignKey("events.id", ondelete="CASCADE"), index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    challenge_id = db.Column(db.Integer, db.ForeignKey("challenges.id", ondelete="CASCADE"), nullable=False, index=True)
    writeup = db.Column(db.Text, nullable=False, default="")
    status = db.Column(db.String(10), nullable=False, default="pending", index=True)
    points = db.Column(db.Integer)
    comment = db.Column(db.Text)
    reviewer_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow, index=True)
    reviewed_at = db.Column(db.DateTime)

    user = db.relationship("User", foreign_keys=[user_id])
    reviewer = db.relationship("User", foreign_keys=[reviewer_id])
    challenge = db.relationship("Challenge")
    event = db.relationship("Event")
    files = db.relationship("AnswerFile", back_populates="submission", cascade="all, delete-orphan",
                            order_by="AnswerFile.id")


class AnswerFile(db.Model):
    __tablename__ = "answer_files"

    id = db.Column(db.Integer, primary_key=True)
    submission_id = db.Column(db.Integer, db.ForeignKey("answer_submissions.id", ondelete="CASCADE"),
                              nullable=False, index=True)
    stored_name = db.Column(db.String(64), nullable=False, unique=True)
    original_name = db.Column(db.String(255), nullable=False)
    ext = db.Column(db.String(10), nullable=False, default="")
    size = db.Column(db.Integer, nullable=False, default=0)
    sha256 = db.Column(db.String(64), nullable=False, default="")

    submission = db.relationship("AnswerSubmission", back_populates="files")


QUESTION_TYPES = ("short", "single", "multi", "long", "file")


class QuizQuestion(db.Model):
    """A question of a quiz event. Accepted answers are stored in plain text but only
    server-side (the admin needs to see them in the builder); they are never sent to competitors."""
    __tablename__ = "quiz_questions"

    id = db.Column(db.Integer, primary_key=True)
    event_id = db.Column(db.Integer, db.ForeignKey("events.id", ondelete="CASCADE"), nullable=False, index=True)
    position = db.Column(db.Integer, nullable=False, default=0)
    qtype = db.Column(db.String(8), nullable=False, default="short")
    text = db.Column(db.Text, nullable=False, default="")
    text_az = db.Column(db.Text)
    options = db.Column(db.Text, nullable=False, default="[]")  # JSON list of option strings
    correct = db.Column(db.Text, nullable=False, default="[]")  # JSON: accepted answers / option indexes
    points = db.Column(db.Integer, nullable=False, default=1)
    negative_points = db.Column(db.Integer, nullable=False, default=0)  # deducted when wrong (auto types)
    hint = db.Column(db.Text)
    hint_penalty = db.Column(db.Integer, nullable=False, default=0)
    case_sensitive = db.Column(db.Boolean, nullable=False, default=False)

    event = db.relationship("Event", back_populates="questions")
    hints = db.relationship("Hint", cascade="all, delete-orphan", order_by="(Hint.position, Hint.id)",
                            primaryjoin="QuizQuestion.id == Hint.question_id")
    files = db.relationship("QuestionFile", back_populates="question", cascade="all, delete-orphan",
                            order_by="QuestionFile.id")

    @property
    def auto_graded(self) -> bool:
        return self.qtype in ("short", "single", "multi")

    def option_list(self) -> list[str]:
        import json
        try:
            return [str(o) for o in json.loads(self.options or "[]")]
        except (ValueError, TypeError):
            return []

    def correct_list(self) -> list:
        import json
        try:
            v = json.loads(self.correct or "[]")
            return v if isinstance(v, list) else []
        except (ValueError, TypeError):
            return []

    def grade(self, value) -> bool:
        """value: str for short, list[int] for single/multi."""
        correct = self.correct_list()
        if self.qtype == "short":
            v = (value or "").strip()
            if not self.case_sensitive:
                return v.lower() in {str(c).strip().lower() for c in correct}
            return v in {str(c).strip() for c in correct}
        if self.qtype in ("single", "multi"):
            try:
                got = {int(x) for x in (value or [])}
            except (TypeError, ValueError):
                return False
            return got == {int(c) for c in correct} and bool(got)
        return False


class QuizAttempt(db.Model):
    __tablename__ = "quiz_attempts"

    id = db.Column(db.Integer, primary_key=True)
    event_id = db.Column(db.Integer, db.ForeignKey("events.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    number = db.Column(db.Integer, nullable=False, default=1)
    started_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    submitted_at = db.Column(db.DateTime)
    score = db.Column(db.Integer)  # auto part + graded manual part; recomputed on grading

    user = db.relationship("User")
    event = db.relationship("Event")
    answers = db.relationship("QuizAnswer", back_populates="attempt", cascade="all, delete-orphan")

    __table_args__ = (UniqueConstraint("event_id", "user_id", "number", name="uq_quiz_attempt"),)


class QuizAnswer(db.Model):
    __tablename__ = "quiz_answers"
    __table_args__ = (UniqueConstraint("attempt_id", "question_id", name="uq_quiz_answer"),)

    id = db.Column(db.Integer, primary_key=True)
    attempt_id = db.Column(db.Integer, db.ForeignKey("quiz_attempts.id", ondelete="CASCADE"), nullable=False, index=True)
    question_id = db.Column(db.Integer, db.ForeignKey("quiz_questions.id", ondelete="CASCADE"), nullable=False, index=True)
    value = db.Column(db.Text, nullable=False, default="")  # text, or JSON list of option indexes
    stored_name = db.Column(db.String(64))
    original_name = db.Column(db.String(255))
    hint_used = db.Column(db.Boolean, nullable=False, default=False)
    is_correct = db.Column(db.Boolean)  # None = needs manual grading
    points = db.Column(db.Integer)      # awarded (may be negative)
    comment = db.Column(db.Text)

    attempt = db.relationship("QuizAttempt", back_populates="answers")
    question = db.relationship("QuizQuestion")


class Draft(db.Model):
    """Autosaved, not-yet-submitted text (flag box, write-up). Kept for admin review."""
    __tablename__ = "drafts"
    __table_args__ = (UniqueConstraint("event_id", "user_id", "kind", "ref_id", name="uq_draft"),)

    id = db.Column(db.Integer, primary_key=True)
    event_id = db.Column(db.Integer, db.ForeignKey("events.id", ondelete="CASCADE"), index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    kind = db.Column(db.String(12), nullable=False)  # flag | writeup
    ref_id = db.Column(db.Integer, nullable=False)   # challenge id
    content = db.Column(db.Text, nullable=False, default="")
    updated_at = db.Column(db.DateTime, nullable=False, default=utcnow, onupdate=utcnow)

    user = db.relationship("User")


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


class RateLimit(db.Model):
    """Server-side submit cooldown: when each key last did a rate-limited action (unix seconds).

    Keys look like "u:<user_id>:<scope>" or "ip:<address>:<scope>". Written only by app/ratelimit.py
    with one atomic upsert, so concurrent requests (several workers, threads) cannot both pass.
    """
    __tablename__ = "rate_limits"

    key = db.Column(db.String(160), primary_key=True)
    last_at = db.Column(db.Float, nullable=False)


class Hint(db.Model):
    """A hint of a challenge or a quiz question. Its text is sent only after it is opened;
    opening costs `cost` points (deducted from that item's reward, never below 0)."""
    __tablename__ = "hints"
    __table_args__ = (
        CheckConstraint("(challenge_id IS NULL) <> (question_id IS NULL)", name="ck_hints_owner"),
        CheckConstraint("cost >= 0", name="ck_hints_cost"),
    )

    id = db.Column(db.Integer, primary_key=True)
    challenge_id = db.Column(db.Integer, db.ForeignKey("challenges.id", ondelete="CASCADE"), index=True)
    question_id = db.Column(db.Integer, db.ForeignKey("quiz_questions.id", ondelete="CASCADE"), index=True)
    text = db.Column(db.Text, nullable=False, default="")
    text_az = db.Column(db.Text)
    cost = db.Column(db.Integer, nullable=False, default=0)
    position = db.Column(db.Integer, nullable=False, default=0)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)

    def localized_text(self, lang: str) -> str:
        return (self.text_az or self.text) if lang == "az" else (self.text or self.text_az or "")


class HintUnlock(db.Model):
    """One user opened one hint in one event. The unique key makes the charge happen once,
    even for double clicks or parallel requests."""
    __tablename__ = "hint_unlocks"
    __table_args__ = (UniqueConstraint("event_id", "user_id", "hint_id", name="uq_hint_unlock"),)

    id = db.Column(db.Integer, primary_key=True)
    event_id = db.Column(db.Integer, db.ForeignKey("events.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    hint_id = db.Column(db.Integer, db.ForeignKey("hints.id", ondelete="CASCADE"), nullable=False, index=True)
    cost_charged = db.Column(db.Integer, nullable=False, default=0)
    ip = db.Column(db.String(64))
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)

    hint = db.relationship("Hint")
    user = db.relationship("User")
    event = db.relationship("Event")


class QuestionFile(db.Model):
    """An attachment of a quiz question (same storage rules as ChallengeFile)."""
    __tablename__ = "question_files"

    id = db.Column(db.Integer, primary_key=True)
    question_id = db.Column(db.Integer, db.ForeignKey("quiz_questions.id", ondelete="CASCADE"), nullable=False, index=True)
    stored_name = db.Column(db.String(64), nullable=False, unique=True)
    original_name = db.Column(db.String(255), nullable=False)
    size = db.Column(db.Integer, nullable=False, default=0)
    sha256 = db.Column(db.String(64), nullable=False, default="")
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)

    question = db.relationship("QuizQuestion", back_populates="files")
