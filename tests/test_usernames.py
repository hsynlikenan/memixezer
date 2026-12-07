"""Section 2: sequential userN logins, editable display names that reset, safe migration."""
import sqlite3
from datetime import timedelta

from app import create_app
from app.extensions import db
from app.migrations import run_migrations
from app.models import Challenge, Event, Solve, User, utcnow
from app.security import hash_password
from app.services import users as users_service
from app.services.users import bulk_create_users

from tests.conftest import USER_PW, login, make_user


def _user(app, username):
    with app.app_context():
        return db.session.scalar(db.select(User).where(User.username == username))


def _bulk(app, names):
    with app.app_context():
        return bulk_create_users(names)


# ---- numbering ------------------------------------------------------------------------------

def test_bulk_usernames_are_sequential_and_never_reused(app):
    rows = _bulk(app, ["Ali", "", "Leyla"])
    assert [r["username"] for r in rows] == ["user1", "user2", "user3"]
    assert [r["display_name"] for r in rows] == ["Ali", "user2", "Leyla"]
    u = _user(app, "user1")
    assert (u.display_name, u.default_name, u.label) == ("user1", "user1", "Ali")
    with app.app_context():
        db.session.delete(db.session.get(User, _user(app, "user3").id))
        db.session.commit()
    assert [r["username"] for r in _bulk(app, ["x"])] == ["user4"]


def test_bulk_by_count(admin_client, app):
    r = admin_client.post("/admin/users/bulk", data={"count": "3", "names": ""})
    assert r.status_code == 200 and b"user3" in r.data
    with app.app_context():
        assert db.session.scalar(db.select(db.func.count(User.id)).where(User.role == "user")) == 3


def test_bulk_count_out_of_range(admin_client, app):
    admin_client.post("/admin/users/bulk", data={"count": "51", "names": ""})
    with app.app_context():
        assert db.session.scalar(db.select(db.func.count(User.id)).where(User.role == "user")) == 0


# ---- profile --------------------------------------------------------------------------------

def _player(app, client):
    rows = _bulk(app, ["Ali"])
    with app.app_context():
        u = db.session.scalar(db.select(User).where(User.username == "user1"))
        u.password_hash = hash_password(USER_PW)
        u.must_change_password = False
        db.session.commit()
    assert login(client, "user1", USER_PW).status_code == 302
    return rows[0]


def test_profile_change_and_validation(app, client):
    _player(app, client)
    make_user(app, "bob", USER_PW)  # display name "Bob"
    _bulk(app, [""])  # user2

    assert client.get("/profile").status_code == 200
    for bad in ["ab", "a" * 21, "has space", "<script>", "bob", "BOB", "user2", "User99"]:
        client.post("/profile", data={"display_name": bad})
        assert _user(app, "user1").display_name == "user1", bad

    r = client.post("/profile", data={"display_name": "Cyber_Fox-1"})
    assert r.status_code == 302
    assert _user(app, "user1").display_name == "Cyber_Fox-1"
    # own default name is allowed again
    client.post("/profile", data={"display_name": "user1"})
    assert _user(app, "user1").display_name == "user1"


def test_display_name_is_escaped(app, client):
    _player(app, client)
    with app.app_context():  # bypass the form to prove the template escapes
        u = db.session.scalar(db.select(User).where(User.username == "user1"))
        u.display_name = "<b>x</b>"
        db.session.commit()
    html = client.get("/profile").get_data(as_text=True)
    assert "<b>x</b>" not in html and "&lt;b&gt;x&lt;/b&gt;" in html


def test_name_resets_on_logout_and_login(app, client):
    _player(app, client)
    client.post("/profile", data={"display_name": "Nick"})
    assert _user(app, "user1").display_name == "Nick"
    client.post("/logout")
    assert _user(app, "user1").display_name == "user1"

    login(client, "user1", USER_PW)
    client.post("/profile", data={"display_name": "Nick"})
    with app.app_context():  # simulate an expired session that never logged out
        u = db.session.scalar(db.select(User).where(User.username == "user1"))
        u.display_name = "Stale"
        db.session.commit()
    client.post("/logout")
    login(client, "user1", USER_PW)
    assert _user(app, "user1").display_name == "user1"


