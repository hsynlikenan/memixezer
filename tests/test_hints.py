"""Atomic hint charging: one charge per hint, reward floors at 0, text only after unlock."""
import threading

import pytest

from app.extensions import db
from app.models import Event, Hint, HintUnlock, QuizQuestion, User
from app.services import events as event_svc
from app.services import scoring
from tests.conftest import ADMIN_PW, USER_PW, login, make_user
from tests.test_pages import FLAG
from tests.test_quiz import _quiz
from tests.test_sequential import _ctf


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


def _one_challenge(app, costs=(10,)):
    """Non-sequential event with one 100-point challenge and hints of the given costs."""
    ev_id, (cid,) = _ctf(app, n=1, sequential=False)
    with app.app_context():
        db.session.execute(db.delete(Hint))
        hids = []
        for i, c in enumerate(costs, start=1):
            h = Hint(challenge_id=cid, text=f"secret-hint-{i}", text_az=f"gizli-ipucu-{i}", cost=c, position=i)
            db.session.add(h)
            db.session.flush()
            hids.append(h.id)
        db.session.commit()
    return ev_id, cid, hids


def _uid(app, name="player"):
    with app.app_context():
        return db.session.scalar(db.select(User.id).filter_by(username=name))


def _unlocks(app):
    with app.app_context():
        return [(u.hint_id, u.cost_charged) for u in db.session.scalars(db.select(HintUnlock))]


def test_text_hidden_until_unlock_and_kept_after_relogin(app, player):
    ev_id, cid, (hid,) = _one_challenge(app)
    detail = player.get(f"/challenges/{cid}").get_json()
    assert detail["hints"][0]["cost"] == 10 and "text" not in detail["hints"][0]
    assert "secret-hint-1" not in player.get(f"/challenges/{cid}").get_data(as_text=True)
    assert "secret-hint-1" not in player.get("/challenges/").get_data(as_text=True)

    r = player.post(f"/challenges/{cid}/hints/{hid}/unlock")
    body = r.get_json()
    assert r.status_code == 200 and body["ok"] and body["hint"] == "secret-hint-1"
    assert body["cost"] == 10 and body["charged"] is True and body["charged_now"] == 10

    fresh = app.test_client()
    assert login(fresh, "player", USER_PW).status_code == 302
    hints = fresh.get(f"/challenges/{cid}").get_json()["hints"]
    assert hints[0]["unlocked"] is True and hints[0]["text"] == "secret-hint-1"


def test_double_click_charges_once(app, player):
    ev_id, cid, (hid,) = _one_challenge(app)
    first = player.post(f"/challenges/{cid}/hints/{hid}/unlock").get_json()
    second = player.post(f"/challenges/{cid}/hints/{hid}/unlock").get_json()
    assert first["charged"] is True and second["charged"] is False and second["charged_now"] == 0
    assert second["hint"] == "secret-hint-1"
    assert _unlocks(app) == [(hid, 10)]


def test_parallel_unlocks_charge_once(app, player):
    ev_id, cid, (hid,) = _one_challenge(app)
    n = 6
    clients = []
    for _ in range(n):
        c = app.test_client()
        assert login(c, "player", USER_PW).status_code == 302
        clients.append(c)
    barrier = threading.Barrier(n)
    results = []

    def go(c):
        barrier.wait()
        r = c.post(f"/challenges/{cid}/hints/{hid}/unlock")
        results.append((r.status_code, r.get_json()))

    threads = [threading.Thread(target=go, args=(c,)) for c in clients]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert len(results) == n
    assert all(code == 200 and body["ok"] for code, body in results), results
    assert sum(1 for _, body in results if body["charged"]) == 1
    assert _unlocks(app) == [(hid, 10)]


def test_net_reward_floors_at_zero(app, player):
    ev_id, cid, (h1, h2) = _one_challenge(app, costs=(80, 50))
    assert player.post(f"/challenges/{cid}/hints/{h1}/unlock").get_json()["cost"] == 80
    assert player.post(f"/challenges/{cid}/hints/{h2}/unlock").get_json()["cost"] == 20  # only 20 left
    assert sum(c for _, c in _unlocks(app)) == 100
    assert player.post(f"/challenges/{cid}/submit", data={"flag": FLAG}).get_json()["correct"]
    with app.app_context():
        assert scoring.user_score(_uid(app), ev_id) == 0


def test_scoreboard_reflects_hint_cost(app, player):
    ev_id, cid, (hid,) = _one_challenge(app, costs=(30,))
    player.post(f"/challenges/{cid}/hints/{hid}/unlock")
    assert player.post(f"/challenges/{cid}/submit", data={"flag": FLAG}).get_json()["correct"]
    uid = _uid(app)
    with app.app_context():
        assert scoring.user_score(uid, ev_id) == 70
        row = next(r for r in scoring.leaderboard(ev_id) if r.get("user_id", r.get("id")) == uid)
        assert row["score"] == 70


