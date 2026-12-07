"""Section 4: quiz mode, competitor side, auto-submit on end, scoreboard integration."""
import io
import re
from datetime import timedelta

import pytest

from app.extensions import db
from app.models import Event, QuizAnswer, QuizAttempt, QuizQuestion, User, utcnow
from app.services import events as event_svc
from app.services import scoring
from tests.conftest import USER_PW, login, make_user
from tests.test_events import _event
from tests.test_pages import no_inline_code

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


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


def _quiz(app, status="active", attempts=1, **kw):
    """Quiz event with short (5, hint −2), single (3, wrong −1), long (4) and file (2) questions."""
    with app.app_context():
        now = utcnow()
        extra = dict(started_at=now, ends_at=now + timedelta(minutes=60)) if status == "active" else {}
        extra.update(kw)
        ev = _event("Quiz One", status, kind="quiz", quiz_attempts=attempts, **extra)
        qs = [
            QuizQuestion(event_id=ev.id, position=1, qtype="short", text="Capital of France?",
                         correct='["paris"]', points=5, hint="City of light", hint_penalty=2),
            QuizQuestion(event_id=ev.id, position=2, qtype="single", text="Pick b", options='["a","b"]',
                         correct="[1]", points=3, negative_points=1),
            QuizQuestion(event_id=ev.id, position=3, qtype="long", text="Explain", points=4),
            QuizQuestion(event_id=ev.id, position=4, qtype="file", text="Upload proof", points=2),
        ]
        db.session.add_all(qs)
        db.session.commit()
        return ev.id, [q.id for q in qs]


def _uid(app, name="player"):
    with app.app_context():
        return db.session.execute(db.select(User.id).filter_by(username=name)).scalar_one()


# ------------------------------------------------------------------ page states

def test_closed_page_without_event(player):
    r = player.get("/quiz/")
    assert r.status_code == 200 and b'id="quiz-closed"' in r.data


def test_ctf_event_is_not_a_quiz(app, player):
    with app.app_context():
        _event("CTF", "active", started_at=utcnow())
        db.session.commit()
    r = player.get("/quiz/")
    assert b'id="quiz-closed"' in r.data
    assert player.post("/quiz/save", data={"question_id": "1", "value": "x"}).status_code == 403


def test_full_flow(app, player):
    ev_id, (q_short, q_single, q_long, q_file) = _quiz(app)
    r = player.get("/quiz/")
    html = r.data.decode()
    assert 'id="quiz-start"' in html and 'id="quiz-form"' not in html
    no_inline_code(html)

    # Writes refused before an attempt exists.
    assert player.post("/quiz/save", data={"question_id": q_short, "value": "x"}).status_code == 409

    assert player.post("/quiz/start").status_code == 302
    html = player.get("/quiz/").data.decode()
    assert 'id="quiz-form"' in html and 'id="quiz-status"' in html and 'id="quiz-js"' in html
    no_inline_code(html)
    # Never leak answers or time.
    assert "paris" not in html.lower()
    assert "ends_at" not in html and "data-remaining" not in html

    r = player.post("/quiz/save", data={"question_id": q_short, "value": "Paris"})
    assert r.status_code == 200 and r.get_json()["ok"] is True
    r = player.post("/quiz/save", data={"question_id": q_single, "value": "0"})  # wrong: −1
    assert r.get_json()["ok"]
    assert player.post("/quiz/save", data={"question_id": q_file, "value": "x"}).status_code == 400

    r = player.post(f"/quiz/hint/{q_short}")
    d = r.get_json()
    assert d["ok"] and d["hint"] == "City of light" and d["penalty"] == 2
    assert player.post(f"/quiz/hint/{q_single}").status_code == 404  # no hint

    r = player.post(f"/quiz/file/{q_file}", data={"file": (io.BytesIO(PNG), "proof.png")},
                    content_type="multipart/form-data")
    d = r.get_json()
    assert r.status_code == 200 and d["ok"] and d["name"] == "proof.png"
    assert player.get(d["url"]).data == PNG
    # Fake PNG refused.
    r = player.post(f"/quiz/file/{q_file}", data={"file": (io.BytesIO(b"hello"), "x.png")},
                    content_type="multipart/form-data")
    assert r.status_code == 400 and not r.get_json()["ok"]

    # Submit with the final form state (long answer typed after the last autosave).
    r = player.post("/quiz/submit", data={"_full": "1", f"q{q_short}": "paris", f"q{q_single}": "0",
                                          f"q{q_long}": "because"}, follow_redirects=True)
    assert "submitted" in r.data.decode()
    with app.app_context():
        att = db.session.execute(db.select(QuizAttempt).filter_by(event_id=ev_id)).scalar_one()
        assert att.submitted_at is not None
        assert att.score == (5 - 2) - 1           # hint penalty, wrong single; long/file pending
        long_a = db.session.execute(db.select(QuizAnswer).filter_by(attempt_id=att.id, question_id=q_long)).scalar_one()
        assert long_a.value == "because" and long_a.is_correct is None

    r = player.post("/quiz/submit", data={"_full": "1"}, follow_redirects=True)
    assert "no open attempt" in r.data.decode().lower()
    html = player.get("/quiz/").data.decode()
    assert 'id="quiz-done"' in html and 'id="quiz-history"' in html and "pending review" in html
    no_inline_code(html)
    # No writes after submitting.
    assert player.post("/quiz/save", data={"question_id": q_short, "value": "x"}).status_code == 409
    assert player.post("/quiz/start", follow_redirects=True).status_code == 200
    with app.app_context():
        assert db.session.query(QuizAttempt).count() == 1


