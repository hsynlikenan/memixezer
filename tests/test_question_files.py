"""Quiz question attachments: upload validation, size limits, safe download headers,
locked/inactive blocking, admin disk usage, and smoke renders of the quiz pages."""
import gzip
import io
import tarfile
from pathlib import Path

import pytest

from app.extensions import db
from app.models import Event, Hint, QuestionFile, utcnow
from app.services import events as event_svc
from tests.conftest import USER_PW, login, make_user
from tests.test_challenge_files_flags import _zip
from tests.test_pages import no_inline_code
from tests.test_quiz import _quiz


@pytest.fixture(autouse=True)
def _fresh_tick():
    event_svc._last_tick = None
    yield
    event_svc._last_tick = None


def _tar() -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.USTAR_FORMAT) as tf:
        data = b"inside tar"
        info = tarfile.TarInfo("a.txt")
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


VALID = {
    "task.zip": _zip,
    "dump.gz": lambda: gzip.compress(b"hello gz"),
    "bundle.tar": _tar,
    "doc.pdf": lambda: b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\ntrailer\n%%EOF\n",
    "pic.png": lambda: b"\x89PNG\r\n\x1a\n" + b"\x00" * 64,
    "photo.jpg": lambda: b"\xff\xd8\xff\xe0" + b"\x00" * 64,
    "notes.txt": lambda: b"plain notes\n",
    "traffic.pcap": lambda: b"\xd4\xc3\xb2\xa1" + b"\x00" * 60,
}


def _upload(admin_client, qid, name, data):
    return admin_client.post(f"/admin/quiz/questions/{qid}/files/add",
                             data={"files": (io.BytesIO(data), name)},
                             content_type="multipart/form-data")


def _files(app, qid):
    with app.app_context():
        return [(f.id, f.original_name, f.stored_name, f.size)
                for f in db.session.scalars(db.select(QuestionFile).filter_by(question_id=qid))]


def _upload_dir(app) -> Path:
    return Path(app.config["UPLOAD_FOLDER"])


@pytest.fixture()
def player(app):
    make_user(app, "player", USER_PW)
    c = app.test_client()
    assert login(c, "player", USER_PW).status_code == 302
    return c


# ---- upload validation ------------------------------------------------------------------------

@pytest.mark.parametrize("name", sorted(VALID))
def test_allowed_types_upload(app, admin_client, name):
    _ev, qids = _quiz(app)
    data = VALID[name]()
    r = _upload(admin_client, qids[0], name, data)
    assert r.status_code == 302 and r.headers["Location"].endswith(f"/admin/quiz/questions/{qids[0]}/edit#files")
    rows = _files(app, qids[0])
    assert [(n, s) for _i, n, _st, s in rows] == [(name, len(data))]
    stored = rows[0][2]
    assert (_upload_dir(app) / stored).read_bytes() == data
    assert name not in stored  # stored under a random name, never the client's


@pytest.mark.parametrize("name,data", [
    ("evil.exe", b"MZ" + b"\x00" * 64),           # not in the allowlist
    ("run.sh", b"#!/bin/sh\necho hi\n"),          # not in the allowlist
    ("fake.png", b"just text, not a png"),        # extension / content mismatch
    ("fake.zip", b"not a zip at all"),
    ("fake.pdf", b"\x89PNG\r\n\x1a\n" + b"\x00" * 8),
    ("bin.txt", b"abc\x00\x01\x02"),              # binary disguised as text
    ("fake.pcap", b"nope" * 10),
])
def test_rejected_uploads(app, admin_client, name, data):
    _ev, qids = _quiz(app)
    before = set(p.name for p in _upload_dir(app).glob("*")) if _upload_dir(app).exists() else set()
    r = _upload(admin_client, qids[0], name, data)
    assert r.status_code == 302
    assert _files(app, qids[0]) == []
    after = set(p.name for p in _upload_dir(app).glob("*")) if _upload_dir(app).exists() else set()
    assert after == before  # nothing left on disk


def test_max_size_enforced(app, admin_client):
    _ev, qids = _quiz(app)
    app.config["QUESTION_FILE_MAX_MB"] = 1
    big = b"a" * (1024 * 1024 + 10)
    r = _upload(admin_client, qids[0], "big.txt", big)
    assert r.status_code in (302, 413)
    assert _files(app, qids[0]) == []
    ok = b"a" * (512 * 1024)
    assert _upload(admin_client, qids[0], "ok.txt", ok).status_code == 302
    assert [n for _i, n, _s, _z in _files(app, qids[0])] == ["ok.txt"]