def test_hint_free_after_solve(app, player):
    ev_id, cid, (hid,) = _one_challenge(app)
    player.post(f"/challenges/{cid}/submit", data={"flag": FLAG})
    body = player.post(f"/challenges/{cid}/hints/{hid}/unlock").get_json()
    assert body["ok"] and body["cost"] == 0
    with app.app_context():
        assert scoring.user_score(_uid(app), ev_id) == 100


def test_hint_of_other_challenge_404(app, player):
    ev_id, cid, (hid,) = _one_challenge(app)
    with app.app_context():
        ev = db.session.get(Event, ev_id)
        other = ev.challenges[0]
        from app.models import Challenge
        from app.security import hash_flag, new_salt
        salt = new_salt()
        ch2 = Challenge(title="Other", category="Misc", difficulty="Easy", points=50, description="d",
                        flag_salt=salt, flag_hash=hash_flag(FLAG, salt))
        db.session.add(ch2)
        ev.challenges.append(ch2)
        db.session.commit()
        cid2 = ch2.id
        assert other.id == cid
    assert player.post(f"/challenges/{cid2}/hints/{hid}/unlock").status_code == 404
    assert _unlocks(app) == []


def test_admin_hint_unlocks_endpoint(app, player, admin):
    ev_id, cid, (hid,) = _one_challenge(app)
    player.post(f"/challenges/{cid}/hints/{hid}/unlock")
    adm = app.test_client()
    login(adm, "admin", ADMIN_PW)
    data = adm.get(f"/admin/events/{ev_id}/hint-unlocks").get_json()
    assert data["event_id"] == ev_id and len(data["unlocks"]) == 1
    row = data["unlocks"][0]
    assert row["username"] == "player" and row["hint_id"] == hid and row["cost_charged"] == 10
    assert row["item_kind"] == "challenge" and row["item_id"] == cid
    assert player.get(f"/admin/events/{ev_id}/hint-unlocks").status_code in (302, 403, 404)


def test_admin_hint_crud_and_cost_validation(app, admin_client):
    ev_id, cid, _ = _one_challenge(app, costs=())
    admin_client.post(f"/admin/challenges/{cid}/hints/add", data={"text": "bad", "cost": "-5"})
    with app.app_context():
        assert db.session.scalar(db.select(db.func.count(Hint.id))) == 0
    admin_client.post(f"/admin/challenges/{cid}/hints/add", data={"text": "good", "text_az": "yaxşı", "cost": "7"})
    with app.app_context():
        h = db.session.scalar(db.select(Hint))
        assert (h.text, h.text_az, h.cost, h.challenge_id) == ("good", "yaxşı", 7, cid)
        hid = h.id
    admin_client.post(f"/admin/hints/{hid}/edit", data={"text": "better", "cost": "-1"})
    with app.app_context():
        assert db.session.get(Hint, hid).cost == 7  # invalid edit ignored
    admin_client.post(f"/admin/hints/{hid}/edit", data={"text": "better", "cost": "3"})
    with app.app_context():
        assert (db.session.get(Hint, hid).text, db.session.get(Hint, hid).cost) == ("better", 3)
    admin_client.post(f"/admin/hints/{hid}/delete")
    with app.app_context():
        assert db.session.get(Hint, hid) is None


# ------------------------------------------------------------------ quiz hints

def _quiz_hint(app, cost=2):
    ev_id, qids = _quiz(app)
    with app.app_context():
        h = Hint(question_id=qids[0], text="quiz-secret-hint", cost=cost)
        db.session.add(h)
        db.session.commit()
        return ev_id, qids, h.id


def test_quiz_hint_needs_open_attempt(app, player):
    ev_id, qids, hid = _quiz_hint(app)
    r = player.post(f"/quiz/hints/{hid}/unlock")
    assert r.status_code == 409 and "quiz-secret-hint" not in r.get_data(as_text=True)


def test_quiz_hint_charged_once_and_shown_after_refresh(app, player):
    ev_id, qids, hid = _quiz_hint(app)
    player.post("/quiz/start")
    assert "quiz-secret-hint" not in player.get("/quiz/").get_data(as_text=True)
    a = player.post(f"/quiz/hints/{hid}/unlock").get_json()
    b = player.post(f"/quiz/hints/{hid}/unlock").get_json()
    assert a["hint"] == "quiz-secret-hint" and a["charged"] and not b["charged"]
    assert _unlocks(app) == [(hid, 2)]
    assert "quiz-secret-hint" in player.get("/quiz/").get_data(as_text=True)


def test_quiz_hint_cost_reduces_score(app, player):
    ev_id, qids, hid = _quiz_hint(app, cost=9)  # question is worth 5: floor at 0
    player.post("/quiz/start")
    assert player.post(f"/quiz/hints/{hid}/unlock").get_json()["cost"] == 5
    player.post("/quiz/save", data={"question_id": qids[0], "value": "paris"})
    player.post("/quiz/submit")
    with app.app_context():
        assert scoring.user_score(_uid(app), ev_id) == 0  # 5 − 5, never negative
