"""Sequential unlocking: locked CTF challenges / quiz questions never leak and are not reachable."""
import secrets
from datetime import timedelta
from pathlib import Path

import pytest

from app.extensions import db
from app.models import (AnswerSubmission, Challenge, ChallengeFile, Event, Hint, QuestionFile,
                        QuizQuestion, utcnow)
from app.security import hash_flag, new_salt
from app.services import events as event_svc
from tests.conftest import ADMIN_PW, USER_PW, login, make_user
from tests.test_pages import FLAG, no_inline_code
from tests.test_quiz import _quiz


@pytest.fixture(autouse=True)
def _fresh_tick():
    event_svc._last_tick = None
    yield
    event_svc._last_tick = None


def _store(app, data: bytes) -> str:
    name = secrets.token_hex(16) + ".bin"
    folder = Path(app.config["UPLOAD_FOLDER"])
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_bytes(data)
    return name


def _ctf(app, n=3, sequential=True, manual_first=False):
    """Active sequential CTF event with challenges SeqC1..SeqCn; each has a secret hint and a file."""
    with app.app_context():
        ev = Event(title="Seq CTF", status="active", sequential_mode=sequential,
                   started_at=utcnow(), ends_at=utcnow() + timedelta(hours=1))
        db.session.add(ev)
        ids = []
        for i in range(1, n + 1):
            salt = new_salt()
            ch = Challenge(title=f"SeqC{i}", category="Misc", difficulty="Easy", points=100,
                           description=f"secret-desc-{i}", flag_salt=salt, flag_hash=hash_flag(FLAG, salt),
                           answer_type="manual" if (manual_first and i == 1) else "flag")
            db.session.add(ch)
            db.session.flush()
            db.session.add(Hint(challenge_id=ch.id, text=f"hint-text-{i}", cost=10, position=1))
            db.session.add(ChallengeFile(challenge_id=ch.id, stored_name=_store(app, b"data"),
                                         original_name=f"seqfile{i}.txt", size=4))
            ev.challenges.append(ch)
            ids.append(ch.id)
        db.session.commit()
        return ev.id, ids


def _ids(app, cid):
    with app.app_context():
        ch = db.session.get(Challenge, cid)
        return ch.hints[0].id, ch.files[0].id


@pytest.fixture()
def player(app, client):
    make_user(app, "player", USER_PW)
    assert login(client, "player", USER_PW).status_code == 302
    return client


# ------------------------------------------------------------------ CTF

def test_locked_challenge_is_403_everywhere(app, player):
    _, (c1, c2, c3) = _ctf(app)
    h2, f2 = _ids(app, c2)
    assert player.get(f"/challenges/{c1}").status_code == 200
    for r in (player.get(f"/challenges/{c2}"),
              player.post(f"/challenges/{c2}/submit", data={"flag": FLAG}),
              player.post(f"/challenges/{c2}/hints/{h2}/unlock"),
              player.get(f"/challenges/{c2}/files/{f2}"),
              player.get(f"/challenges/{c3}")):
        assert r.status_code == 403, r.request.path
        body = r.get_data(as_text=True)
        assert "SeqC2" not in body and "hint-text-2" not in body and "seqfile2" not in body


def test_challenge_outside_event_is_404(app, player):
    _ctf(app)
    with app.app_context():
        salt = new_salt()
        ch = Challenge(title="Stray", category="Misc", difficulty="Easy", points=10,
                       description="d", flag_salt=salt, flag_hash=hash_flag(FLAG, salt))
        db.session.add(ch)
        db.session.commit()
        stray = ch.id
    assert player.get(f"/challenges/{stray}").status_code == 404


def test_list_hides_locked_titles_hints_files(app, player):
    _, (c1, c2, c3) = _ctf(app)
    html = player.get("/challenges/").get_data(as_text=True)
    no_inline_code(html)
    assert "SeqC1" in html
    for leak in ("SeqC2", "SeqC3", "secret-desc-2", "hint-text-1", "hint-text-2", "seqfile2", "seqfile3"):
        assert leak not in html, leak
    detail = player.get(f"/challenges/{c1}").get_json()
    assert detail["title"] == "SeqC1"
    assert "hint-text-1" not in str(detail)  # hint text only after unlock
    assert [f["name"] for f in detail["files"]] == ["seqfile1.txt"]


def test_solve_unlocks_next(app, player):
    _, (c1, c2, c3) = _ctf(app)
    assert player.post(f"/challenges/{c1}/submit", data={"flag": FLAG}).get_json()["correct"]
    assert player.get(f"/challenges/{c2}").status_code == 200
    assert player.get(f"/challenges/{c3}").status_code == 403
    _, f2 = _ids(app, c2)
    r = player.get(f"/challenges/{c2}/files/{f2}")
    assert r.status_code == 200


def test_reorder_changes_unlock_sequence(app, player, admin):
    ev_id, (c1, c2, c3) = _ctf(app)
    adm = app.test_client()
    assert login(adm, "admin", ADMIN_PW).status_code == 302
    r = adm.post(f"/admin/events/{ev_id}/order", data={"order": f"{c3},{c1},{c2}"})
    assert r.status_code == 302
    assert player.get(f"/challenges/{c3}").status_code == 200
    assert player.get(f"/challenges/{c1}").status_code == 403
    # Move c1 up to the top: now c1 is first.
    adm.post(f"/admin/events/{ev_id}/order", data={"challenge_id": c1, "direction": "up"})
    assert player.get(f"/challenges/{c1}").status_code == 200
    assert player.get(f"/challenges/{c3}").status_code == 403


