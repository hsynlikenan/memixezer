"""One regression test per Phase-2 security fix (H2, M1, M2, M4, L1, L2, L4, 429 handling, SQLite)."""
import logging

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app import create_app
from app.extensions import db
from app.migrations import run_migrations
from app.models import AnswerFile, AnswerSubmission, QuizAnswer, QuizAttempt, QuizQuestion
from app.services import quiz as quiz_svc
from tests.conftest import ADMIN_PW, USER_PW, login, make_user
from tests.test_answers import GOOD, _send
from tests.test_pages import make_challenge
from tests.test_quiz import _quiz, _uid

XHR = {"X-Requested-With": "XMLHttpRequest"}


def _base_cfg(tmp_path, **kw):
    cfg = {"TESTING": True, "SECRET_KEY": "test-secret-key-0123456789", "FLAG_PEPPER": "test-pepper-0123456789",
           "SQLALCHEMY_DATABASE_URI": f"sqlite:///{tmp_path / 'sec.db'}", "WTF_CSRF_ENABLED": False,
           "RATELIMIT_ENABLED": False, "SUBMIT_COOLDOWN_ENABLED": False,
           "UPLOAD_FOLDER": str(tmp_path / "uploads")}
    cfg.update(kw)
    return cfg


@pytest.fixture()
def limited_app(tmp_path):
    """Flask-Limiter ON (fresh memory storage), DB cooldown OFF, to test the per-minute/hour limits alone."""
    app = create_app(_base_cfg(tmp_path, RATELIMIT_ENABLED=True))
    yield app
    with app.app_context():
        db.session.remove()
        db.engine.dispose()


# ------------------------------------------------------------------ M1: login key includes the IP

def test_login_user_key_is_bound_to_ip(app):
    from app.blueprints.auth import _user_key
    with app.test_request_context("/login", method="POST", data={"username": "  BoB "},
                                  environ_base={"REMOTE_ADDR": "1.2.3.4"}):
        assert _user_key() == "u:bob|1.2.3.4"


# ------------------------------------------------------------------ Flask-Limiter 429 → JSON + Retry-After

def test_limiter_429_has_retry_after_and_json(limited_app):
    make_user(limited_app, "player", USER_PW)
    c = limited_app.test_client()
    assert login(c, "player", USER_PW).status_code == 302
    cid = make_challenge(limited_app)
    codes = [c.post(f"/challenges/{cid}/submit", data={"flag": "x"}, headers=XHR).status_code for _ in range(11)]
    assert codes[:10] == [200] * 10 and codes[10] == 429
    r = c.post(f"/challenges/{cid}/submit", data={"flag": "x"}, headers=XHR)
    assert r.status_code == 429 and int(r.headers["Retry-After"]) >= 1
    d = r.get_json()
    assert d["ok"] is False and d["correct"] is False


# ------------------------------------------------------------------ L1: change-password brute force

def test_change_password_is_rate_limited(limited_app):
    make_user(limited_app, "player", USER_PW)
    c = limited_app.test_client()
    assert login(c, "player", USER_PW).status_code == 302
    bad = {"current_password": "wrong", "new_password": "Another-pw-123", "confirm": "Another-pw-123"}
    codes = [c.post("/change-password", data=bad).status_code for _ in range(11)]
    assert 429 not in codes[:10] and codes[10] == 429


# ------------------------------------------------------------------ L2: no changes after the attempt is submitted

def _attempt(app):
    ev_id, qids = _quiz(app)
    make_user(app, "player", USER_PW)
    with app.app_context():
        att = QuizAttempt(event_id=ev_id, user_id=_uid(app), number=1)
        db.session.add(att)
        db.session.commit()
        return att.id, qids


def test_still_open_sees_a_parallel_submit(app):
    att_id, _ = _attempt(app)
    with app.app_context():
        att = db.session.get(QuizAttempt, att_id)
        assert quiz_svc.still_open(att) is True
        db.session.commit()
        with db.engine.begin() as other:  # a second connection, like a parallel "Submit all"
            other.execute(text("UPDATE quiz_attempts SET submitted_at = CURRENT_TIMESTAMP WHERE id = :i"),
                          {"i": att_id})
        assert quiz_svc.still_open(att) is False
        db.session.rollback()


def test_hint_refused_when_attempt_closed_meanwhile(app, client, monkeypatch):
    _, (q_short, *_rest) = _quiz(app)
    make_user(app, "player", USER_PW)
    login(client, "player", USER_PW)
    assert client.post("/quiz/start").status_code == 302
    monkeypatch.setattr(quiz_svc, "still_open", lambda att: False)
    r = client.post(f"/quiz/hint/{q_short}", headers={"Accept": "application/json"})
    assert r.status_code == 409
    with app.app_context():  # the hint penalty was not recorded
        a = db.session.scalar(db.select(QuizAnswer).where(QuizAnswer.question_id == q_short))
        assert a is None or not a.hint_used


