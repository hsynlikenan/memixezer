"""Small, idempotent, additive schema migrations (no Alembic).

Rules:
  * prefer ADD COLUMN / CREATE INDEX IF NOT EXISTS / backfill. The only exception is m002, which
    must replace a UNIQUE constraint (SQLite cannot drop one in place): it copies every row into a
    new table inside the same transaction, after the backup, so no data is lost;
  * before the first change on a file-based SQLite DB, copy it to instance/backups/;
  * every step checks the current schema first, so running twice is a no-op.
"""
import re
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import inspect, text

from .extensions import db

USER_NUMBER_KEY = "next_user_number"
ACCOUNT_TARGET = 50


class _Migrator:
    def __init__(self, app):
        self.app = app
        self.conn = None
        self.backed_up = False
        self.applied: list[str] = []

    # -- helpers ---------------------------------------------------------------------------
    def columns(self, table: str) -> set[str]:
        return {c["name"] for c in inspect(self.conn).get_columns(table)}

    def indexes(self, table: str) -> set[str]:
        # SQLAlchemy's inspector skips expression indexes such as lower(col), so on SQLite read
        # sqlite_master directly; otherwise the step would re-run (and re-backup) on every start.
        if self.conn.dialect.name == "sqlite":
            rows = self.conn.execute(text("SELECT name FROM sqlite_master WHERE type='index' AND tbl_name=:t"),
                                     {"t": table}).all()
            return {r[0] for r in rows}
        return {i["name"] for i in inspect(self.conn).get_indexes(table)}

    def tables(self) -> set[str]:
        return set(inspect(self.conn).get_table_names())

    def backup(self) -> None:
        if self.backed_up:
            return
        self.backed_up = True
        url = db.engine.url
        if url.get_backend_name() != "sqlite" or not url.database or url.database == ":memory:":
            return
        src = Path(url.database)
        if not src.exists() or src.stat().st_size == 0:
            return
        if not self.conn.execute(text("SELECT count(*) FROM users")).scalar():
            return  # brand-new database: nothing to protect
        dest_dir = src.parent / "backups"
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / f"{src.stem}-{datetime.now():%Y%m%d-%H%M%S}{src.suffix}"
        # Use SQLite's online backup API so the copy is consistent even with open connections.
        import sqlite3
        with sqlite3.connect(src) as s, sqlite3.connect(dest) as d:
            s.backup(d)
        self.app.logger.warning("Database backed up to %s before migrating.", dest)

    def run(self, name: str, needed: bool, sql: list[str]) -> None:
        if not needed:
            return
        self.backup()
        for stmt in sql:
            self.conn.execute(text(stmt))
        self.applied.append(name)

    # -- migrations ------------------------------------------------------------------------
    def migrate(self) -> list[str]:
        with db.engine.begin() as conn:
            self.conn = conn
            self.m001_user_names()
            self.m002_events()
            self.m003_challenges()
            self.m005_features()
            self.m004_accounts()
            self.m006_answer_pending_unique()
            self.m007_sequential_hints()
        return self.applied

    def m006_answer_pending_unique(self) -> None:
        """H2: at most one PENDING answer per (event, user, challenge), enforced by the database.

        Partial expression index; COALESCE because SQLite treats NULLs as distinct in UNIQUE.
        If the database already holds duplicates, nothing is deleted: the index is skipped with a
        warning so an admin can review them first (the app-level check still applies).
        """
        if "answer_submissions" not in self.tables() or "uq_answer_pending" in self.indexes("answer_submissions"):
            return
        dupes = self.conn.execute(text(
            "SELECT count(*) FROM (SELECT 1 FROM answer_submissions WHERE status='pending' "
            "GROUP BY COALESCE(event_id, 0), user_id, challenge_id HAVING count(*) > 1)")).scalar()
        if dupes:
            self.app.logger.warning("uq_answer_pending NOT created: %s duplicate pending answer group(s); "
                                    "review them in the admin panel, then restart.", dupes)
            return
        self.run("answer_submissions.uq_answer_pending", True, [
            "CREATE UNIQUE INDEX uq_answer_pending ON answer_submissions "
            "(COALESCE(event_id, 0), user_id, challenge_id) WHERE status = 'pending'"])

    def m007_sequential_hints(self) -> None:
        """Sequential mode, paid hints and question attachments.

        Additive only: two new columns with defaults (the new tables hints, hint_unlocks and
        question_files come from create_all). Legacy hint text is copied once into the hints table
        (challenge hints cost 0, quiz hints cost their old hint_penalty); legacy columns stay, so
        past scores are unchanged.
        """
        tables = self.tables()
        if "events" in tables:
            self.run("events.sequential_mode", "sequential_mode" not in self.columns("events"), [
                "ALTER TABLE events ADD COLUMN sequential_mode BOOLEAN NOT NULL DEFAULT 0"])
        if "event_challenges" in tables and "position" not in self.columns("event_challenges"):
            self.run("event_challenges.position", True, [
                "ALTER TABLE event_challenges ADD COLUMN position INTEGER NOT NULL DEFAULT 0",
                # Backfill the current visible order (category, points, id) inside each event.
                "UPDATE event_challenges SET position = (SELECT count(*) FROM event_challenges e2 "
                "JOIN challenges c2 ON c2.id = e2.challenge_id, challenges c "
                "WHERE c.id = event_challenges.challenge_id AND e2.event_id = event_challenges.event_id "
                "AND (c2.category, c2.points, c2.id) <= (c.category, c.points, c.id))"])
        if not {"hints", "settings", "challenges", "quiz_questions"} <= tables:
            return
        done = self.conn.execute(text("SELECT 1 FROM settings WHERE key='m007_hints_copied'")).first()
        if done:
            return
        has_legacy = self.conn.execute(text(
            "SELECT (SELECT count(*) FROM challenges WHERE trim(coalesce(hint,'')) != '') + "
            "(SELECT count(*) FROM quiz_questions WHERE trim(coalesce(hint,'')) != '')")).scalar()
        empty = not self.conn.execute(text("SELECT count(*) FROM hints")).scalar()
        now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.000000")
        self.run("hints: copied legacy hints", bool(has_legacy and empty), [
            "INSERT INTO hints (challenge_id, question_id, text, text_az, cost, position, created_at) "
            f"SELECT id, NULL, hint, NULL, 0, 0, '{now}' FROM challenges WHERE trim(coalesce(hint,'')) != ''",
            "INSERT INTO hints (challenge_id, question_id, text, text_az, cost, position, created_at) "
            f"SELECT NULL, id, hint, NULL, max(0, coalesce(hint_penalty, 0)), 0, '{now}' "
            "FROM quiz_questions WHERE trim(coalesce(hint,'')) != ''"])
        self.conn.execute(text("INSERT INTO settings (key, value) VALUES ('m007_hints_copied', '1')"))

    def m004_accounts(self) -> None:
        """Rename non-admin accounts to user1..userN (by id) and top up to ACCOUNT_TARGET accounts.

        Existing rows keep their password hash, solves and points. New accounts get random
        passwords (hashed); the plaintext is parked in instance/pending_credentials.json for ONE
        admin download. Skipped on an empty DB (seed.py creates the accounts there).
        """
        import json
        import os
        from .security import generate_password, hash_password
        # Opt-in only: this step renames accounts and creates new ones, so it never runs on a
        # normal start. Enable with ACCOUNT_TOPUP=True in config or CTF_ACCOUNT_TOPUP=1.
        if not (self.app.config.get("ACCOUNT_TOPUP") or os.environ.get("CTF_ACCOUNT_TOPUP") == "1"):
            return
        target = ACCOUNT_TARGET
        q = lambda sql, **kw: self.conn.execute(text(sql), kw)  # noqa: E731
        if not q("SELECT count(*) FROM users").scalar():
            return
        rows = q("SELECT id, username FROM users WHERE role != 'admin' AND is_test = 0 ORDER BY id").all()
        wanted = {uid: f"user{i}" for i, (uid, _) in enumerate(rows, start=1)}
        taken_by_admin = {n for (n,) in q("SELECT username FROM users WHERE role = 'admin' OR is_test = 1").all()}
        if any(w in taken_by_admin for w in wanted.values()):
            return  # a reserved name is already used elsewhere; leave everything untouched
        todo = [(uid, wanted[uid]) for uid, name in rows if name != wanted[uid]]
        have = len(rows)
        missing = max(0, target - have)
        if not todo and not missing:
            return
        self.backup()
        if todo:
            # two phases so no UNIQUE collision happens mid-way (e.g. user2 -> user1 while user1 exists)
            for uid, _ in todo:
                q("UPDATE users SET username=:u, display_name=:u, default_name=:u WHERE id=:i",
                  u=f"__tmp{uid}", i=uid)
            for uid, new in todo:
                q("UPDATE users SET username=:u, display_name=:u, default_name=:u WHERE id=:i", u=new, i=uid)
            self.applied.append(f"accounts: renamed {len(todo)} users to userN")
        created = []
        now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.000000")
        for n in range(have + 1, target + 1):
            name = f"user{n}"
            if q("SELECT 1 FROM users WHERE lower(username)=:u OR lower(display_name)=:u", u=name).first():
                continue
            pw = generate_password(16)
            q("INSERT INTO users (username, display_name, default_name, password_hash, role, is_enabled, "
              "must_change_password, auth_token, created_at, is_test) VALUES "
              "(:u, :u, :u, :h, 'user', 1, 1, :t, :c, 0)",
              u=name, h=hash_password(pw), t=__import__("secrets").token_hex(16), c=now)
            created.append({"display_name": name, "username": name, "password": pw})
        if created:
            path = Path(self.app.instance_path) / "pending_credentials.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            old = json.loads(path.read_text("utf-8")) if path.exists() else []
            path.write_text(json.dumps(old + created), "utf-8")
            self.applied.append(f"accounts: created {len(created)} new users (credentials pending export)")
        if "settings" in self.tables():
            q("DELETE FROM settings WHERE key=:k", k=USER_NUMBER_KEY)
            q("INSERT INTO settings (key, value) VALUES (:k, :v)", k=USER_NUMBER_KEY, v=str(max(target, have) + 1))

    def m005_features(self) -> None:
        """Multi-flag modes, answer types, event pause/extend, ending-soon warning, quiz settings.

        ADD COLUMN only. New tables (challenge_files, answer_submissions, quiz_*, ...) are created
        by db.create_all(), which never alters existing tables.
        """
        cols = self.columns("challenges")
        for name, ddl in (("flag_mode", "VARCHAR(8) NOT NULL DEFAULT 'any'"),
                          ("answer_type", "VARCHAR(8) NOT NULL DEFAULT 'flag'")):
            self.run(f"challenges.{name}", name not in cols, [f"ALTER TABLE challenges ADD COLUMN {name} {ddl}"])
        cols = self.columns("events")
        for name, ddl in (("paused_at", "DATETIME"),
                          ("paused_seconds", "INTEGER NOT NULL DEFAULT 0"),
                          ("duration_minutes", "INTEGER"),
                          ("ending_soon_enabled", "BOOLEAN NOT NULL DEFAULT 0"),
                          ("ending_soon_minutes", "INTEGER"),
                          ("ending_soon_message", "TEXT"),
                          ("ending_soon_message_az", "TEXT"),
                          ("scoreboard_visible", "BOOLEAN NOT NULL DEFAULT 1"),
                          ("kind", "VARCHAR(8) NOT NULL DEFAULT 'ctf'"),
                          ("quiz_one_by_one", "BOOLEAN NOT NULL DEFAULT 0"),
                          ("quiz_attempts", "INTEGER NOT NULL DEFAULT 1")):
            self.run(f"events.{name}", name not in cols, [f"ALTER TABLE events ADD COLUMN {name} {ddl}"])

    def m003_challenges(self) -> None:
        """Hints, multiple/case-insensitive flags, AZ translations, TEST accounts."""
        cols = self.columns("challenges")
        for name, ddl in (("hint", "TEXT"),
                          ("case_insensitive", "BOOLEAN NOT NULL DEFAULT 0"),
                          ("extra_flags", "TEXT NOT NULL DEFAULT '[]'"),
                          ("title_az", "VARCHAR(120)"),
                          ("description_az", "TEXT")):
            self.run(f"challenges.{name}", name not in cols, [f"ALTER TABLE challenges ADD COLUMN {name} {ddl}"])
        self.run("users.is_test", "is_test" not in self.columns("users"),
                 ["ALTER TABLE users ADD COLUMN is_test BOOLEAN NOT NULL DEFAULT 0"])

    def m002_events(self) -> None:
        """Per-event scoring: solves/submissions get event_id; old results go to a 'Legacy' event."""
        if "event_id" in self.columns("solves"):
            return
        self.backup()
        q = lambda sql, **kw: self.conn.execute(text(sql), kw)  # noqa: E731
        has_history = bool(q("SELECT count(*) FROM solves").scalar() or q("SELECT count(*) FROM submissions").scalar())
        legacy_id = None
        if has_history:
            first = q("SELECT min(solved_at) FROM solves").scalar()
            last = q("SELECT max(solved_at) FROM solves").scalar()
            now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.000000")
            q("INSERT INTO events (title, description, status, started_at, ended_at, is_dry_run, created_at) "
              "VALUES ('Legacy', 'Results recorded before events existed.', 'ended', :s, :e, 0, :c)",
              s=first or now, e=last or now, c=now)
            legacy_id = q("SELECT max(id) FROM events").scalar()
            q("INSERT INTO event_challenges (event_id, challenge_id) SELECT :e, id FROM challenges", e=legacy_id)
            self.applied.append(f"events: created Legacy event #{legacy_id}")

        q("""CREATE TABLE solves_new (
               id INTEGER NOT NULL PRIMARY KEY,
               event_id INTEGER NOT NULL REFERENCES events(id) ON DELETE CASCADE,
               user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
               challenge_id INTEGER NOT NULL REFERENCES challenges(id) ON DELETE CASCADE,
               points_awarded INTEGER NOT NULL,
               solved_at DATETIME NOT NULL,
               CONSTRAINT uq_solve_event_user_challenge UNIQUE (event_id, user_id, challenge_id))""")
        q("INSERT INTO solves_new (id, event_id, user_id, challenge_id, points_awarded, solved_at) "
          "SELECT id, :e, user_id, challenge_id, points_awarded, solved_at FROM solves", e=legacy_id)
        before = q("SELECT count(*) FROM solves").scalar()
        after = q("SELECT count(*) FROM solves_new").scalar()
        if before != after:  # paranoia: abort (rolls back the whole transaction) rather than lose rows
            raise RuntimeError(f"solves copy mismatch: {before} != {after}")
        q("DROP TABLE solves")
        q("ALTER TABLE solves_new RENAME TO solves")
        for col in ("event_id", "user_id", "challenge_id", "solved_at"):
            q(f"CREATE INDEX IF NOT EXISTS ix_solves_{col} ON solves ({col})")
        self.applied.append("solves: rebuilt with event_id")

        if "event_id" not in self.columns("submissions"):
            q("ALTER TABLE submissions ADD COLUMN event_id INTEGER REFERENCES events(id) ON DELETE CASCADE")
            q("CREATE INDEX IF NOT EXISTS ix_submissions_event_id ON submissions (event_id)")
            if legacy_id:
                q("UPDATE submissions SET event_id = :e", e=legacy_id)
            self.applied.append("submissions.event_id")

    def m001_user_names(self) -> None:
        cols = self.columns("users")
        self.run("users.default_name", "default_name" not in cols,
                 ["ALTER TABLE users ADD COLUMN default_name VARCHAR(80)"])
        self.run("users.label", "label" not in cols,
                 ["ALTER TABLE users ADD COLUMN label VARCHAR(80)"])
        self.run("users.last_seen_at", "last_seen_at" not in cols,
                 ["ALTER TABLE users ADD COLUMN last_seen_at DATETIME"])
        missing = self.conn.execute(text("SELECT count(*) FROM users WHERE default_name IS NULL")).scalar()
        self.run("users.default_name backfill", bool(missing),
                 ["UPDATE users SET default_name = display_name WHERE default_name IS NULL"])

        if "uq_users_display_name_ci" not in self.indexes("users"):
            # Make existing display/default names unique (case-insensitive) before indexing.
            rows = self.conn.execute(text("SELECT id, display_name, default_name FROM users ORDER BY id")).all()
            seen: set[str] = set()
            fixes = []
            for uid, display, default in rows:
                name = display
                if name.lower() in seen:
                    name = f"{display[:70]}-{uid}"
                seen.add(name.lower())
                if name != display:
                    fixes.append((uid, name, name if default == display else default))
            if fixes:
                self.backup()
                for uid, name, default in fixes:
                    self.conn.execute(text("UPDATE users SET display_name=:n, default_name=:d WHERE id=:i"),
                                      {"n": name, "d": default, "i": uid})
                self.applied.append(f"users: de-duplicated {len(fixes)} display names")
            self.run("users.uq_users_display_name_ci", True,
                     ["CREATE UNIQUE INDEX IF NOT EXISTS uq_users_display_name_ci ON users (lower(display_name))"])

        if "settings" in self.tables():
            have = self.conn.execute(text("SELECT value FROM settings WHERE key=:k"), {"k": USER_NUMBER_KEY}).scalar()
            if have is None:
                names = [n for (n,) in self.conn.execute(text("SELECT username FROM users")).all()]
                nums = [int(m.group(1)) for n in names if (m := re.fullmatch(r"user(\d+)", n or ""))]
                self.run("settings.next_user_number", True, [])
                self.conn.execute(text("INSERT INTO settings (key, value) VALUES (:k, :v)"),
                                  {"k": USER_NUMBER_KEY, "v": str(max(nums, default=0) + 1)})


def run_migrations(app) -> list[str]:
    applied = _Migrator(app).migrate()
    if applied:
        app.logger.warning("Applied migrations: %s", ", ".join(applied))
    return applied
