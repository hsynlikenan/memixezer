from datetime import timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.extensions import db
from app.migrations import run_migrations
from app.models import Challenge, Event, Solve, Submission, User, utcnow
from app.security import hash_flag, new_salt
from app.services import events as event_svc
from tests.conftest import USER_PW, login, make_user

FLAG = "flag{events}"


def _challenge(title="C1", points=100, visible=True):
    salt = new_salt()
    ch = Challenge(title=title, category="Web", difficulty="Easy", points=points, description="d",
                   flag_salt=salt, flag_hash=hash_flag(FLAG, salt), is_visible=visible)
    db.session.add(ch)
    db.session.flush()
    return ch


def _event(title="E", status="draft", challenges=(), **kw):
    ev = Event(title=title, status=status, **kw)
    ev.challenges = list(challenges)
    db.session.add(ev)
    db.session.flush()
    return ev


@pytest.fixture()
def player(app, client):
    make_user(app, "player", USER_PW)
    assert login(client, "player", USER_PW).status_code == 302
    return client


def _uid(name):
    return db.session.scalar(db.select(User.id).where(User.username == name))


# ---------------------------------------------------------------- service rules

def test_only_one_active_event(app):
    with app.app_context():
        a, b = _event("A"), _event("B")
        event_svc.start(a)
        event_svc.start(b)
        db.session.commit()
        assert (a.status, b.status) == ("ended", "active")
        a.status = "active"
        with pytest.raises(IntegrityError):  # the partial unique index backs the rule up
            db.session.flush()
        db.session.rollback()


def test_schedule_tick_starts_and_ends(app):
    with app.app_context():
        now = utcnow()
        ev = _event("Sched", starts_at=now - timedelta(minutes=1), ends_at=now + timedelta(hours=1))
        future = _event("Later", starts_at=now + timedelta(days=1))
        db.session.commit()
        assert event_svc.tick(force=True) == [f"started #{ev.id}"]
        assert ev.status == "active" and future.status == "draft"
        ev.ends_at = utcnow() - timedelta(seconds=1)
        db.session.commit()
        event_svc.tick(force=True)
        assert ev.status == "ended" and event_svc.active_event() is None


def test_overlapping_schedules_latest_wins(app):
    with app.app_context():
        now = utcnow()
        early = _event("Early", starts_at=now - timedelta(hours=2))
        late = _event("Late", starts_at=now - timedelta(minutes=5))
        db.session.commit()
        event_svc.tick(force=True)
        assert late.status == "active" and early.status == "draft" and early.starts_at is None


def test_duplicate_and_reset(app):
    with app.app_context():
        make_user(app, "p", USER_PW)
        ch = _challenge()
        ev = _event("Orig", "active", [ch], is_dry_run=True)
        db.session.add(Solve(event_id=ev.id, user_id=_uid("p"), challenge_id=ch.id, points_awarded=100))
        db.session.add(Submission(event_id=ev.id, user_id=_uid("p"), challenge_id=ch.id, submitted="x",
                                  is_correct=True, ip="1"))
        db.session.commit()
        copy = event_svc.duplicate(ev)
        assert copy.status == "draft" and copy.title == "Orig (copy)" and copy.challenges == [ch] and copy.is_dry_run
        assert event_svc.reset(ev) == (1, 1)
        db.session.commit()
        assert db.session.scalar(db.select(db.func.count(Solve.id))) == 0


# ---------------------------------------------------------------- player views

def test_no_event_blocks_players(app, player):
    with app.app_context():
        ch = _challenge()
        db.session.commit()
        cid = ch.id
    page = player.get("/challenges/")
    assert b"No active event right now" in page.data and b'id="cards"' not in page.data
    r = player.post(f"/challenges/{cid}/submit", data={"flag": FLAG})
    assert r.status_code == 403 and r.json["message"] == "No active event right now."
    assert player.get(f"/challenges/{cid}").status_code == 404


def test_public_pages_stay_public_without_event(client):
    for url in ("/", "/login"):
        assert client.get(url).status_code == 200


def test_only_event_challenges_are_playable(app, player):
    with app.app_context():
        inside, outside = _challenge("Inside"), _challenge("Outside")
        _event("Live", "active", [inside])
        db.session.commit()
        ids = inside.id, outside.id
    page = player.get("/challenges/")
    assert b"Inside" in page.data and b"Outside" not in page.data
    assert player.post(f"/challenges/{ids[1]}/submit", data={"flag": FLAG}).status_code == 404
    r = player.post(f"/challenges/{ids[0]}/submit", data={"flag": FLAG})
    assert r.json["correct"] and r.json["points"] == 100


def test_points_are_per_event(app, player):
    with app.app_context():
        ch = _challenge()
        first = _event("First", "active", [ch])
        db.session.commit()
        cid, first_id = ch.id, first.id
    assert player.post(f"/challenges/{cid}/submit", data={"flag": FLAG}).json["points"] == 100
    with app.app_context():
        second = _event("Second", challenges=[db.session.get(Challenge, cid)])
        event_svc.start(second)
        db.session.commit()
        second_id = second.id
    # The same challenge can be scored again in a new event.
    assert player.post(f"/challenges/{cid}/submit", data={"flag": FLAG}).json["points"] == 100
    with app.app_context():
        for eid in (first_id, second_id):
            assert db.session.scalar(db.select(db.func.count(Solve.id)).where(Solve.event_id == eid)) == 1