# ------------------------------------------------------------------ M2: duplicate answer row race

def test_answer_for_recovers_from_unique_race(app, monkeypatch):
    att_id, qids = _attempt(app)
    with app.app_context():
        db.session.add(QuizAnswer(attempt_id=att_id, question_id=qids[0], value="first"))
        db.session.commit()
        att = db.session.get(QuizAttempt, att_id)
        q = db.session.get(QuizQuestion, qids[0])
        real = db.session.scalar
        calls = {"n": 0}

        def stale_once(*a, **kw):  # the first SELECT "misses" the row another request just inserted
            calls["n"] += 1
            return None if calls["n"] == 1 else real(*a, **kw)

        monkeypatch.setattr(db.session, "scalar", stale_once)
        a = quiz_svc.answer_for(att, q)
        monkeypatch.undo()
        assert a is not None and a.value == "first"
        assert db.session.scalar(db.select(db.func.count(QuizAnswer.id))) == 1


# ------------------------------------------------------------------ H2: one pending answer per user/challenge

def test_pending_answer_unique_index(app):
    cid = make_challenge(app, title="Manual", answer_type="manual")
    make_user(app, "player", USER_PW)
    uid = _uid(app)
    with app.app_context():
        idx = [r[1] for r in db.session.execute(text("PRAGMA index_list('answer_submissions')"))]
        assert "uq_answer_pending" in idx
        db.session.add(AnswerSubmission(user_id=uid, challenge_id=cid, writeup="a"))
        db.session.commit()
        db.session.add(AnswerSubmission(user_id=uid, challenge_id=cid, writeup="b"))
        with pytest.raises(IntegrityError):
            db.session.commit()
        db.session.rollback()
        # Reviewed answers are outside the partial index: history is still allowed.
        db.session.execute(text("UPDATE answer_submissions SET status='rejected'"))
        db.session.add(AnswerSubmission(user_id=uid, challenge_id=cid, writeup="c"))
        db.session.commit()


def test_m006_skips_when_duplicates_exist(app, caplog):
    cid = make_challenge(app, title="Manual", answer_type="manual")
    make_user(app, "player", USER_PW)
    uid = _uid(app)
    with app.app_context():
        db.session.execute(text("DROP INDEX uq_answer_pending"))
        for w in ("a", "b"):
            db.session.add(AnswerSubmission(user_id=uid, challenge_id=cid, writeup=w))
        db.session.commit()
        with caplog.at_level(logging.WARNING):
            run_migrations(app)
        idx = [r[1] for r in db.session.execute(text("PRAGMA index_list('answer_submissions')"))]
        assert "uq_answer_pending" not in idx
        assert db.session.scalar(text("SELECT count(*) FROM answer_submissions")) == 2  # nothing deleted
    assert "uq_answer_pending NOT created" in caplog.text


# ------------------------------------------------------------------ SQLite: wait for the lock instead of failing

def test_sqlite_busy_timeout(app):
    with app.app_context():
        assert db.session.scalar(text("PRAGMA busy_timeout")) == 5000


# ------------------------------------------------------------------ L4: strict CSP on admin file previews

def test_admin_preview_has_strict_csp(app, client, admin):
    cid = make_challenge(app, title="Manual", answer_type="manual")
    make_user(app, "player", USER_PW)
    login(client, "player", USER_PW)
    assert _send(client, cid, GOOD).status_code == 200
    client.post("/logout")
    login(client, admin, ADMIN_PW)
    with app.app_context():
        png_id = db.session.scalar(db.select(AnswerFile.id).where(AnswerFile.original_name == "shot.png"))
    r = client.get(f"/admin/answers/files/{png_id}/view")
    assert r.status_code == 200
    csp = r.headers["Content-Security-Policy"]
    assert "default-src 'none'" in csp and "sandbox" in csp and "script-src" not in csp


# ------------------------------------------------------------------ M4: warn about insecure cookies

def test_insecure_cookie_warning(tmp_path, caplog):
    with caplog.at_level(logging.WARNING):
        app = create_app(_base_cfg(tmp_path, TESTING=False, SESSION_COOKIE_SECURE=False))
    try:
        assert "SESSION_COOKIE_SECURE is off" in caplog.text
    finally:
        with app.app_context():
            db.session.remove()
            db.engine.dispose()
