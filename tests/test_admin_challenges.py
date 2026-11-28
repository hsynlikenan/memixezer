"""Section 4: challenge CRUD with multiple flags, preview, import/export, TEST accounts and dry runs."""
import csv
import html
import io
import json
import re

from app.extensions import db
from app.models import Challenge, Event, Solve, Submission, User
from app.security import hash_flag, new_salt
from app.services import scoring

from tests.conftest import USER_PW, login, make_user
from tests.test_pages import no_inline_code

FLAG = "flag{Admin_Test}"


def _event(title="E", status="draft", **kw):
    ev = Event(title=title, status=status, **kw)
    db.session.add(ev)
    db.session.flush()
    return ev


def _challenge(title="C1", points=100):
    salt = new_salt()
    ch = Challenge(title=title, category="Web", difficulty="Easy", points=points,
                   description="d", flag_salt=salt, flag_hash=hash_flag(FLAG, salt))
    db.session.add(ch)
    db.session.flush()
    return ch


def _new(admin_client, **over):
    data = {"title": "Multi", "category": "Crypto", "difficulty": "Easy", "points": "150",
            "description": "desc", "flag": FLAG, "more_flags": "flag{two}\n\nflag{THREE}\n",
            "hint": "look closer", "is_visible": "y"}
    data.update(over)
    return admin_client.post("/admin/challenges/new", data=data)


def test_create_with_multiple_flags_and_events(app, admin_client):
    with app.app_context():
        e1, e2 = _event("Open"), _event("Other")
        db.session.commit()
        e1_id, e2_id = e1.id, e2.id
    r = _new(admin_client, events=[str(e1_id)])
    assert r.status_code == 302
    with app.app_context():
        ch = db.session.scalar(db.select(Challenge).where(Challenge.title == "Multi"))
        assert ch.extra_flag_count == 2 and ch.hint == "look closer"
        assert "flag{two}" not in (ch.extra_flags or "")  # stored hashed only
        assert ch.check_flag(FLAG) and ch.check_flag("flag{two}") and ch.check_flag("flag{THREE}")
        assert not ch.check_flag("flag{three}")  # case-sensitive by default
        assert not ch.check_flag("nope")
        assert [e.id for e in db.session.get(Event, e1_id).challenges] == [ch.id]
        assert db.session.get(Event, e2_id).challenges == []
        cid = ch.id
    # Edit: move to the other event, keep flags (blank fields keep current).
    r = admin_client.post(f"/admin/challenges/{cid}/edit", data={
        "title": "Multi", "category": "Crypto", "difficulty": "Easy", "points": "150",
        "flag": "", "more_flags": "", "events": [str(e2_id)], "is_visible": "y"})
    assert r.status_code == 302
    with app.app_context():
        ch = db.session.get(Challenge, cid)
        assert ch.check_flag(FLAG) and ch.check_flag("flag{two}")
        assert db.session.get(Event, e1_id).challenges == []
        assert [c.id for c in db.session.get(Event, e2_id).challenges] == [cid]


def test_case_insensitive_flags(app, admin_client):
    assert _new(admin_client, case_insensitive="y").status_code == 302
    with app.app_context():
        ch = db.session.scalar(db.select(Challenge).where(Challenge.title == "Multi"))
        assert ch.check_flag(FLAG.upper()) and ch.check_flag("FLAG{three}")
        cid = ch.id
    # Switching sensitivity without re-entering the flag is refused.
    r = admin_client.post(f"/admin/challenges/{cid}/edit", data={
        "title": "Multi", "category": "Crypto", "difficulty": "Easy", "points": "150", "flag": ""})
    assert r.status_code == 200 and b"Re-enter the flag" in r.data


def test_new_requires_flag_and_valid_category(app, admin_client):
    r = _new(admin_client, flag="")
    assert r.status_code == 200 and b"Flag is required." in r.data
    r = _new(admin_client, category="Nope")
    assert r.status_code == 200
    with app.app_context():
        assert db.session.scalar(db.select(db.func.count(Challenge.id))) == 0