def test_bad_order_rejected(app, admin_client):
    ev_id, (c1, c2, c3) = _ctf(app)
    admin_client.post(f"/admin/events/{ev_id}/order", data={"order": f"{c1},{c1},{c2}"})
    with app.app_context():
        from app.services.access import ordered_items
        assert [c.id for c in ordered_items(db.session.get(Event, ev_id))] == [c1, c2, c3]


def test_sequential_toggle_by_admin(app, player, admin):
    ev_id, (c1, c2, _) = _ctf(app)
    adm = app.test_client()
    login(adm, "admin", ADMIN_PW)
    assert player.get(f"/challenges/{c2}").status_code == 403
    adm.post(f"/admin/events/{ev_id}/sequential", data={"enabled": "0"})
    assert player.get(f"/challenges/{c2}").status_code == 200
    adm.post(f"/admin/events/{ev_id}/sequential", data={"enabled": "1"})
    assert player.get(f"/challenges/{c2}").status_code == 403


def test_manual_answer_unlocks_only_after_approval(app, player, admin):
    _, (c1, c2, _) = _ctf(app, manual_first=True)
    r = player.post(f"/challenges/{c1}/answer", data={"writeup": "my answer", "files": []},
                    content_type="multipart/form-data")
    assert r.status_code in (200, 302)
    assert player.get(f"/challenges/{c2}").status_code == 403  # pending is not done
    with app.app_context():
        aid = db.session.scalar(db.select(AnswerSubmission.id).filter_by(challenge_id=c1))
    assert aid
    adm = app.test_client()
    login(adm, "admin", ADMIN_PW)
    r = adm.post(f"/admin/answers/{aid}/reject", data={"comment": "no"})
    assert player.get(f"/challenges/{c2}").status_code == 403  # rejected is not done
    r = player.post(f"/challenges/{c1}/answer", data={"writeup": "better", "files": []},
                    content_type="multipart/form-data")
    with app.app_context():
        aid = db.session.scalar(db.select(AnswerSubmission.id).filter_by(challenge_id=c1, status="pending"))
    assert aid
    assert adm.post(f"/admin/answers/{aid}/approve", data={"points": "100", "comment": "ok"}).status_code == 302
    assert player.get(f"/challenges/{c2}").status_code == 200


def test_admin_sees_everything(app, admin_client):
    _, (c1, c2, c3) = _ctf(app)
    assert admin_client.get(f"/challenges/{c3}").status_code == 200


# ------------------------------------------------------------------ quiz

def _seq_quiz(app):
    ev_id, qids = _quiz(app)
    with app.app_context():
        ev = db.session.get(Event, ev_id)
        ev.sequential_mode = True
        db.session.add(Hint(question_id=qids[1], text="quiz-hint-secret", cost=1))
        db.session.add(QuestionFile(question_id=qids[1], stored_name=_store(app, b"x"),
                                    original_name="qsecret.txt", size=1))
        db.session.commit()
        hid = db.session.scalar(db.select(Hint.id).filter_by(question_id=qids[1]))
        fid = db.session.scalar(db.select(QuestionFile.id).filter_by(question_id=qids[1]))
    return ev_id, qids, hid, fid


def test_quiz_locked_question(app, player):
    ev_id, qids, hid, fid = _seq_quiz(app)
    assert player.post("/quiz/start").status_code == 302
    html = player.get("/quiz/").get_data(as_text=True)
    no_inline_code(html)
    assert "Capital of France?" in html
    for leak in ("Pick b", "Explain", "Upload proof", "quiz-hint-secret", "qsecret.txt"):
        assert leak not in html, leak
    assert player.post("/quiz/save", data={"question_id": qids[1], "value": "1"}).status_code == 403
    assert player.post(f"/quiz/hints/{hid}/unlock").status_code == 403
    assert player.get(f"/quiz/questions/{qids[1]}/files/{fid}").status_code == 403
    # Wrong answer keeps it locked; the correct one opens the next question.
    player.post("/quiz/save", data={"question_id": qids[0], "value": "london"})
    assert player.get(f"/quiz/questions/{qids[1]}/files/{fid}").status_code == 403
    player.post("/quiz/save", data={"question_id": qids[0], "value": "Paris"})
    assert player.get(f"/quiz/questions/{qids[1]}/files/{fid}").status_code == 200
    assert "Pick b" in player.get("/quiz/").get_data(as_text=True)
    assert "Explain" not in player.get("/quiz/").get_data(as_text=True)


def test_quiz_question_outside_event_404(app, player):
    ev_id, qids, hid, fid = _seq_quiz(app)
    with app.app_context():
        other = Event(title="Other quiz", status="draft", kind="quiz")
        db.session.add(other)
        db.session.flush()
        q = QuizQuestion(event_id=other.id, position=1, qtype="short", text="x", correct='["y"]', points=1)
        db.session.add(q)
        db.session.flush()
        f = QuestionFile(question_id=q.id, stored_name=_store(app, b"z"), original_name="o.txt", size=1)
        db.session.add(f)
        db.session.commit()
        qid, ofid = q.id, f.id
    player.post("/quiz/start")
    assert player.get(f"/quiz/questions/{qid}/files/{ofid}").status_code == 404
