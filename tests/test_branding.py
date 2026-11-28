"""Section 1: site branding."""
import json


def test_logo_and_titles(client, app):
    assert app.config["APP_NAME"] == "khazarctfdemo"
    html = client.get("/").get_data(as_text=True)
    assert 'class="brand"' in html
    assert 'brand__name">Khazar<span>Cyber Club</span>' in html  # two-line brand
    assert "<title>khazarctfdemo" in html
    assert "&copy; 2026 Khazar Cyber Club" in html
    assert "Cyber Arena" not in html
    assert "khazarctfdemo" in client.get("/login").get_data(as_text=True)


def test_credentials_csv_filename(admin_client):
    payload = json.dumps([{"display_name": "A", "username": "user1", "password": "x" * 16}])
    r = admin_client.post("/admin/credentials.csv", data={"payload": payload})
    assert r.status_code == 200
    assert 'filename="khazarctfdemo-credentials.csv"' in r.headers["Content-Disposition"]
    assert r.get_data(as_text=True).splitlines()[0] == "display_name,username,password"