def test_preview_records_nothing(app, admin_client):
    with app.app_context():
        cid = _challenge().id
        db.session.commit()
    page = admin_client.get(f"/admin/challenges/{cid}/preview")
    assert page.status_code == 200
    no_inline_code(page.get_data(as_text=True))
    ok = admin_client.post(f"/admin/challenges/{cid}/preview/check", data={"flag": FLAG}).json
    bad = admin_client.post(f"/admin/challenges/{cid}/preview/check", data={"flag": "x"}).json
    assert ok["correct"] is True and ok["points"] == 0
    assert bad["correct"] is False
    with app.app_context():
        assert db.session.scalar(db.select(db.func.count(Submission.id))) == 0
        assert db.session.scalar(db.select(db.func.count(Solve.id))) == 0


def test_preview_requires_admin(app, client):
    with app.app_context():
        cid = _challenge().id
        db.session.commit()
    make_user(app, "pp", USER_PW)
    login(client, "pp", USER_PW)
    assert client.get(f"/admin/challenges/{cid}/preview").status_code == 403
    assert client.post(f"/admin/challenges/{cid}/preview/check", data={"flag": FLAG}).status_code == 403


def test_export_has_no_plaintext_and_guards_formulas(app, admin_client):
    _new(admin_client, title="=HYPERLINK(\"http://x\")")
    j = admin_client.get("/admin/challenges/export?fmt=json")
    assert j.status_code == 200 and "attachment" in j.headers["Content-Disposition"]
    body = j.get_data(as_text=True)
    assert FLAG not in body and "flag{two}" not in body
    rec = json.loads(body)["challenges"][0]
    assert rec["pepper_id"] and rec["flag_hash"] and rec["flag_salt"]
    c = admin_client.get("/admin/challenges/export?fmt=csv")
    text = c.get_data(as_text=True)
    assert FLAG not in text
    rows = list(csv.DictReader(io.StringIO(text)))
    assert not rows[0]["title"].startswith("=")
    assert admin_client.get("/admin/challenges/export?fmt=xml").status_code == 400


def _upload(admin_client, name, content: str):
    return admin_client.post("/admin/challenges/import", data={
        "file": (io.BytesIO(content.encode()), name)}, content_type="multipart/form-data")


def _payload(resp) -> str:
    m = re.search(r'name="payload" value="([^"]*)"', resp.get_data(as_text=True))
    assert m, "no payload in report"
    return html.unescape(m.group(1))


def test_import_round_trip(app, admin_client):
    _new(admin_client)
    exported = admin_client.get("/admin/challenges/export?fmt=json").get_data(as_text=True)
    # Wipe and re-import: hashed flags must still work afterwards.
    with app.app_context():
        db.session.execute(db.delete(Challenge))
        db.session.commit()
    r = _upload(admin_client, "c.json", exported)
    assert r.status_code == 200
    no_inline_code(r.get_data(as_text=True))
    r = admin_client.post("/admin/challenges/import/confirm", data={"payload": _payload(r)})
    assert r.status_code == 302
    with app.app_context():
        ch = db.session.scalar(db.select(Challenge).where(Challenge.title == "Multi"))
        assert ch.check_flag(FLAG) and ch.check_flag("flag{two}") and ch.hint == "look closer"


def test_import_csv_create_and_update(app, admin_client):
    content = ("title,category,difficulty,points,description,flag\n"
               "Alpha,Linux,Easy,50,first,flag{a}\n"
               "Beta,Networking,Hard,300,second,flag{b}\n")
    r = _upload(admin_client, "c.csv", content)
    assert r.status_code == 200
    admin_client.post("/admin/challenges/import/confirm", data={"payload": _payload(r)})
    # Second import updates Alpha by title (case-insensitive) without needing the flag again.
    r = _upload(admin_client, "c.csv", "title,category,points\nalpha,Linux,75\n")
    admin_client.post("/admin/challenges/import/confirm", data={"payload": _payload(r)})
    with app.app_context():
        rows = db.session.scalars(db.select(Challenge).order_by(Challenge.title)).all()
        assert [c.title for c in rows] == ["Alpha", "Beta"]
        assert rows[0].points == 75 and rows[0].check_flag("flag{a}")


