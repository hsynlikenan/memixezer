"""Throwaway QA server: fresh SQLite DB, demo data, an admin, one running event. Never touches instance/ctf.db."""
import os
import sys
import tempfile
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)

PORT = int(os.environ.get("QA_PORT", "5077"))
db_dir = Path(tempfile.mkdtemp(prefix="ctf-qa-"))
os.environ["DATABASE_URL"] = "sqlite:///" + (db_dir / "qa.db").as_posix()
os.environ.setdefault("SECRET_KEY", "qa-secret-key-0123456789abcdef")
os.environ.setdefault("FLAG_PEPPER", "qa-pepper-0123456789abcdef")

import seed  # noqa: E402

seed.main()

from app import create_app  # noqa: E402
from app.extensions import db  # noqa: E402
from app.models import Challenge, Event, User, utcnow  # noqa: E402
from app.security import hash_password  # noqa: E402
from app.services import events  # noqa: E402

app = create_app({"RATELIMIT_ENABLED": False})
with app.app_context():
    if not User.query.filter_by(username="admin").first():
        db.session.add(User(username="admin", display_name="QA Admin", role="admin",
                            password_hash=hash_password("Adm1n-Str0ng-Pass!"), must_change_password=False))
    ch = Challenge.query.filter_by(title="Sanity Check").first()
    if ch is not None:
        ch.title_az = "Ağıl yoxlaması: İşıqlı çöl üçün şəkər"
        ch.description_az = "Xoş gəldiniz! Hər şeyin işlədiyini yoxlamaq üçün bayrağı göndərin."
    db.session.commit()
    if events.active_event() is None:
        ev = Event.query.order_by(Event.id).first()
        if ev is None:
            ev = Event(title="QA Event", status="draft")
            db.session.add(ev)
            db.session.flush()
        ev.ends_at = utcnow() + timedelta(days=2, hours=3)
        events.start(ev)
        db.session.commit()

print(f"QA server ready on http://127.0.0.1:{PORT}", flush=True)
app.run(host="127.0.0.1", port=PORT, debug=False, use_reloader=False, threaded=True)