def test_failed_batch_saves_nothing(app, admin_client):
    _ev, qids = _quiz(app)
    r = admin_client.post(f"/admin/quiz/questions/{qids[0]}/files/add",
                          data={"files": [(io.BytesIO(b"fine\n"), "a.txt"),
                                          (io.BytesIO(b"MZ\x00"), "b.exe")]},
                          content_type="multipart/form-data")
    assert r.status_code == 302
    assert _files(app, qids[0]) == []
    assert not any(_upload_dir(app).glob("*.bin"))


def test_player_cannot_upload_or_delete(app, admin_client, player):
    _ev, qids = _quiz(app)
    _upload(admin_client, qids[0], "notes.txt", b"hi\n")
    fid = _files(app, qids[0])[0][0]
    r = player.post(f"/admin/quiz/questions/{qids[0]}/files/add",
                    data={"files": (io.BytesIO(b"x\n"), "x.txt")}, content_type="multipart/form-data")
    assert r.status_code in (302, 403, 404)
    r = player.post(f"/admin/quiz/questions/{qids[0]}/files/{fid}/delete")
    assert r.status_code in (302, 403, 404)
    assert len(_files(app, qids[0])) == 1


def test_admin_delete_removes_row_and_file(app, admin_client):
    _ev, qids = _quiz(app)
    _upload(admin_client, qids[0], "notes.txt", b"bye\n")
    fid, _n, stored, _s = _files(app, qids[0])[0]
    assert (_upload_dir(app) / stored).exists()
    r = admin_client.post(f"/admin/quiz/questions/{qids[0]}/files/{fid}/delete")
    assert r.status_code == 302
    assert _files(app, qids[0]) == []
    assert not (_upload_dir(app) / stored).exists()


# ---- downloads --------------------------------------------------------------------------------

def test_download_headers(app, admin_client, player):
    _ev, qids = _quiz(app)
    data = VALID["pic.png"]()
    _upload(admin_client, qids[0], "pic.png", data)
    fid = _files(app, qids[0])[0][0]
    assert player.post("/quiz/start").status_code == 302
    r = player.get(f"/quiz/questions/{qids[0]}/files/{fid}")
    assert r.status_code == 200
    assert r.data == data
    assert r.headers["X-Content-Type-Options"] == "nosniff"
    assert r.headers["Content-Disposition"].startswith("attachment")
    assert "pic.png" in r.headers["Content-Disposition"]
    assert r.mimetype == "application/octet-stream"  # never rendered inline as image/html


def test_download_wrong_question_or_missing_404(app, admin_client, player):
    _ev, qids = _quiz(app)
    _upload(admin_client, qids[0], "notes.txt", b"hi\n")
    fid = _files(app, qids[0])[0][0]
    player.post("/quiz/start")
    assert player.get(f"/quiz/questions/{qids[1]}/files/{fid}").status_code == 404
    assert player.get(f"/quiz/questions/{qids[0]}/files/99999").status_code == 404


def test_download_blocked_when_locked(app, admin_client, player):
    ev_id, qids = _quiz(app)
    with app.app_context():
        db.session.get(Event, ev_id).sequential_mode = True
        db.session.commit()
    _upload(admin_client, qids[1], "notes.txt", b"locked secret\n")
    fid = _files(app, qids[1])[0][0]
    player.post("/quiz/start")
    r = player.get(f"/quiz/questions/{qids[1]}/files/{fid}")
    assert r.status_code == 403
    assert b"locked secret" not in r.data
    assert "notes.txt" not in player.get("/quiz/").get_data(as_text=True)
    # admins can always fetch it
    assert admin_client.get(f"/quiz/questions/{qids[1]}/files/{fid}").status_code == 200


