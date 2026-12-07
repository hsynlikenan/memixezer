"""Section 1/1b: several files per challenge and multiple flags (any / all mode)."""
import gzip
import hashlib
import io
import re
import tarfile
import zipfile

from app.extensions import db
from app.models import Challenge, ChallengeFile, FlagProgress, Solve
from tests.conftest import USER_PW, login, make_user
from tests.test_pages import FLAG, make_challenge

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


def _zip() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("readme.txt", "hello")
    return buf.getvalue()


def _targz() -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        data = b"variant A"
        info = tarfile.TarInfo("a.txt")
        info.size = len(data)
        tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _form(**over):
    data = {"title": "Files", "category": "Misc", "difficulty": "Easy", "points": "100",
            "description": "d", "flag": "kloppo", "more_flags": "nejdat\nkenan",
            "case_insensitive": "y", "flag_mode": "any", "answer_type": "flag", "is_visible": "y"}
    data.update(over)
    return data


def _player(client, app):
    make_user(app, "player", USER_PW)
    login(client, "player", USER_PW)


def test_multi_file_upload_and_download(app, admin_client):
    zipped, targz = _zip(), _targz()
    files = [(io.BytesIO(PNG), "shot.png"), (io.BytesIO(zipped), "nejdatin_ctfi.zip"),
             (io.BytesIO(targz), "imtahan_variant_A.tar.gz")]
    r = admin_client.post("/admin/challenges/new", data={**_form(), "files": files},
                          content_type="multipart/form-data")
    assert r.status_code == 302, r.get_data(as_text=True)[:500]
    with app.app_context():
        ch = db.session.scalar(db.select(Challenge).where(Challenge.title == "Files"))
        rows = {f.original_name: f for f in ch.files}
        assert set(rows) == {"shot.png", "nejdatin_ctfi.zip", "imtahan_variant_A.tar.gz"}
        for f in rows.values():
            assert re.fullmatch(r"[0-9a-f]{32}\.bin", f.stored_name)
        assert rows["nejdatin_ctfi.zip"].sha256 == hashlib.sha256(zipped).hexdigest()
        cid, fid = ch.id, rows["imtahan_variant_A.tar.gz"].id
        from app.models import Event
        ev = Event(title="Live", status="active")
        ev.challenges.append(ch)
        db.session.add(ev)
        db.session.commit()
    # The edit page lists the files with a delete form.
    page = admin_client.get(f"/admin/challenges/{cid}/edit").get_data(as_text=True)
    assert "imtahan_variant_A.tar.gz" in page and f"/files/{fid}/delete" in page
    # A player sees the files and downloads identical bytes under the original name.
    admin_client.post("/logout")
    _player(admin_client, app)
    d = admin_client.get(f"/challenges/{cid}").get_json()
    assert {f["name"] for f in d["files"]} == {"shot.png", "nejdatin_ctfi.zip", "imtahan_variant_A.tar.gz"}
    r = admin_client.get(f"/challenges/{cid}/files/{fid}")
    assert r.status_code == 200 and r.data == targz
    assert "imtahan_variant_A.tar.gz" in r.headers["Content-Disposition"]
    assert admin_client.get(f"/challenges/{cid}/files/99999").status_code == 404


def test_bad_uploads_rejected(app, admin_client):
    for name, data in [("evil.gz", b"<?php system($_GET['c']); ?>"), ("note.png", b"just text"),
                       ("shell.php", b"<?php ?>"), ("fake.tar.gz", gzip.compress(b"not a tar"))]:
        r = admin_client.post("/admin/challenges/new",
                              data={**_form(title=f"Bad {name}"), "files": [(io.BytesIO(data), name)]},
                              content_type="multipart/form-data")
        assert r.status_code == 200, name  # form re-rendered with the error
        with app.app_context():
            assert db.session.scalar(db.select(Challenge).where(Challenge.title == f"Bad {name}")) is None
            assert db.session.scalar(db.select(db.func.count(ChallengeFile.id))) == 0
    upload_dir = app.config["UPLOAD_FOLDER"]
    import os
    assert not os.path.isdir(upload_dir) or os.listdir(upload_dir) == []


def test_flag_admin_routes(app, admin_client):
    cid = make_challenge(app, title="Flags")
    r = admin_client.post(f"/admin/challenges/{cid}/flags/add", data={"value": "flag{second}"})
    assert r.status_code == 302
    with app.app_context():
        ch = db.session.get(Challenge, cid)
        assert ch.flag_count == 2 and ch.match_flag("flag{second}") == 1
    admin_client.post(f"/admin/challenges/{cid}/flags/1/replace", data={"value": "flag{new}"})
    with app.app_context():
        ch = db.session.get(Challenge, cid)
        assert ch.match_flag("flag{second}") is None and ch.match_flag("flag{new}") == 1
    admin_client.post(f"/admin/challenges/{cid}/flags/0/delete")
    with app.app_context():
        ch = db.session.get(Challenge, cid)
        assert ch.flag_count == 1 and not ch.check_flag(FLAG) and ch.check_flag("flag{new}")
    # The last flag cannot be deleted.
    admin_client.post(f"/admin/challenges/{cid}/flags/0/delete")
    with app.app_context():
        assert db.session.get(Challenge, cid).flag_count == 1
    page = admin_client.get(f"/admin/challenges/{cid}/edit").get_data(as_text=True)
    assert "flag{new}" not in page  # values are never shown


def _setup_flags(app, mode):
    cid = make_challenge(app, title="Multi", points=200, case_insensitive=True, flag_mode=mode)
    with app.app_context():
        ch = db.session.get(Challenge, cid)
        ch.set_flag_list(["kloppo", "nejdat", "kenan"])
        db.session.commit()
    return cid


def _send(client, cid, flag):
    return client.post(f"/challenges/{cid}/submit", data={"flag": flag}).get_json()


def test_any_mode_each_flag_and_normalisation(app, client):
    cid = _setup_flags(app, "any")
    _player(client, app)
    assert _send(client, cid, "wrongflag")["correct"] is False
    for flag in ("kloppo", "nejdat", "kenan", "KLOPPO", " kenan "):
        d = _send(client, cid, flag)
        assert d["correct"] is True and d["points"] == 200, flag
        with app.app_context():
            db.session.execute(db.delete(Solve).where(Solve.challenge_id == cid))
            db.session.commit()


def test_all_mode_awards_once(app, client):
    cid = _setup_flags(app, "all")
    _player(client, app)
    d = _send(client, cid, "kloppo")
    assert d["partial"] and d["progress"] == 1 and d["total"] == 3 and d["points"] == 0
    assert client.get(f"/challenges/{cid}").get_json()["flag_found"] == 1
    d = _send(client, cid, "KLOPPO")
    assert d["progress"] == 1 and d["points"] == 0  # the same flag twice counts once
    assert _send(client, cid, "wrong")["correct"] is False
    assert _send(client, cid, "nejdat")["progress"] == 2
    d = _send(client, cid, " kenan ")
    assert d["correct"] and d["points"] == 200 and "partial" not in d
    assert _send(client, cid, "kenan")["points"] == 0  # already solved
    with app.app_context():
        assert db.session.scalar(db.select(db.func.count(Solve.id)).where(Solve.challenge_id == cid)) == 1
        assert db.session.scalar(db.select(db.func.count(FlagProgress.id))) == 3


def test_manual_only_challenge_refuses_flags(app, client):
    cid = make_challenge(app, title="Manual", answer_type="manual")
    _player(client, app)
    r = client.post(f"/challenges/{cid}/submit", data={"flag": FLAG})
    assert r.status_code == 403 and r.get_json()["correct"] is False
