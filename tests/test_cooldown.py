"""10-second submit cooldown (app/ratelimit.py): atomic in SQLite, 429 + Retry-After, per user / per IP."""
import io
import threading
import time

import pytest
from sqlalchemy import text

from app import create_app
from app.extensions import db
from app.ratelimit import hit, refund, remaining
from tests.conftest import USER_PW, login, make_user
from tests.test_pages import FLAG, make_challenge

XHR = {"X-Requested-With": "XMLHttpRequest"}


@pytest.fixture()
def cd_app(app):
    app.config["SUBMIT_COOLDOWN_ENABLED"] = True
    app.config["SUBMIT_COOLDOWN_SECONDS"] = 10
    return app


@pytest.fixture()
def player(cd_app):
    c = cd_app.test_client()
    make_user(cd_app, "player", USER_PW)
    # Successful login refunds the IP slot, so this does not cool anything down.
    assert login(c, "player", USER_PW).status_code == 302
    return c


def _rows(app):
    with app.app_context():
        return dict(db.session.execute(text("SELECT key, last_at FROM rate_limits")).all())


def test_parallel_hits_exactly_one_allowed(cd_app):
    """Race: N threads, separate connections, same key at the same moment -> exactly one wins."""
    n = 12
    barrier = threading.Barrier(n)
    results, errors = [], []

    def worker():
        try:
            with cd_app.app_context():
                barrier.wait()
                results.append(hit("u:1:flag"))
                db.session.remove()
        except Exception as e:  # pragma: no cover - surfaced by the assert below
            errors.append(e)

    threads = [threading.Thread(target=worker) for _ in range(n)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert not errors, errors
    assert len(results) == n
    assert results.count(0) == 1
    assert all(1 <= w <= 10 for w in results if w)


def test_window_expiry_and_refund(cd_app):
    cd_app.config["SUBMIT_COOLDOWN_SECONDS"] = 1
    with cd_app.app_context():
        assert hit("k") == 0
        assert hit("k") == 1 and remaining("k") == 1
        time.sleep(1.05)
        assert remaining("k") == 0 and hit("k") == 0
        refund("k")
        assert remaining("k") == 0 and hit("k") == 0
        assert hit("other") == 0  # keys are independent


def test_disabled_is_noop(app):
    with app.app_context():
        assert hit("k") == 0 and hit("k") == 0


def test_flag_submit_429_retry_after_json(cd_app, player):
    cid = make_challenge(cd_app, title="One")
    cid2 = make_challenge(cd_app, title="Two")
    r = player.post(f"/challenges/{cid}/submit", data={"flag": "CTF{wrong}"}, headers=XHR)
    assert r.status_code == 200 and r.get_json()["correct"] is False
    # Even the right flag, even on another challenge: the slot is per user, not per challenge.
    r = player.post(f"/challenges/{cid2}/submit", data={"flag": FLAG}, headers=XHR)
    assert r.status_code == 429
    wait = int(r.headers["Retry-After"])
    assert 1 <= wait <= 10
    d = r.get_json()
    assert d["ok"] is False and d["correct"] is False and d["retry_after"] == wait
    assert str(wait) in d["message"]


def test_message_is_translated(cd_app, player):
    cid = make_challenge(cd_app)
    player.post(f"/challenges/{cid}/submit", data={"flag": "x"}, headers=XHR)
    player.set_cookie("lang", "az")
    r = player.post(f"/challenges/{cid}/submit", data={"flag": "x"}, headers=XHR)
    assert r.status_code == 429
    assert "saniyə gözləyin" in r.get_json()["message"]


def test_cooldown_is_per_user(cd_app, player):
    cid = make_challenge(cd_app)
    assert player.post(f"/challenges/{cid}/submit", data={"flag": "x"}, headers=XHR).status_code == 200
    other = cd_app.test_client()
    make_user(cd_app, "other", USER_PW)
    assert login(other, "other", USER_PW).status_code == 302
    assert other.post(f"/challenges/{cid}/submit", data={"flag": "x"}, headers=XHR).status_code == 200
    assert player.post(f"/challenges/{cid}/submit", data={"flag": "x"}, headers=XHR).status_code == 429


def test_answer_submit_cooldown(cd_app, player):
    cid = make_challenge(cd_app, title="Manual", answer_type="manual")
    r = player.post(f"/challenges/{cid}/answer", data={"writeup": ""}, headers=XHR)
    assert r.status_code == 400  # invalid, but the slot is still used
    r = player.post(f"/challenges/{cid}/answer", data={"writeup": "ok"}, headers=XHR)
    assert r.status_code == 429 and "Retry-After" in r.headers


def test_html_fallback_profile_and_password(cd_app, player):
    r = player.post("/profile", data={"display_name": "NewName"})
    assert r.status_code == 302
    r = player.post("/profile", data={"display_name": "Again"})
    assert r.status_code == 429 and "Retry-After" in r.headers
    html = r.data.decode()
    assert "Please wait" in html and 'name="display_name"' in html  # same page, flashed message
    assert 'data-cooldown="' in html

    r = player.post("/change-password", data={"current_password": "wrong", "new_password": "x",
                                               "confirm": "x"})
    assert r.status_code == 200
    r = player.post("/change-password", data={"current_password": "wrong", "new_password": "x",
                                               "confirm": "x"})
    assert r.status_code == 429 and "Please wait" in r.data.decode()


def test_get_is_never_limited(cd_app, player):
    player.post("/profile", data={"display_name": "NewName"})
    assert player.get("/profile").status_code == 200


def test_quiz_scopes_and_autosave_exempt(cd_app, player):
    from tests.test_quiz import _quiz
    _, (q_short, _, _, q_file) = _quiz(cd_app)
    assert player.post("/quiz/start").status_code == 302
    # Autosave is exempt: many saves in a row all work.
    for v in ("a", "b", "c"):
        assert player.post("/quiz/save", data={"question_id": q_short, "value": v}).status_code == 200
    assert player.post(f"/quiz/hint/{q_short}").status_code == 200
    r = player.post(f"/quiz/hint/{q_short}", headers={"Accept": "application/json"})
    assert r.status_code == 429 and r.get_json()["retry_after"] >= 1
    png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
    up = lambda: player.post(f"/quiz/file/{q_file}", data={"file": (io.BytesIO(png), "p.png")},  # noqa: E731
                             content_type="multipart/form-data")
    assert up().status_code == 200
    assert up().status_code == 429
    assert player.post("/quiz/submit", data={"_full": "1"}).status_code == 302
    assert player.post("/quiz/submit", data={"_full": "1"}).status_code == 429


def test_login_per_ip_and_refund(cd_app):
    make_user(cd_app, "player", USER_PW)
    c = cd_app.test_client()
    assert login(c, "player", "bad-password").status_code == 200
    r = login(c, "player", USER_PW)
    assert r.status_code == 429 and "Retry-After" in r.headers
    assert 'name="password"' in r.data.decode()  # the login page again, with the message
    # Another IP is not affected.
    c2 = cd_app.test_client()
    assert login(c2, "player", USER_PW, environ_base={"REMOTE_ADDR": "10.0.0.2"}).status_code == 302
    # A successful login frees that IP's slot again.
    assert "ip:10.0.0.2:login" not in _rows(cd_app)


def test_countdown_rendered_on_button(cd_app, player):
    cid = make_challenge(cd_app)
    html = player.get("/challenges/").data.decode()
    assert 'name="submit-cooldown" content="10"' in html
    assert 'data-cooldown="0"' in html and "js/cooldown.js" in html
    player.post(f"/challenges/{cid}/submit", data={"flag": "x"}, headers=XHR)
    html = player.get("/challenges/").data.decode()
    import re
    vals = [int(v) for v in re.findall(r'data-cooldown="(\d+)"', html)]
    assert any(1 <= v <= 10 for v in vals)


def test_proxyfix_uses_rightmost_forwarded_for(tmp_path):
    app = create_app({
        "TESTING": True, "SECRET_KEY": "test-secret-key-0123456789", "FLAG_PEPPER": "test-pepper-0123456789",
        "SQLALCHEMY_DATABASE_URI": f"sqlite:///{tmp_path / 'p.db'}", "WTF_CSRF_ENABLED": False,
        "RATELIMIT_ENABLED": False, "SUBMIT_COOLDOWN_ENABLED": True, "TRUSTED_PROXY_COUNT": 1,
        "UPLOAD_FOLDER": str(tmp_path / "uploads")})
    try:
        c = app.test_client()
        # The attacker controls the left part; the trusted proxy appends the real address.
        login(c, "nobody", "x", headers={"X-Forwarded-For": "1.1.1.1, 203.0.113.7"})
        assert "ip:203.0.113.7:login" in _rows(app)
        r = login(c, "nobody", "x", headers={"X-Forwarded-For": "8.8.8.8, 203.0.113.7"})
        assert r.status_code == 429  # spoofing a new left value does not get a fresh slot
    finally:
        with app.app_context():
            db.session.remove()
            db.engine.dispose()