@pytest.mark.parametrize("status", ["ended", "paused", "draft"])
def test_download_blocked_when_event_inactive(app, admin_client, player, status):
    ev_id, qids = _quiz(app)
    _upload(admin_client, qids[0], "notes.txt", b"inactive secret\n")
    fid = _files(app, qids[0])[0][0]
    player.post("/quiz/start")
    assert player.get(f"/quiz/questions/{qids[0]}/files/{fid}").status_code == 200
    with app.app_context():
        ev = db.session.get(Event, ev_id)
        if status == "paused":
            ev.paused_at = utcnow()  # pause keeps status "active"
        else:
            ev.status = status
        db.session.commit()
    event_svc._last_tick = None
    r = player.get(f"/quiz/questions/{qids[0]}/files/{fid}")
    assert r.status_code == 404
    assert b"inactive secret" not in r.data
    assert admin_client.get(f"/quiz/questions/{qids[0]}/files/{fid}").status_code == 200


def test_anonymous_cannot_download(app, admin_client, client):
    _ev, qids = _quiz(app)
    _upload(admin_client, qids[0], "notes.txt", b"anon\n")
    fid = _files(app, qids[0])[0][0]
    anon = app.test_client()
    r = anon.get(f"/quiz/questions/{qids[0]}/files/{fid}")
    assert r.status_code in (302, 401)
    assert b"anon" not in r.data


# ---- disk usage -------------------------------------------------------------------------------

def test_upload_usage_endpoint(app, admin_client, player):
    _ev, qids = _quiz(app)
    before = admin_client.get("/admin/uploads/usage.json").get_json()
    assert set(before) >= {"bytes", "files", "human"}
    a, b = VALID["traffic.pcap"](), VALID["doc.pdf"]()
    _upload(admin_client, qids[0], "traffic.pcap", a)
    _upload(admin_client, qids[0], "doc.pdf", b)
    # temp / hidden files are not counted
    (_upload_dir(app) / ".hidden").write_bytes(b"zzz")
    (_upload_dir(app) / "x.part").write_bytes(b"zzz")
    after = admin_client.get("/admin/uploads/usage.json").get_json()
    assert after["files"] == before["files"] + 2
    assert after["bytes"] == before["bytes"] + len(a) + len(b)
    assert isinstance(after["human"], str) and after["human"]
    on_disk = sum(p.stat().st_size for p in _upload_dir(app).iterdir()
                  if p.is_file() and not p.name.startswith(".") and not p.name.endswith(".part"))
    assert after["bytes"] == on_disk
    # non-admins never see it
    r = player.get("/admin/uploads/usage.json")
    assert r.status_code in (302, 403, 404)
    assert app.test_client().get("/admin/uploads/usage.json").status_code in (302, 401, 403)


def test_dashboard_shows_usage(app, admin_client):
    r = admin_client.get("/admin/")
    assert r.status_code == 200
    no_inline_code(r.get_data(as_text=True))


# ---- smoke renders ----------------------------------------------------------------------------

def test_quiz_page_smoke(app, admin_client, player):
    _ev, qids = _quiz(app)
    with app.app_context():
        db.session.add(Hint(question_id=qids[0], text="smoke-hint-secret", cost=1))
        db.session.commit()
    _upload(admin_client, qids[0], "notes.txt", b"smoke\n")
    r = player.get("/quiz/")
    assert r.status_code == 200
    no_inline_code(r.get_data(as_text=True))
    assert player.post("/quiz/start").status_code == 302
    r = player.get("/quiz/")
    assert r.status_code == 200
    html = r.get_data(as_text=True)
    no_inline_code(html)
    assert "Capital of France?" in html
    assert "notes.txt" in html
    assert "smoke-hint-secret" not in html  # hint text only after unlock


def test_quiz_question_edit_page_smoke(app, admin_client, player):
    _ev, qids = _quiz(app)
    with app.app_context():
        db.session.add(Hint(question_id=qids[0], text="edit-hint", cost=3))
        db.session.commit()
    _upload(admin_client, qids[0], "notes.txt", b"edit\n")
    for qid in qids:  # every question type renders
        r = admin_client.get(f"/admin/quiz/questions/{qid}/edit")
        assert r.status_code == 200, qid
        no_inline_code(r.get_data(as_text=True))
    html = admin_client.get(f"/admin/quiz/questions/{qids[0]}/edit").get_data(as_text=True)
    assert "edit-hint" in html and "notes.txt" in html
    assert player.get(f"/admin/quiz/questions/{qids[0]}/edit").status_code in (302, 403, 404)
