"""Section 5: public big-screen scoreboard at /live/<token>."""
from datetime import timedelta

from app.extensions import db
from app.models import Challenge, Event, Setting, Solve, User
from app.models import utcnow
from app.security import hash_flag, new_salt

from tests.conftest import make_user
from tests.test_pages import no_inline_code


def _token(app):
    from app.blueprints.scoreboard import live_token
    with app.app_context():
        return live_token()


def _active_event():
    """End any active event and start a fresh real one."""
    for ev in db.session.scalars(db.select(Event).where(Event.status == "active")).all():
        ev.status, ev.ended_at = "ended", utcnow()
    ev = Event(title="Live Cup", status="active", started_at=utcnow() - timedelta(hours=1))
    db.session.add(ev)
    db.session.flush()
    return ev


def _challenge(points=100):
    salt = new_salt()
    ch = Challenge(title=f"C{points}", category="Web", difficulty="Easy", points=points,
                   description="d", flag_salt=salt, flag_hash=hash_flag("flag{x}", salt))
    db.session.add(ch)
    db.session.flush()
    return ch


def _solve(app, username, ev_id, ch_id, points, when=None, test=False):
    make_user(app, username, "Us3r-Str0ng-Pass!!")
    with app.app_context():
        u = db.session.scalar(db.select(User).where(User.username == username))
        u.is_test = test
        db.session.add(Solve(user_id=u.id, challenge_id=ch_id, event_id=ev_id,
                             points_awarded=points, solved_at=when or utcnow()))
        db.session.commit()


def _setup(app):
    with app.app_context():
        Setting.set("scoreboard_visible", "1")
        ev = _active_event()
        ch = _challenge()
        db.session.commit()
        return ev.id, ch.id


def test_bad_token_is_404(app, client):
    _token(app)
    assert client.get("/live/nope").status_code == 404
    assert client.get("/live/nope/data.json").status_code == 404


def test_no_token_yet_is_404(client):
    assert client.get("/live/anything").status_code == 404


def test_good_token_page_is_noindex_and_csp_clean(app, client):
    tok = _token(app)
    r = client.get(f"/live/{tok}")
    assert r.status_code == 200
    assert "noindex" in r.headers["X-Robots-Tag"]
    assert r.headers["Referrer-Policy"] == "no-referrer"
    body = r.get_data(as_text=True)
    assert 'name="robots" content="noindex' in body
    no_inline_code(body)
    j = client.get(f"/live/{tok}/data.json")
    assert j.status_code == 200 and "noindex" in j.headers["X-Robots-Tag"]


def test_hidden_scoreboard(app, client):
    tok = _token(app)
    with app.app_context():
        Setting.set("scoreboard_visible", "0")
        db.session.commit()
    data = client.get(f"/live/{tok}/data.json").get_json()
    assert data["hidden"] is True and data["entries"] == []
    body = client.get(f"/live/{tok}").get_data(as_text=True)
    assert "Scoreboard is hidden" in body
    assert 'id="live-hidden" role="status"' in body  # not carrying the .hidden class


def test_entries_public_fields_only_and_test_users_excluded(app, client):
    ev_id, ch_id = _setup(app)
    _solve(app, "alice", ev_id, ch_id, 100)
    _solve(app, "tester", ev_id, ch_id, 100, test=True)
    tok = _token(app)
    data = client.get(f"/live/{tok}/data.json").get_json()
    assert data["hidden"] is False
    assert data["event"]["title"] == "Live Cup"
    names = [e["name"] for e in data["entries"]]
    assert len(names) == 1 and names[0] != "tester"
    assert set(data["entries"][0]) == {"rank", "name", "score", "solves"}
    assert data["entries"][0]["score"] == 100


def test_freeze_respected(app, client):
    ev_id, ch_id = _setup(app)
    with app.app_context():
        ch2 = _challenge(points=250).id
        db.session.commit()
    _solve(app, "bob", ev_id, ch_id, 100, when=utcnow() - timedelta(minutes=30))
    with app.app_context():
        Setting.set("scoreboard_frozen_at", (utcnow() - timedelta(minutes=10)).isoformat())
        db.session.commit()
    with app.app_context():
        u = db.session.scalar(db.select(User).where(User.username == "bob"))
        db.session.add(Solve(user_id=u.id, challenge_id=ch2, event_id=ev_id, points_awarded=250))
        db.session.commit()
    data = client.get(f"/live/{_token(app)}/data.json").get_json()
    assert data["frozen_at"]
    assert data["entries"][0]["score"] == 100
    assert "Frozen" in client.get(f"/live/{_token(app)}").get_data(as_text=True)


def test_dry_run_event_not_shown(app, client):
    with app.app_context():
        Setting.set("scoreboard_visible", "1")
        ev = _active_event()
        ev.is_dry_run = True
        ch = _challenge()
        db.session.commit()
        ev_id, ch_id = ev.id, ch.id
    _solve(app, "drydan", ev_id, ch_id, 100, test=True)
    data = client.get(f"/live/{_token(app)}/data.json").get_json()
    assert data["event"] is None or data["event"]["title"] != "Live Cup"
    assert all(e["name"] != "drydan" for e in data["entries"])


def test_admin_dashboard_shows_link_and_regenerate(app, admin_client):
    old = _token(app)
    body = admin_client.get("/admin/").get_data(as_text=True)
    assert f"/live/{old}" in body and 'data-copy="#live-url"' in body
    r = admin_client.post("/admin/scoreboard/live-token")
    assert r.status_code == 302
    new = _token(app)
    assert new != old
    assert admin_client.get(f"/live/{old}").status_code == 404
    assert admin_client.get(f"/live/{new}").status_code == 200


def test_regenerate_requires_admin(app, client):
    old = _token(app)
    make_user(app, "plain", "Us3r-Str0ng-Pass!!")
    client.post("/login", data={"username": "plain", "password": "Us3r-Str0ng-Pass!!"})
    r = client.post("/admin/scoreboard/live-token")
    assert r.status_code in (302, 403, 404)
    assert _token(app) == old
