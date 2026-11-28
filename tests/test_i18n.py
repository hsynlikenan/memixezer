import json
import re
from pathlib import Path

from app import i18n

ROOT = Path(i18n.__file__).resolve().parent


def _source_keys():
    keys = set()
    for sub, pat in (("templates", "*.html"), ("static/js", "*.js"), (".", "*.py"), ("blueprints", "*.py"), ("services", "*.py")):
        for p in (ROOT / sub).glob(pat):
            keys |= i18n.extract_keys(p.read_text(encoding="utf-8"))
    return keys


def test_catalog_has_every_key():
    cat = json.loads(i18n.CATALOG_PATH.read_text(encoding="utf-8"))
    missing = sorted(k for k in _source_keys() if k not in cat and k != "...")
    # dynamic keys (t(variable)) are not extracted, so only literal keys are checked
    assert not missing, missing


def test_placeholders_match():
    cat = json.loads(i18n.CATALOG_PATH.read_text(encoding="utf-8"))
    ph = re.compile(r"\{(\w+)\}")
    for k, v in cat.items():
        assert set(ph.findall(k)) == set(ph.findall(v)), k


def test_default_is_english(client):
    html = client.get("/").get_data(as_text=True)
    assert '<html lang="en"' in html


def test_accept_language_az(client):
    html = client.get("/", headers={"Accept-Language": "az,en;q=0.5"}).get_data(as_text=True)
    assert '<html lang="az"' in html


def test_cookie_switch_and_persist(client):
    r = client.get("/lang/az?next=/scoreboard")
    assert r.status_code == 302 and r.headers["Location"].endswith("/scoreboard")
    assert "lang=az" in r.headers["Set-Cookie"]
    assert '<html lang="az"' in client.get("/").get_data(as_text=True)
    client.get("/lang/en")
    assert '<html lang="en"' in client.get("/").get_data(as_text=True)


def test_cookie_beats_header(client):
    client.get("/lang/en")
    html = client.get("/", headers={"Accept-Language": "az"}).get_data(as_text=True)
    assert '<html lang="en"' in html


def test_unsafe_next_ignored(client):
    for bad in ("//evil.example", "https://evil.example", "/\evil"):
        r = client.get("/lang/az", query_string={"next": bad})
        assert r.status_code == 302
        assert "evil" not in r.headers["Location"]


def test_unknown_lang_sets_no_cookie(client):
    r = client.get("/lang/xx")
    assert "Set-Cookie" not in r.headers


def test_js_bundle(client):
    r = client.get("/i18n/az.js")
    assert r.status_code == 200 and "javascript" in r.mimetype
    body = r.get_data(as_text=True)
    assert "window.I18N=" in body and "Yoxlanılır" in body or "window.t=" in body
    assert client.get("/i18n/fr.js").status_code == 404


def test_upper_and_localized(app):
    with app.test_request_context("/", headers={"Accept-Language": "az"}):
        from flask import g
        g.lang = "az"
        assert i18n.upper("iıs") == "İIS"
        obj = type("O", (), {"title": "Hi", "title_az": "Salam"})()
        assert i18n.localized(obj, "title") == "Salam"
        obj.title_az = ""
        assert i18n.localized(obj, "title") == "Hi"
    with app.test_request_context("/"):
        from flask import g
        g.lang = "en"
        assert i18n.upper("iı") == "II"
        assert i18n.t("Scoreboard") == "Scoreboard"


def test_az_page_translated(client):
    client.get("/lang/az")
    html = client.get("/login").get_data(as_text=True)
    assert 'lang="az"' in html
    assert "Sign in" not in html