def test_double_submit_service(app):
    from app.services import quiz as quiz_svc
    ev_id, _ = _quiz(app)
    make_user(app, "p2", USER_PW)
    uid = _uid(app, "p2")
    with app.app_context():
        ev = db.session.get(Event, ev_id)
        att = quiz_svc.start_attempt(ev, uid)
        db.session.commit()
        assert quiz_svc.submit(ev, att) is True
        db.session.commit()
        assert quiz_svc.submit(ev, att) is False


def test_multiple_attempts(app, player):
    _quiz(app, attempts=2)
    player.post("/quiz/start")
    player.post("/quiz/submit", data={"_full": "1"})
    html = player.get("/quiz/").data.decode()
    assert 'id="quiz-start"' in html and 'id="quiz-history"' in html
    player.post("/quiz/start")
    player.post("/quiz/submit", data={"_full": "1"})
    assert 'id="quiz-done"' in player.get("/quiz/").data.decode()


def test_paused_quiz_refuses_writes(app, player):
    ev_id, (q_short, *_rest) = _quiz(app)
    player.post("/quiz/start")
    with app.app_context():
        event_svc.pause(db.session.get(Event, ev_id))
        db.session.commit()
    assert player.post("/quiz/save", data={"question_id": q_short, "value": "x"}).status_code == 403
    assert b'id="quiz-closed"' in player.get("/quiz/").data


def test_question_of_other_event_404(app, player):
    _quiz(app)
    with app.app_context():
        other = _event("Other", "draft", kind="quiz")
        q = QuizQuestion(event_id=other.id, position=1, qtype="short", text="x", correct='["y"]', points=1)
        db.session.add(q)
        db.session.commit()
        qid = q.id
    player.post("/quiz/start")
    assert player.post("/quiz/save", data={"question_id": qid, "value": "y"}).status_code == 404


def test_other_user_cannot_download_file(app, player):
    _, (_, _, _, q_file) = _quiz(app)
    player.post("/quiz/start")
    url = player.post(f"/quiz/file/{q_file}", data={"file": (io.BytesIO(PNG), "p.png")},
                      content_type="multipart/form-data").get_json()["url"]
    make_user(app, "other", USER_PW)
    other = app.test_client()
    assert login(other, "other", USER_PW).status_code == 302
    assert other.get(url).status_code == 404


# ---------------------------------------------------------------------- admins