def test_idle_sweep_resets_names(app):
    _bulk(app, ["a", "b"])
    with app.app_context():
        old, fresh = (db.session.scalar(db.select(User).where(User.username == n)) for n in ("user1", "user2"))
        old.display_name, old.last_seen_at = "Idle", utcnow() - timedelta(hours=9)
        fresh.display_name, fresh.last_seen_at = "Active", utcnow()
        db.session.commit()
        users_service._last_sweep = None
        from flask_login import AnonymousUserMixin
        users_service.touch_presence(AnonymousUserMixin(), timedelta(hours=8))
    assert _user(app, "user1").display_name == "user1"
    assert _user(app, "user2").display_name == "Active"


def test_points_survive_name_change(app, client):
    _player(app, client)
    with app.app_context():
        ch = Challenge(title="t", category="Web", difficulty="Easy", points=100, flag_salt="s", flag_hash="h")
        ev = Event(title="E", status="active")
        db.session.add_all([ch, ev])
        db.session.flush()
        db.session.add(Solve(user_id=_user(app, "user1").id, challenge_id=ch.id, event_id=ev.id, points_awarded=100))
        db.session.commit()
    client.post("/profile", data={"display_name": "Renamed"})
    client.post("/logout")
    with app.app_context():
        uid = db.session.scalar(db.select(User.id).where(User.username == "user1"))
        assert db.session.scalar(db.select(db.func.sum(Solve.points_awarded)).where(Solve.user_id == uid)) == 100


def test_admin_reset_resets_name(admin_client, app):
    _bulk(app, ["Ali"])
    with app.app_context():
        u = db.session.scalar(db.select(User).where(User.username == "user1"))
        u.display_name = "Nick"
        db.session.commit()
        uid = u.id
    r = admin_client.post(f"/admin/users/{uid}/reset")
    assert r.status_code == 200 and b"Ali" in r.data
    assert _user(app, "user1").display_name == "user1"


# ---- migration ------------------------------------------------------------------------------

LEGACY_USERS = """CREATE TABLE users (
  id INTEGER PRIMARY KEY, username VARCHAR(32) NOT NULL UNIQUE, display_name VARCHAR(80) NOT NULL,
  password_hash VARCHAR(255) NOT NULL, role VARCHAR(10) NOT NULL, is_enabled BOOLEAN NOT NULL,
  must_change_password BOOLEAN NOT NULL, auth_token VARCHAR(32) NOT NULL, created_at DATETIME NOT NULL,
  last_login_at DATETIME)"""


def test_migration_on_legacy_db_backs_up_and_is_idempotent(tmp_path):
    path = tmp_path / "legacy.db"
    with sqlite3.connect(path) as c:
        c.execute(LEGACY_USERS)
        for i, (u, d) in enumerate([("alice", "Ada"), ("bob", "ada"), ("user7", "user7")], 1):
            c.execute("INSERT INTO users VALUES (?,?,?,?,?,?,?,?,?,NULL)",
                      (i, u, d, "x", "user", 1, 0, "t" * 32, "2026-01-01 00:00:00"))
    app = create_app({"TESTING": True, "SECRET_KEY": "k" * 26, "FLAG_PEPPER": "p" * 22,
                      "SQLALCHEMY_DATABASE_URI": f"sqlite:///{path}", "RATELIMIT_ENABLED": False,
                      "ACCOUNT_TOPUP": True})
    backups = list((tmp_path / "backups").glob("legacy-*.db"))
    assert len(backups) == 1
    with sqlite3.connect(backups[0]) as c:  # backup holds the untouched legacy data
        assert c.execute("SELECT count(*) FROM users").fetchone()[0] == 3
    with app.app_context():
        names = dict(db.session.execute(db.text("SELECT username, display_name FROM users")).all())
        # legacy accounts are renamed to userN in id order; the missing ones are created up to 50
        assert len(names) == 50 and all(names[f"user{n}"] == f"user{n}" for n in range(1, 51))
        assert db.session.scalar(db.text("SELECT value FROM settings WHERE key='next_user_number'")) == "51"
        assert run_migrations(app) == []
        db.session.remove()
        db.engine.dispose()
    assert len(list((tmp_path / "backups").glob("*.db"))) == 1