def test_import_validation_report(app, admin_client):
    content = ("title,category,points,flag\n"
               ",Web,100,flag{x}\n"
               "Dup,Web,100,flag{x}\n"
               "dup,Web,100,flag{x}\n"
               "BadCat,Cooking,100,flag{x}\n"
               "NoFlag,Web,100,\n"
               "BadPts,Web,abc,flag{x}\n")
    r = _upload(admin_client, "c.csv", content)
    text = html.unescape(r.get_data(as_text=True))
    for msg in ("Title is required.", "Duplicate title in this file.", "Category must be one of",
                "A flag (or flag_salt + flag_hash) is required", "Points must be a whole number"):
        assert msg in text, msg
    # A tampered payload is re-validated on confirm.
    r = admin_client.post("/admin/challenges/import/confirm",
                          data={"payload": json.dumps([{"title": "X", "category": "Bogus", "points": 1}])})
    assert r.status_code == 200
    with app.app_context():
        assert db.session.scalar(db.select(db.func.count(Challenge.id))) == 0


def test_import_rejects_garbage(admin_client):
    r = _upload(admin_client, "c.json", "{not json")
    assert r.status_code == 200 and b"import" in r.data.lower()
    r = admin_client.post("/admin/challenges/import/confirm", data={"payload": "[]"}, follow_redirects=True)
    assert b"Nothing to import." in r.data


def test_admin_challenge_pages_have_no_inline_code(app, admin_client):
    for url in ("/admin/challenges", "/admin/challenges/new", "/admin/challenges/import", "/admin/users"):
        r = admin_client.get(url)
        assert r.status_code == 200, url
        no_inline_code(r.get_data(as_text=True))


def test_test_accounts_create_and_wipe(app, admin_client):
    r = admin_client.post("/admin/users/test/create", data={"count": "3"})
    assert r.status_code == 200 and b"test-1" in r.data
    assert admin_client.post("/admin/users/test/create", data={"count": "999"}).status_code == 302
    with app.app_context():
        tests = db.session.scalars(db.select(User).where(User.is_test.is_(True))).all()
        assert sorted(u.username for u in tests) == ["test-1", "test-2", "test-3"]
        assert all(not u.must_change_password for u in tests)
        real = _event("Real", "active")
        dry = _event("Dry", "draft", is_dry_run=True)
        ch = _challenge()
        t1 = tests[0]
        for ev in (real, dry):
            db.session.add(Solve(user_id=t1.id, challenge_id=ch.id, event_id=ev.id, points_awarded=100))
            db.session.add(Submission(user_id=t1.id, challenge_id=ch.id, event_id=ev.id, submitted="x", is_correct=True))
        db.session.commit()
        assert scoring.leaderboard(real.id) == []
        assert [e["user_id"] for e in scoring.leaderboard(dry.id)] == [t1.id]
    page = admin_client.get("/admin/users").get_data(as_text=True)
    assert "badge--test" in page and "Wipe 3 TEST accounts" in page
    assert admin_client.post("/admin/users/test/wipe").status_code == 302
    with app.app_context():
        assert db.session.scalar(db.select(db.func.count(User.id)).where(User.is_test.is_(True))) == 0
        assert db.session.scalar(db.select(db.func.count(Solve.id))) == 0
        assert db.session.scalar(db.select(db.func.count(Submission.id))) == 0
        assert db.session.scalar(db.select(db.func.count(User.id)).where(User.role == "admin")) == 1


def test_test_accounts_hidden_from_home_count(app, admin_client, client):
    make_user(app, "realplayer", USER_PW)

    def players():
        html_ = client.get("/").get_data(as_text=True)
        return re.search(r'data-count="(\d+)">\d+</div><div class="stat__label">Players', html_).group(1)
    assert players() == "1"
    admin_client.post("/admin/users/test/create", data={"count": "2"})
    assert players() == "1"
