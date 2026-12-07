"""Section 3: admin-only timer, pause/resume, time adjustment, ending-soon text, per-event scoreboard."""
import re
from datetime import timedelta

import pytest

from app.extensions import db
from app.models import Event, Setting, utcnow
from app.services import events as event_svc
from tests.conftest import USER_PW, login, make_user
from tests.test_events import FLAG, _challenge, _event
from tests.test_pages import no_inline_code


@pytest.fixture(autouse=True)
def _fresh_tick():
    event_svc._last_tick = None
    yield
    event_svc._last_tick = None


@pytest.fixture()
def player(app, client):
    make_user(app, "player", USER_PW)
    assert login(client, "player", USER_PW).status_code == 302
    return client


def _live(app, minutes=60, **kw):
    with app.app_context():
        ch = _challenge()
        now = utcnow()
        ev = _event("Live", "active", [ch], started_at=now, ends_at=now + timedelta(minutes=minutes), **kw)
        db.session.commit()
        return ev.id, ch.id


def _get(app, ev_id):
    with app.app_context():
        ev = db.session.get(Event, ev_id)
        db.session.expunge(ev)
        return ev


# ---------------------------------------------------------------- service rules

def test_pause_freezes_clock_and_resume_shifts_end(app):
    with app.app_context():
        now = utcnow()
        ev = _event("P", "active", started_at=now, ends_at=now + timedelta(minutes=30))
        assert event_svc.pause(ev, now) and ev.admin_status == "paused" and ev.public_status == "running"
        assert not event_svc.pause(ev, now)                     # already paused
        later = now + timedelta(minutes=10)
        assert event_svc.remaining_seconds(ev, later) == 30 * 60  # frozen while paused
        assert event_svc.resume(ev, later)
        assert ev.ends_at == now + timedelta(minutes=40) and ev.paused_seconds == 600
        assert not event_svc.resume(ev, later)


def test_no_auto_end_while_paused(app):
    with app.app_context():
        now = utcnow()
        ev = _event("P", "active", started_at=now - timedelta(hours=1), ends_at=now - timedelta(seconds=5),
                    paused_at=now - timedelta(minutes=1))
        db.session.commit()
        assert event_svc.tick(force=True) == []
        assert ev.status == "active" and ev.is_paused


def test_adjust_time_rules(app):
    with app.app_context():
        now = utcnow()
        ev = _event("A", "active", started_at=now, ends_at=now + timedelta(minutes=10))
        assert event_svc.adjust_time(ev, 5, now) == now + timedelta(minutes=15)
        assert event_svc.adjust_time(ev, -600, now) == now          # never before now
        draft = _event("D", duration_minutes=60)
        assert event_svc.adjust_time(draft, -10, now) is None and draft.duration_minutes == 50
        done = _event("X", "ended")
        with pytest.raises(ValueError):
            event_svc.adjust_time(done, 5, now)


def test_ending_soon_message_only_in_window(app):
    with app.app_context():
        now = utcnow()
        ev = _event("S", "active", started_at=now, ends_at=now + timedelta(minutes=3),
                    ending_soon_enabled=True, ending_soon_minutes=5,
                    ending_soon_message="Hurry up", ending_soon_message_az="Tələsin")
        assert event_svc.ending_soon(ev, "en", now) == "Hurry up"
        assert event_svc.ending_soon(ev, "az", now) == "Tələsin"
        ev.ending_soon_enabled = False
        assert event_svc.ending_soon(ev, "en", now) is None      # off by default / when disabled
        ev.ending_soon_enabled = True
        ev.ends_at = now + timedelta(minutes=30)
        assert event_svc.ending_soon(ev, "en", now) is None      # not yet in the window


# ---------------------------------------------------------------- admin routes

def test_admin_pause_resume_and_time_routes(app, admin_client):
    ev_id, _ = _live(app)
    before = _get(app, ev_id).ends_at
    assert admin_client.post(f"/admin/events/{ev_id}/pause").status_code == 302
    assert _get(app, ev_id).is_paused
    admin_client.post(f"/admin/events/{ev_id}/resume")
    ev = _get(app, ev_id)
    assert not ev.is_paused and ev.ends_at >= before
    base = ev.ends_at
    admin_client.post(f"/admin/events/{ev_id}/time", data={"minutes": "10", "sign": "+"})
    assert _get(app, ev_id).ends_at == base + timedelta(minutes=10)
    admin_client.post(f"/admin/events/{ev_id}/time", data={"minutes": "7", "sign": "-"})
    assert _get(app, ev_id).ends_at == base + timedelta(minutes=3)
    r = admin_client.post(f"/admin/events/{ev_id}/time", data={"minutes": "abc"}, follow_redirects=True)
    assert "Enter a whole number of minutes" in r.get_data(as_text=True)
    admin_client.post(f"/admin/events/{ev_id}/stop")
    r = admin_client.post(f"/admin/events/{ev_id}/time", data={"minutes": "5", "sign": "+"}, follow_redirects=True)
    assert "A finished event can" in r.get_data(as_text=True)