def test_admin_cannot_take_quiz(app, admin_client):
    ev_id, (q_short, *_rest) = _quiz(app)
    html = admin_client.get("/quiz/").data.decode()
    assert 'id="quiz-admin"' in html and 'id="quiz-form"' not in html
    admin_client.post("/quiz/start")
    assert admin_client.post("/quiz/save", data={"question_id": q_short, "value": "x"}).status_code == 409
    with app.app_context():
        assert db.session.query(QuizAttempt).count() == 0
    r = admin_client.get(f"/admin/events/{ev_id}/questions/preview")
    assert r.status_code == 200
    no_inline_code(r.data.decode())


def test_competitor_cannot_open_admin_quiz(app, player):
    ev_id, _ = _quiz(app)
    for url in (f"/admin/events/{ev_id}/questions", f"/admin/events/{ev_id}/questions/preview"):
        assert player.get(url).status_code in (302, 403, 404)


# ------------------------------------------------------- auto-submit & scoring

def test_stop_auto_submits_and_scoreboard(app, player):
    ev_id, (q_short, q_single, *_rest) = _quiz(app)
    player.post("/quiz/start")
    player.post("/quiz/save", data={"question_id": q_short, "value": "paris"})
    player.post("/quiz/save", data={"question_id": q_single, "value": "1"})
    uid = _uid(app)
    with app.app_context():
        ev = db.session.get(Event, ev_id)
        event_svc.stop(ev)
        db.session.commit()
        att = db.session.execute(db.select(QuizAttempt).filter_by(event_id=ev_id)).scalar_one()
        assert att.submitted_at is not None and att.score == 8
        board = scoring.leaderboard(ev_id)
        assert [(r["user_id"], r["score"]) for r in board] == [(uid, 8)]
        assert set(board[0]) >= {"rank", "user_id", "name", "score", "solves", "last_solve"}
        assert scoring.user_score(uid, ev_id) == 8
    assert player.post("/quiz/save", data={"question_id": q_short, "value": "x"}).status_code == 403


def test_tick_auto_submits_when_time_runs_out(app, player):
    ev_id, (q_short, *_rest) = _quiz(app)
    player.post("/quiz/start")
    player.post("/quiz/save", data={"question_id": q_short, "value": "paris"})
    with app.app_context():
        ev = db.session.get(Event, ev_id)
        ev.ends_at = utcnow() - timedelta(seconds=1)
        db.session.commit()
        event_svc.tick(force=True)
        att = db.session.execute(db.select(QuizAttempt).filter_by(event_id=ev_id)).scalar_one()
        assert att.submitted_at is not None and att.score == 5
        assert db.session.get(Event, ev_id).status == "ended"


def test_best_attempt_counts(app, player):
    ev_id, (q_short, *_rest) = _quiz(app, attempts=2)
    player.post("/quiz/start")
    player.post("/quiz/submit", data={"_full": "1", f"q{q_short}": "paris"})
    player.post("/quiz/start")
    player.post("/quiz/submit", data={"_full": "1", f"q{q_short}": "rome"})
    uid = _uid(app)
    with app.app_context():
        assert scoring.user_score(uid, ev_id) == 5
        assert scoring.leaderboard(ev_id)[0]["score"] == 5


def test_test_accounts_hidden_from_quiz_board(app):
    from app.services import quiz as quiz_svc
    ev_id, (q_short, *_rest) = _quiz(app)
    make_user(app, "test_user_tmp", USER_PW)
    uid = _uid(app, "test_user_tmp")
    with app.app_context():
        db.session.get(User, uid).is_test = True
        ev = db.session.get(Event, ev_id)
        att = quiz_svc.start_attempt(ev, uid)
        quiz_svc.set_value(ev.questions[0], quiz_svc.answer_for(att, ev.questions[0]), ["paris"])
        quiz_svc.submit(ev, att)
        db.session.commit()
        assert scoring.leaderboard(ev_id) == []


def test_scoreboard_page_renders_quiz(app, player, client):
    ev_id, (q_short, *_rest) = _quiz(app)
    player.post("/quiz/start")
    player.post("/quiz/submit", data={"_full": "1", f"q{q_short}": "paris"})
    r = player.get("/scoreboard")
    assert r.status_code in (200, 302, 403)
    if r.status_code == 200:
        assert re.search(r"player", r.data.decode())
