"""Section 2: written answers with file uploads and admin review."""
import gzip
import io
import re

from app.extensions import db
from app.models import AnswerFile, AnswerSubmission, Solve
from tests.conftest import ADMIN_PW, USER_PW, login, make_user
from tests.test_pages import FLAG, make_challenge, no_inline_code
from tests.test_challenge_files_flags import PNG, _zip


def _player(client, app, name="player"):
    make_user(app, name, USER_PW)
    login(client, name, USER_PW)


def _send(client, cid, files=(), writeup="my write-up"):
    data = {"writeup": writeup, "files": [(io.BytesIO(b), n) for n, b in files]}
    return client.post(f"/challenges/{cid}/answer", data=data, content_type="multipart/form-data")


GOOD = [("shot.png", PNG), ("nejdatin_ctfi.zip", _zip()), ("log.gz", gzip.compress(b"log"))]


def test_submit_with_files_and_pending_lock(app, client):
    cid = make_challenge(app, title="Manual", answer_type="manual")
    _player(client, app)
    r = _send(client, cid, GOOD)
    assert r.status_code == 200, r.get_json()
    d = r.get_json()
    assert d["ok"] and {f["name"] for f in d["answer"]["files"]} == {n for n, _ in GOOD}
    with app.app_context():
        for f in db.session.scalars(db.select(AnswerFile)):
            assert re.fullmatch(r"[0-9a-f]{32}\.bin", f.stored_name)
    # A second answer while the first is pending is refused.
    assert _send(client, cid).status_code == 409
    # The owner can download their own file.
    fid = d["answer"]["files"][0]["id"]
    assert client.get(f"/challenges/answers/files/{fid}").status_code == 200


def test_bad_answer_files_rejected(app, client):
    cid = make_challenge(app, title="Manual", answer_type="manual")
    _player(client, app)
    for name, data in [("evil.gz", b"<?php system($_GET['c']); ?>"), ("note.png", b"just text"),
                       ("shell.php", b"<?php ?>")]:
        r = _send(client, cid, [(name, data)])
        assert r.status_code == 400, name
    assert _send(client, cid, writeup="").status_code == 400  # empty
    too_many = [(f"s{i}.png", PNG) for i in range(app.config["SUBMISSION_MAX_FILES"] + 1)]
    assert _send(client, cid, too_many).status_code == 400
    with app.app_context():
        assert db.session.scalar(db.select(db.func.count(AnswerSubmission.id))) == 0
    import os
    up = app.config["UPLOAD_FOLDER"]
    assert not os.path.isdir(up) or os.listdir(up) == []


def test_answer_type_enforced(app, client):
    flag_only = make_challenge(app, title="Flag only")
    manual = make_challenge(app, title="Manual", answer_type="manual")
    both = make_challenge(app, title="Both", answer_type="both")
    _player(client, app)
    assert _send(client, flag_only).status_code == 403
    assert client.post(f"/challenges/{manual}/submit", data={"flag": FLAG}).status_code == 403
    assert client.post(f"/challenges/{both}/submit", data={"flag": FLAG}).get_json()["correct"]
    assert _send(client, both).status_code == 409  # already solved by flag


def test_approve_awards_once_and_reject_comment(app, client, admin):
    cid = make_challenge(app, title="Manual", answer_type="manual", points=300)
    _player(client, app)
    aid = _send(client, cid, GOOD).get_json()["answer"]["id"]
    fid = client.get(f"/challenges/{cid}/answers").get_json()["answers"][0]["files"][0]["id"]
    client.post("/logout")
    # Another player cannot fetch the file.
    _player(client, app, "other")
    assert client.get(f"/challenges/answers/files/{fid}").status_code == 404
    client.post("/logout")

    login(client, admin, ADMIN_PW)
    page = client.get("/admin/answers?status=pending").get_data(as_text=True)
    assert "nejdatin_ctfi.zip" in page and "shot.png" in page
    no_inline_code(page)
    with app.app_context():
        png_id = db.session.scalar(db.select(AnswerFile.id).where(AnswerFile.original_name == "shot.png"))
        zip_id = db.session.scalar(db.select(AnswerFile.id).where(AnswerFile.original_name == "nejdatin_ctfi.zip"))
    r = client.get(f"/admin/answers/files/{png_id}/view")
    assert r.status_code == 200 and r.mimetype == "image/png" and r.headers["X-Content-Type-Options"] == "nosniff"
    assert client.get(f"/admin/answers/files/{zip_id}/view").status_code == 404  # no preview for zip

    client.post(f"/admin/answers/{aid}/approve", data={"points": "250", "comment": "nice"})
    r = client.post(f"/admin/answers/{aid}/approve", data={"points": "250"}, follow_redirects=True)
    assert "already reviewed" in r.get_data(as_text=True)
    with app.app_context():
        solves = db.session.scalars(db.select(Solve).where(Solve.challenge_id == cid)).all()
        assert len(solves) == 1 and solves[0].points_awarded == 250
        assert db.session.get(AnswerSubmission, aid).status == "approved"

    # Reject flow: a second challenge, comment visible to the player.
    cid2 = make_challenge(app, title="Manual 2", answer_type="manual")
    client.post("/logout")
    login(client, "other", USER_PW)
    aid2 = _send(client, cid2).get_json()["answer"]["id"]
    client.post("/logout")
    login(client, admin, ADMIN_PW)
    client.post(f"/admin/answers/{aid2}/reject", data={"comment": "Need more detail"})
    client.post("/logout")
    login(client, "other", USER_PW)
    a = client.get(f"/challenges/{cid2}/answers").get_json()["answers"][0]
    assert a["status"] == "rejected" and a["comment"] == "Need more detail"
    # After a rejection the player may try again.
    assert _send(client, cid2).status_code == 200