def test_admin_status_json_has_remaining(app, admin_client):
    ev_id, _ = _live(app, minutes=20)
    data = admin_client.get("/admin/events/status.json").json["events"]
    row = next(e for e in data if e["id"] == ev_id)
    assert row["status"] == "running" and 19 * 60 <= row["remaining"] <= 20 * 60


def test_admin_events_page_and_form_render(app, admin_client):
    _live(app)
    for url in ("/admin/events", "/admin/events/new"):
        r = admin_client.get(url)
        assert r.status_code == 200
        no_inline_code(r.get_data(as_text=True))
    html = admin_client.get("/admin/events").get_data(as_text=True)
    assert "event-countdown" in html and "data-remaining=" in html and "Asia/Baku" in html


def test_event_form_saves_new_fields(app, admin_client):
    r = admin_client.post("/admin/events/new", data={
        "title": "Timed", "description": "", "kind": "ctf", "starts_at": "2030-01-01T10:00",
        "duration_minutes": "90", "scoreboard_visible": "", "ending_soon_enabled": "y",
        "ending_soon_minutes": "7", "ending_soon_message": "Soon", "ending_soon_message_az": "Tezliklə",
        "quiz_attempts": "1"})
    assert r.status_code == 302
    with app.app_context():
        ev = db.session.scalar(db.select(Event).where(Event.title == "Timed"))
        assert ev.duration_minutes == 90 and ev.ending_soon_enabled and ev.ending_soon_minutes == 7
        assert ev.ending_soon_message_az == "Tezliklə" and ev.scoreboard_visible is False
        assert ev.starts_at.hour == 6  # 10:00 Baku (UTC+4) is stored as 06:00 UTC


# ---------------------------------------------------------------- competitors

_TIME_LEAK = re.compile(r"ends_at|remaining|countdown|data-end(?!point)|paused_at|starts_at", re.I)


def test_competitor_never_sees_time(app, player):
    ev_id, cid = _live(app, minutes=3, ending_soon_enabled=True, ending_soon_minutes=5,
                       ending_soon_message="Almost over")
    state = player.get("/event/status.json").json
    assert set(state) == {"status", "title", "label", "message"}
    assert state["status"] == "running" and state["message"] == "Almost over"
    for url in ("/", "/challenges/", f"/challenges/{cid}", "/scoreboard", "/event/status.json"):
        r = player.get(url)
        assert r.status_code == 200, url
        body = r.get_data(as_text=True)
        assert not _TIME_LEAK.search(body), url
        assert not re.search(r"\b\d{1,2}:\d{2}:\d{2}\b", body), url   # no HH:MM:SS anywhere


def test_submissions_refused_while_paused_and_after_end(app, player):
    ev_id, cid = _live(app)
    with app.app_context():
        event_svc.pause(db.session.get(Event, ev_id))
        db.session.commit()
    r = player.post(f"/challenges/{cid}/submit", data={"flag": FLAG})
    assert r.status_code == 403 and "paused" in r.json["message"]
    assert player.get("/event/status.json").json["status"] == "running"  # pause is not announced as a time
    with app.app_context():
        ev = db.session.get(Event, ev_id)
        event_svc.resume(ev)
        ev.ends_at = utcnow() - timedelta(seconds=1)  # time is up
        db.session.commit()
    event_svc._last_tick = None
    r = player.post(f"/challenges/{cid}/submit", data={"flag": FLAG})
    assert r.status_code == 403 and r.json["message"] == "The event has ended."
    assert player.get("/event/status.json").json["status"] == "finished"


def test_per_event_scoreboard_hide(app, player):
    from tests.conftest import ADMIN_PW
    ev_id, _ = _live(app)
    with app.app_context():
        Setting.set("scoreboard_visible", "1")
        db.session.commit()
    assert player.get("/scoreboard").status_code == 200
    with app.app_context():
        db.session.get(Event, ev_id).scoreboard_visible = False
        db.session.commit()
    assert player.get("/scoreboard").status_code == 404
    assert player.get(f"/scoreboard?event={ev_id}").status_code == 404
    make_user(app, "boss", ADMIN_PW, role="admin")
    staff = app.test_client()
    assert login(staff, "boss", ADMIN_PW).status_code == 302
    assert staff.get(f"/scoreboard?event={ev_id}").status_code == 200