def test_scoreboard_event_param(app, player):
    with app.app_context():
        draft = _event("Draft")
        dry = _event("Dry", "ended", is_dry_run=True)
        old = _event("Old", "ended")
        db.session.commit()
        ids = draft.id, dry.id, old.id
    assert player.get("/scoreboard").status_code == 200
    assert player.get(f"/scoreboard?event={ids[2]}").status_code == 200
    for bad in (ids[0], ids[1], 9999):
        assert player.get(f"/scoreboard?event={bad}").status_code == 404


# ---------------------------------------------------------------- admin

def test_admin_event_crud(app, admin_client):
    with app.app_context():
        ch = _challenge()
        db.session.commit()
        cid = ch.id
    assert admin_client.get("/admin/events").status_code == 200
    assert admin_client.get("/admin/events/new").status_code == 200
    bad = admin_client.post("/admin/events/new", data={
        "title": "Bad", "starts_at": "2030-01-02T10:00", "ends_at": "2030-01-01T10:00"})
    assert bad.status_code == 200 and b"End must be after start." in bad.data
    r = admin_client.post("/admin/events/new", data={"title": "Spring CTF", "challenges": [str(cid)]})
    assert r.status_code == 302
    with app.app_context():
        ev = db.session.scalar(db.select(Event).where(Event.title == "Spring CTF"))
        assert ev.status == "draft" and [c.id for c in ev.challenges] == [cid]
        eid = ev.id
    assert admin_client.get(f"/admin/events/{eid}/edit").status_code == 200
    admin_client.post(f"/admin/events/{eid}/edit", data={"title": "Spring CTF 2"})
    admin_client.post(f"/admin/events/{eid}/start")
    with app.app_context():
        ev = db.session.get(Event, eid)
        assert ev.title == "Spring CTF 2" and ev.status == "active" and ev.challenges == []
    admin_client.post(f"/admin/events/{eid}/stop")
    admin_client.post(f"/admin/events/{eid}/duplicate")
    admin_client.post(f"/admin/events/{eid}/reset")
    admin_client.post(f"/admin/events/{eid}/delete")
    with app.app_context():
        titles = db.session.scalars(db.select(Event.title)).all()
        assert titles == ["Spring CTF 2 (copy)"]
        assert db.session.get(Challenge, cid) is not None  # deleting an event keeps challenges


def test_admin_sees_challenges_without_event(app, admin_client):
    with app.app_context():
        _challenge("AdminOnly")
        db.session.commit()
    page = admin_client.get("/challenges/")
    assert b"AdminOnly" in page.data and b"No active event right now" in page.data


def test_event_pages_have_no_inline_code(app, admin_client):
    from tests.test_pages import no_inline_code
    with app.app_context():
        _challenge()
        ev = _event("X")
        db.session.commit()
        eid = ev.id
    for url in ("/admin/events", "/admin/events/new", f"/admin/events/{eid}/edit"):
        no_inline_code(admin_client.get(url).get_data(as_text=True))


# ---------------------------------------------------------------- migration

def test_legacy_solves_move_to_legacy_event(app):
    with app.app_context():
        make_user(app, "old", USER_PW)
        ch = _challenge()
        db.session.commit()
        uid, cid = _uid("old"), ch.id
        with db.engine.begin() as conn:  # rewind to the pre-events schema
            conn.execute(text("DROP TABLE solves"))
            conn.execute(text("CREATE TABLE solves (id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, "
                              "challenge_id INTEGER NOT NULL, points_awarded INTEGER NOT NULL, "
                              "solved_at DATETIME NOT NULL)"))
            conn.execute(text("INSERT INTO solves VALUES (1, :u, :c, 100, '2026-01-01 10:00:00')"),
                         {"u": uid, "c": cid})
            conn.execute(text("DROP TABLE submissions"))  # SQLite can't drop a column used in a foreign key
            conn.execute(text("CREATE TABLE submissions (id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, "
                              "challenge_id INTEGER NOT NULL, submitted VARCHAR(200) NOT NULL, "
                              "is_correct BOOLEAN NOT NULL, ip VARCHAR(64), created_at DATETIME NOT NULL)"))
            conn.execute(text("INSERT INTO submissions (user_id, challenge_id, submitted, is_correct, ip, created_at) "
                              "VALUES (:u, :c, 'x', 1, '1', '2026-01-01 10:00:00')"), {"u": uid, "c": cid})
        applied = run_migrations(app)
        assert "solves: rebuilt with event_id" in applied
        legacy = db.session.scalar(db.select(Event).where(Event.title == "Legacy"))
        assert legacy.status == "ended" and [c.id for c in legacy.challenges] == [cid]
        solve = db.session.scalar(db.select(Solve))
        assert solve.event_id == legacy.id and solve.points_awarded == 100
        assert db.session.scalar(db.select(Submission.event_id)) == legacy.id
        assert run_migrations(app) == []  # idempotent
