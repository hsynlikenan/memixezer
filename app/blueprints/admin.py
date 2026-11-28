import json
import secrets
from functools import wraps
from pathlib import Path

from ..i18n import t
from flask import (Blueprint, Response, abort, current_app, flash, jsonify, redirect,
                   render_template, request, url_for)
from flask_login import current_user
from flask_wtf import FlaskForm
from flask_wtf.file import FileField
from werkzeug.utils import secure_filename
from wtforms import BooleanField, DateField, DateTimeLocalField, IntegerField, SelectField, StringField, TextAreaField
from wtforms.validators import DataRequired, Length, NumberRange, Optional

from ..extensions import client_ip, db, login_manager
from ..forms import BulkUserForm
from sqlalchemy import func

from ..models import (CATEGORIES, DIFFICULTIES, Announcement, AuditLog, Challenge, Event, Setting, Solve, Submission, User,
                      audit, utcnow)
from . import scoreboard as sb_live
from ..services import challenges as ch_svc
from ..services import events as event_svc
from ..security import generate_password, hash_password
from ..services.users import (MAX_BULK_USERS, MAX_TEST_USERS, PASSWORD_LENGTH, bulk_create_users,
                              create_test_users, credentials_csv, wipe_test_users)

bp = Blueprint("admin", __name__, url_prefix="/admin")

ALLOWED_EXT = {".txt", ".zip", ".pcap", ".pcapng", ".png", ".jpg", ".jpeg", ".gif", ".pdf",
               ".gz", ".tar", ".7z", ".bin", ".elf", ".py", ".c", ".pem", ".log", ".json"}
PER_PAGE = 50


class CsrfForm(FlaskForm):
    """Empty form: CSRF validation for POST-only actions."""


class ChallengeForm(FlaskForm):
    title = StringField("Title", validators=[DataRequired(), Length(max=120)])
    category = SelectField("Category", choices=[(c, c) for c in CATEGORIES])
    difficulty = SelectField("Difficulty", choices=[(d, d) for d in DIFFICULTIES])
    points = IntegerField("Points", validators=[DataRequired(), NumberRange(min=1, max=10000)])
    description = TextAreaField("Description", validators=[Length(max=10000)])
    flag = StringField("Flag (leave blank to keep current)", validators=[Length(max=200)])
    # Named more_flags (not extra_flags) so ChallengeForm(obj=ch) never pre-fills it with stored hashes.
    more_flags = TextAreaField("Other accepted flags (one per line; leave blank to keep current)",
                               validators=[Length(max=4000)])
    clear_extra_flags = BooleanField("Remove all other accepted flags")
    case_insensitive = BooleanField("Case-insensitive flags")
    hint = TextAreaField("Hint (optional)", validators=[Length(max=2000)])
    title_az = StringField("Title (Azerbaijani, optional)", validators=[Length(max=120)])
    description_az = TextAreaField("Description (Azerbaijani, optional)", validators=[Length(max=10000)])
    file = FileField("Attachment")
    is_visible = BooleanField("Visible", default=True)


class EventForm(FlaskForm):
    title = StringField("Title", validators=[DataRequired(), Length(max=120)])
    description = TextAreaField("Description", validators=[Length(max=5000)])
    starts_at = DateTimeLocalField("Auto-start (UTC, optional)", format="%Y-%m-%dT%H:%M", validators=[Optional()])
    ends_at = DateTimeLocalField("Auto-end (UTC, optional)", format="%Y-%m-%dT%H:%M", validators=[Optional()])
    is_dry_run = BooleanField("Dry run (test event, hidden from players' scoreboard)")

    def validate(self, extra_validators=None) -> bool:
        ok = super().validate(extra_validators)
        if ok and self.starts_at.data and self.ends_at.data and self.ends_at.data <= self.starts_at.data:
            self.ends_at.errors.append(t("End must be after start."))
            ok = False
        return ok


class AnnouncementForm(FlaskForm):
    tag = StringField("Tag", validators=[DataRequired(), Length(max=40)])
    title = StringField("Title", validators=[DataRequired(), Length(max=160)])
    title_az = StringField("Title (AZ)", validators=[Optional(), Length(max=160)])
    summary = TextAreaField("Summary", validators=[DataRequired(), Length(max=500)])
    summary_az = TextAreaField("Summary (AZ)", validators=[Optional(), Length(max=500)])
    published_on = DateField("Date", validators=[DataRequired()])
    is_active = BooleanField("Show on home page", default=True)


def admin_required(view):
    @wraps(view)
    def wrapped(*a, **k):
        if not current_user.is_authenticated:
            return login_manager.unauthorized()
        if not current_user.is_admin:
            abort(403)
        return view(*a, **k)
    return wrapped


def _upload_dir() -> Path:
    d = Path(current_app.config.get("UPLOAD_FOLDER") or Path(current_app.root_path).parent / "uploads")
    d.mkdir(parents=True, exist_ok=True)
    return d


def _save_upload(f) -> tuple[str, str] | None:
    """Store an upload under a random name; returns (stored_name, original_name)."""
    if not f or not f.filename:
        return None
    original = secure_filename(f.filename)
    ext = Path(original).suffix.lower()
    if not original or ext not in ALLOWED_EXT:
        raise ValueError("File type not allowed.")
    stored = secrets.token_hex(16) + ext
    f.save(_upload_dir() / stored)
    return stored, original[:255]


def _remove_file(stored: str | None) -> None:
    if stored and Path(stored).name == stored:
        (_upload_dir() / stored).unlink(missing_ok=True)


def _log(action: str, detail: str = "") -> None:
    audit(action, detail, actor=current_user, ip=client_ip())


@bp.get("/")
@admin_required
def index():
    def count(stmt):
        return db.session.scalar(stmt) or 0
    kpis = {
        "players": count(db.select(func.count(User.id)).where(User.role == "user")),
        "challenges": count(db.select(func.count(Challenge.id))),
        "solves": count(db.select(func.count(Solve.id))),
        "submissions": count(db.select(func.count(Submission.id))),
    }
    recent = db.session.scalars(db.select(Submission).order_by(Submission.id.desc()).limit(10)).all()
    live_url = url_for("scoreboard.live", token=sb_live.live_token(), _external=True)
    return render_template("admin/dashboard.html", kpis=kpis, recent=recent, form=CsrfForm(),
                           scoreboard_visible=Setting.get_bool("scoreboard_visible"),
                           frozen=bool(Setting.get("scoreboard_frozen_at")), live_url=live_url)


# ---- challenges -----------------------------------------------------------------------------

@bp.get("/challenges")
@admin_required
def challenges():
    rows = db.session.scalars(db.select(Challenge).order_by(Challenge.category, Challenge.points, Challenge.id)).all()
    return render_template("admin/challenges.html", challenges=rows, form=CsrfForm())


def _opt(value: str | None) -> str | None:
    value = (value or "").strip()
    return value or None


def _selected_event_ids() -> set[int]:
    return {int(v) for v in request.form.getlist("events") if v.isdigit()}


def _apply(form: ChallengeForm, ch: Challenge, creating: bool) -> bool:
    primary = (form.flag.data or "").strip()
    more = [line.strip() for line in (form.more_flags.data or "").splitlines() if line.strip()]
    if creating and not primary:
        form.flag.errors.append(t("Flag is required."))
        return False
    if not creating and bool(form.case_insensitive.data) != bool(ch.case_insensitive):
        # Stored hashes were made with the old normalisation, so they must be re-entered.
        if not primary:
            form.flag.errors.append(t("Re-enter the flag when changing case sensitivity."))
            return False
        if ch.extra_flag_count and not more and not form.clear_extra_flags.data:
            form.more_flags.errors.append(t("Re-enter (or remove) the other flags when changing case sensitivity."))
            return False
    if len(more) > 50:
        form.more_flags.errors.append(t("At most 50 other flags."))
        return False
    if any(len(f) > 200 for f in more):
        form.more_flags.errors.append(t("Each flag must be at most 200 characters."))
        return False
    try:
        saved = _save_upload(form.file.data)
    except ValueError as e:
        form.file.errors.append(str(e))
        return False
    ch.title, ch.category, ch.difficulty = form.title.data.strip(), form.category.data, form.difficulty.data
    ch.points, ch.description, ch.is_visible = form.points.data, form.description.data or "", form.is_visible.data
    ch.case_insensitive = bool(form.case_insensitive.data)
    ch.set_flags(primary or None, more if more else ([] if (form.clear_extra_flags.data or creating) else None))
    ch.hint = _opt(form.hint.data)
    ch.title_az = _opt(form.title_az.data)
    ch.description_az = _opt(form.description_az.data)
    if saved:
        old, ch.file_path, ch.file_name = ch.file_path, *saved
        _remove_file(old)
    return True


def _sync_events(ch: Challenge, wanted: set[int]) -> None:
    for ev in db.session.scalars(db.select(Event)).all():
        has = ch in ev.challenges
        if ev.id in wanted and not has:
            ev.challenges.append(ch)
        elif ev.id not in wanted and has:
            ev.challenges.remove(ch)


def _challenge_form_page(form: ChallengeForm, ch: Challenge | None):
    events = db.session.scalars(db.select(Event).order_by(Event.created_at.desc(), Event.id.desc())).all()
    if request.method == "POST":
        selected = _selected_event_ids()
    elif ch is not None:
        selected = {e.id for e in events if ch in e.challenges}
    else:  # new challenge: pre-select draft/active events
        selected = {e.id for e in events if e.status != "ended"}
    return render_template("admin/challenge_form.html", form=form, challenge=ch, events=events,
                           selected_events=selected)


@bp.route("/challenges/new", methods=["GET", "POST"])
@admin_required
def challenge_new():
    form = ChallengeForm()
    if form.validate_on_submit():
        ch = Challenge()
        if _apply(form, ch, creating=True):
            db.session.add(ch)
            db.session.flush()
            _sync_events(ch, _selected_event_ids())
            _log("challenge.create", f"id={ch.id} title={ch.title}")
            db.session.commit()
            flash(t("Challenge created."), "success")
            return redirect(url_for("admin.challenges"))
        db.session.rollback()
    return _challenge_form_page(form, None)


@bp.route("/challenges/<int:challenge_id>/edit", methods=["GET", "POST"])
@admin_required
def challenge_edit(challenge_id: int):
    ch = db.get_or_404(Challenge, challenge_id)
    form = ChallengeForm(obj=ch)
    if form.validate_on_submit():
        if _apply(form, ch, creating=False):
            _sync_events(ch, _selected_event_ids())
            _log("challenge.edit", f"id={ch.id}")
            db.session.commit()
            flash(t("Challenge updated."), "success")
            return redirect(url_for("admin.challenges"))
        db.session.rollback()
    return _challenge_form_page(form, ch)


@bp.get("/challenges/<int:challenge_id>/preview")
@admin_required
def challenge_preview(challenge_id: int):
    """Show one challenge exactly as players see it (card + modal), with a banner."""
    ch = db.get_or_404(Challenge, challenge_id)
    return render_template("challenges/list.html", challenges=[ch], event=None, preview=ch,
                           categories=CATEGORIES, difficulties=DIFFICULTIES, category=None,
                           difficulty=None, solved=set())


@bp.post("/challenges/<int:challenge_id>/preview/check")
@admin_required
def challenge_preview_check(challenge_id: int):
    """Test a flag against a challenge without recording a submission or solve."""
    ch = db.get_or_404(Challenge, challenge_id)
    submitted = (request.form.get("flag") or "").strip()[:200]
    ok = bool(submitted) and ch.check_flag(submitted)
    return jsonify(correct=ok, points=0,
                   message=t("Correct! (preview, not recorded)") if ok else t("Incorrect flag. (preview)"))


@bp.post("/challenges/<int:challenge_id>/visibility")
@admin_required
def challenge_visibility(challenge_id: int):
    if CsrfForm().validate_on_submit():
        ch = db.get_or_404(Challenge, challenge_id)
        ch.is_visible = not ch.is_visible
        _log("challenge.show" if ch.is_visible else "challenge.hide", f"id={ch.id}")
        db.session.commit()
    return redirect(url_for("admin.challenges"))


@bp.post("/challenges/<int:challenge_id>/delete")
@admin_required
def challenge_delete(challenge_id: int):
    if CsrfForm().validate_on_submit():
        ch = db.get_or_404(Challenge, challenge_id)
        stored, title = ch.file_path, ch.title
        db.session.delete(ch)
        _log("challenge.delete", f"id={challenge_id} title={title}")
        db.session.commit()
        _remove_file(stored)
        flash(t("Challenge deleted."), "success")
    return redirect(url_for("admin.challenges"))


class ImportForm(FlaskForm):
    file = FileField("CSV or JSON file")


MAX_IMPORT_BYTES = 2 * 1024 * 1024


@bp.get("/challenges/export")
@admin_required
def challenges_export():
    fmt = request.args.get("fmt", "json")
    if fmt not in {"json", "csv"}:
        abort(400)
    rows = db.session.scalars(db.select(Challenge).order_by(Challenge.category, Challenge.title)).all()
    body = ch_svc.export_json(rows) if fmt == "json" else ch_svc.export_csv(rows)
    _log("challenges.export", f"fmt={fmt} count={len(rows)}")
    db.session.commit()
    fname = f"challenges-{utcnow():%Y%m%d-%H%M}.{fmt}"
    mime = "application/json" if fmt == "json" else "text/csv"
    return Response(body, mimetype=f"{mime}; charset=utf-8", headers={
        "Content-Disposition": f'attachment; filename="{fname}"', "Cache-Control": "no-store"})


def _import_report(results):
    return render_template("admin/challenge_import_report.html", results=results,
                           payload=ch_svc.results_to_payload(results), form=CsrfForm(),
                           n_ok=sum(r.ok for r in results), n_err=sum(not r.ok for r in results))


@bp.route("/challenges/import", methods=["GET", "POST"])
@admin_required
def challenges_import():
    form = ImportForm()
    if form.validate_on_submit():
        f = form.file.data
        if not f or not f.filename:
            flash(t("Choose a file to import."), "error")
        else:
            raw = f.read(MAX_IMPORT_BYTES + 1)
            try:
                if len(raw) > MAX_IMPORT_BYTES:
                    raise ValueError("File is larger than 2 MB.")
                rows = ch_svc.parse_upload(f.filename, raw)
            except ValueError as e:
                flash(str(e), "error")
            else:
                return _import_report(ch_svc.validate_rows(rows))
    return render_template("admin/challenge_import.html", form=form, max_rows=ch_svc.MAX_ROWS,
                           categories=CATEGORIES, difficulties=DIFFICULTIES, columns=ch_svc.CSV_COLUMNS)


@bp.post("/challenges/import/confirm")
@admin_required
def challenges_import_confirm():
    if not CsrfForm().validate_on_submit():
        flash(t("Your form expired. Please upload the file again."), "error")
        return redirect(url_for("admin.challenges_import"))
    try:
        rows = json.loads(request.form.get("payload", "[]"))
        if not isinstance(rows, list) or not rows or len(rows) > ch_svc.MAX_ROWS \
                or not all(isinstance(r, dict) for r in rows):
            raise ValueError
    except ValueError:
        flash(t("Nothing to import."), "error")
        return redirect(url_for("admin.challenges_import"))
    results = ch_svc.validate_rows(rows)  # re-check: the DB may have changed, and the payload is client-held
    if any(not r.ok for r in results):
        flash(t("Some rows no longer validate. Review the report and try again."), "error")
        return _import_report(results)
    created, updated = ch_svc.apply_rows(results)
    _log("challenges.import", f"created={created} updated={updated}")
    db.session.commit()
    flash(t("Imported: {created} created, {updated} updated.", created=created, updated=updated), "success")
    return redirect(url_for("admin.challenges"))


# ---- announcements --------------------------------------------------------------------------

_ANN_FIELDS = ("tag", "title", "title_az", "summary", "summary_az", "published_on", "is_active")


@bp.get("/announcements")
@admin_required
def announcements():
    rows = db.session.scalars(db.select(Announcement).order_by(
        Announcement.published_on.desc(), Announcement.id.desc())).all()
    return render_template("admin/announcements.html", rows=rows, form=CsrfForm())


@bp.route("/announcements/new", methods=["GET", "POST"])
@admin_required
def announcement_new():
    form = AnnouncementForm()
    if request.method == "GET":
        form.published_on.data = utcnow().date()
    if form.validate_on_submit():
        a = Announcement()
        for f in _ANN_FIELDS:
            setattr(a, f, form[f].data or (None if f.endswith("_az") else form[f].data))
        db.session.add(a)
        db.session.commit()
        _log("announcement.create", a.title)
        flash(t("Announcement created."), "success")
        return redirect(url_for("admin.announcements"))
    return render_template("admin/announcement_form.html", form=form, announcement=None)


@bp.route("/announcements/<int:ann_id>/edit", methods=["GET", "POST"])
@admin_required
def announcement_edit(ann_id: int):
    a = db.get_or_404(Announcement, ann_id)
    form = AnnouncementForm(obj=a)
    if form.validate_on_submit():
        for f in _ANN_FIELDS:
            setattr(a, f, form[f].data or (None if f.endswith("_az") else form[f].data))
        db.session.commit()
        _log("announcement.update", a.title)
        flash(t("Announcement saved."), "success")
        return redirect(url_for("admin.announcements"))
    return render_template("admin/announcement_form.html", form=form, announcement=a)


@bp.post("/announcements/<int:ann_id>/delete")
@admin_required
def announcement_delete(ann_id: int):
    if not CsrfForm().validate_on_submit():
        abort(400)
    a = db.get_or_404(Announcement, ann_id)
    db.session.delete(a)
    db.session.commit()
    _log("announcement.delete", a.title)
    flash(t("Announcement deleted."), "success")
    return redirect(url_for("admin.announcements"))


# ---- events ---------------------------------------------------------------------------------

@bp.get("/events")
@admin_required
def events():
    rows = db.session.scalars(db.select(Event).order_by(
        (Event.status == "active").desc(), Event.created_at.desc(), Event.id.desc())).all()
    counts = dict(db.session.execute(
        db.select(Solve.event_id, func.count(Solve.id)).group_by(Solve.event_id)).all())
    return render_template("admin/events.html", events=rows, solve_counts=counts,
                           form=CsrfForm(), now=utcnow())


def _all_challenges() -> list[Challenge]:
    return db.session.scalars(db.select(Challenge).order_by(Challenge.category, Challenge.title)).all()


def _event_form_page(form: EventForm, ev: Event | None, selected: set[int]):
    return render_template("admin/event_form.html", form=form, event=ev,
                           challenges=_all_challenges(), selected=selected)


def _apply_event(form: EventForm, ev: Event) -> None:
    ev.title = form.title.data.strip()
    ev.description = (form.description.data or "").strip()
    ev.starts_at = form.starts_at.data
    ev.ends_at = form.ends_at.data
    ev.is_dry_run = bool(form.is_dry_run.data)
    ids = {int(x) for x in request.form.getlist("challenges") if x.isdigit()}
    ev.challenges = (db.session.scalars(db.select(Challenge).where(Challenge.id.in_(ids))
                                        .order_by(Challenge.id)).all() if ids else [])


@bp.route("/events/new", methods=["GET", "POST"])
@admin_required
def event_new():
    form = EventForm()
    if form.validate_on_submit():
        ev = Event(status="draft")
        db.session.add(ev)
        _apply_event(form, ev)
        db.session.flush()
        _log("event.create", f"#{ev.id} {ev.title}")
        db.session.commit()
        event_svc.tick(force=True)
        flash(t("Event created as a draft. Start it when you're ready."), "success")
        return redirect(url_for("admin.events"))
    selected = {int(x) for x in request.form.getlist("challenges") if x.isdigit()}
    return _event_form_page(form, None, selected)


@bp.route("/events/<int:event_id>/edit", methods=["GET", "POST"])
@admin_required
def event_edit(event_id: int):
    ev = db.get_or_404(Event, event_id)
    form = EventForm(obj=ev)
    if form.validate_on_submit():
        _apply_event(form, ev)
        _log("event.edit", f"#{ev.id} {ev.title}")
        db.session.commit()
        event_svc.tick(force=True)
        flash(t("Event saved."), "success")
        return redirect(url_for("admin.events"))
    if request.method == "POST":
        selected = {int(x) for x in request.form.getlist("challenges") if x.isdigit()}
    else:
        selected = {c.id for c in ev.challenges}
    return _event_form_page(form, ev, selected)


def _event_action(event_id: int):
    """Validate CSRF and load the event; returns None when the form is invalid."""
    if not CsrfForm().validate_on_submit():
        flash(t("Your form expired. Please try again."), "error")
        return None
    return db.get_or_404(Event, event_id)


@bp.post("/events/<int:event_id>/start")
@admin_required
def event_start(event_id: int):
    ev = _event_action(event_id)
    if ev is not None:
        previous = event_svc.active_event()
        event_svc.start(ev)
        _log("event.start", f"#{ev.id} {ev.title}")
        db.session.commit()
        msg = t("“{title}” is now live.", title=ev.title)
        if previous is not None and previous.id != ev.id:
            msg += " " + t("“{title}” was ended.", title=previous.title)
        flash(msg, "success")
    return redirect(url_for("admin.events"))


@bp.post("/events/<int:event_id>/stop")
@admin_required
def event_stop(event_id: int):
    ev = _event_action(event_id)
    if ev is not None:
        if ev.status == "active":
            event_svc.stop(ev)
            _log("event.stop", f"#{ev.id} {ev.title}")
            db.session.commit()
            flash(t("“{title}” has ended. Submissions are closed.", title=ev.title), "success")
        else:
            flash(t("That event isn't running."), "error")
    return redirect(url_for("admin.events"))


@bp.post("/events/<int:event_id>/duplicate")
@admin_required
def event_duplicate(event_id: int):
    ev = _event_action(event_id)
    if ev is not None:
        copy = event_svc.duplicate(ev)
        _log("event.duplicate", f"#{ev.id} -> #{copy.id}")
        db.session.commit()
        flash(t("Created draft “{title}”.", title=copy.title), "success")
        return redirect(url_for("admin.event_edit", event_id=copy.id))
    return redirect(url_for("admin.events"))


@bp.post("/events/<int:event_id>/reset")
@admin_required
def event_reset(event_id: int):
    ev = _event_action(event_id)
    if ev is not None:
        solves, subs = event_svc.reset(ev)
        _log("event.reset", f"#{ev.id} {ev.title} solves={solves} submissions={subs}")
        db.session.commit()
        flash(t("Reset “{title}”: removed {solves} solves and {subs} submissions.", title=ev.title, solves=solves, subs=subs), "success")
    return redirect(url_for("admin.events"))


@bp.post("/events/<int:event_id>/delete")
@admin_required
def event_delete(event_id: int):
    ev = _event_action(event_id)
    if ev is not None:
        title = ev.title
        db.session.delete(ev)
        _log("event.delete", f"#{event_id} {title}")
        db.session.commit()
        flash(t("Deleted “{title}” and its results.", title=title), "success")
    return redirect(url_for("admin.events"))


# ---- users ----------------------------------------------------------------------------------

@bp.get("/users")
@admin_required
def users():
    rows = db.session.scalars(db.select(User).order_by(User.id)).all()
    return render_template("admin/users.html", users=rows, form=CsrfForm(),
                           pending_credentials=_pending_path().exists(),
                           n_test=sum(1 for u in rows if u.is_test), max_test=MAX_TEST_USERS)


@bp.post("/users/test/create")
@admin_required
def test_users_create():
    if not CsrfForm().validate_on_submit():
        abort(400)
    try:
        count = int(request.form.get("count", "5"))
        rows = create_test_users(count, actor=current_user, ip=client_ip())
    except ValueError as e:
        flash(str(e) if "between" in str(e) else t("Enter a number of accounts."), "error")
        return redirect(url_for("admin.users"))
    return _credentials_page(rows, "TEST accounts")


@bp.post("/users/test/wipe")
@admin_required
def test_users_wipe():
    if CsrfForm().validate_on_submit():
        n = wipe_test_users(actor=current_user, ip=client_ip())
        flash(t("Deleted {n} TEST account(s) and their results.", n=n) if n
              else t("There are no TEST accounts."), "success")
    return redirect(url_for("admin.users"))


def _credentials_page(rows: list[dict], title: str):
    return render_template("admin/credentials.html", title=title, rows=rows,
                           payload=json.dumps(rows), csrf_form=CsrfForm())


@bp.route("/users/bulk", methods=["GET", "POST"])
@admin_required
def bulk_create():
    form = BulkUserForm()
    if form.validate_on_submit():
        try:
            rows = bulk_create_users(form.parsed_names, actor=current_user, ip=client_ip())
        except ValueError as e:
            flash(str(e), "error")
        else:
            return _credentials_page(rows, "New accounts")
    return render_template("admin/bulk.html", form=form, max_users=MAX_BULK_USERS)


def _pending_path():
    return Path(current_app.instance_path) / "pending_credentials.json"


@bp.post("/users/pending-credentials")
@admin_required
def pending_credentials():
    """Show (once) the passwords of accounts created by the migration, then forget them."""
    if not CsrfForm().validate_on_submit():
        abort(400)
    path = _pending_path()
    if not path.exists():
        flash(t("There are no new credentials to export."), "error")
        return redirect(url_for("admin.users"))
    rows = json.loads(path.read_text("utf-8"))
    path.unlink()
    _log("users.credentials_pending_export", f"count={len(rows)}")
    db.session.commit()
    return _credentials_page(rows, "New accounts")


@bp.post("/users/regenerate-all")
@admin_required
def regenerate_all():
    if not CsrfForm().validate_on_submit():
        abort(400)
    users = db.session.scalars(db.select(User).where(User.role != "admin", User.is_test.is_(False))
                               .order_by(User.id)).all()
    rows = []
    for u in users:
        pw = generate_password(PASSWORD_LENGTH)
        u.password_hash = hash_password(pw)
        u.must_change_password = True
        u.rotate_token()
        u.reset_display_name()
        rows.append({"display_name": u.label or u.display_name, "username": u.username, "password": pw})
    _log("users.regenerate_all", f"count={len(rows)}")
    db.session.commit()
    _pending_path().unlink(missing_ok=True)  # superseded by the fresh passwords
    return _credentials_page(rows, "New passwords")


@bp.post("/credentials.csv")
@bp.post("/users/credentials.csv")
@admin_required
def credentials_download():
    if not CsrfForm().validate_on_submit():
        abort(400)
    try:
        rows = json.loads(request.form.get("payload", "[]"))
        keys = ("display_name", "username", "password")
        if not isinstance(rows, list) or not rows or len(rows) > MAX_BULK_USERS:
            raise ValueError("payload must be a non-empty list")
        if any(not isinstance(r, dict) or set(r) != set(keys) for r in rows):
            raise ValueError("unexpected row shape")
        rows = [{k: str(r[k]) for k in keys} for r in rows]
    except (ValueError, KeyError, TypeError):
        abort(400)
    _log("users.credentials_export", f"count={len(rows)}")
    db.session.commit()
    fname = secure_filename(f"{current_app.config['APP_NAME']}-credentials.csv") or "credentials.csv"
    return Response(credentials_csv(rows), mimetype="text/csv", headers={
        "Content-Disposition": f'attachment; filename="{fname}"', "Cache-Control": "no-store"})


def _target_user(user_id: int) -> User:
    user = db.get_or_404(User, user_id)
    if user.id == current_user.id:
        abort(403)  # admins cannot disable or reset themselves
    return user


@bp.post("/users/<int:user_id>/reset")
@admin_required
def reset_password(user_id: int):
    if not CsrfForm().validate_on_submit():
        abort(400)
    user = _target_user(user_id)
    password = generate_password(PASSWORD_LENGTH)
    user.password_hash = hash_password(password)
    user.must_change_password = True
    user.rotate_token()
    user.reset_display_name()  # their session just ended
    _log("user.reset_password", f"user={user.username}")
    db.session.commit()
    return _credentials_page([{"display_name": user.label or user.display_name, "username": user.username,
                               "password": password}], "Password reset")


@bp.post("/users/<int:user_id>/toggle")
@admin_required
def toggle_user(user_id: int):
    if CsrfForm().validate_on_submit():
        user = _target_user(user_id)
        user.is_enabled = not user.is_enabled
        if not user.is_enabled:
            user.rotate_token()
            user.reset_display_name()
        _log("user.enable" if user.is_enabled else "user.disable", f"user={user.username}")
        db.session.commit()
    return redirect(url_for("admin.users"))


# ---- logs -----------------------------------------------------------------------------------

@bp.get("/submissions")
@admin_required
def submissions():
    page = db.paginate(db.select(Submission).order_by(Submission.id.desc()), per_page=PER_PAGE, error_out=False)
    return render_template("admin/submissions.html", page=page)


@bp.get("/audit")
@admin_required
def audit_log():
    page = db.paginate(db.select(AuditLog).order_by(AuditLog.id.desc()), per_page=PER_PAGE, error_out=False)
    return render_template("admin/audit.html", page=page)


# ---- scoreboard switches --------------------------------------------------------------------

@bp.post("/scoreboard/visibility")
@admin_required
def toggle_scoreboard():
    if CsrfForm().validate_on_submit():
        on = not Setting.get_bool("scoreboard_visible")
        Setting.set("scoreboard_visible", "1" if on else "0")
        _log("scoreboard.show" if on else "scoreboard.hide")
        db.session.commit()
    return redirect(url_for("admin.index"))


@bp.post("/scoreboard/freeze")
@admin_required
def toggle_freeze():
    if CsrfForm().validate_on_submit():
        frozen = bool(Setting.get("scoreboard_frozen_at"))
        Setting.set("scoreboard_frozen_at", "" if frozen else utcnow().isoformat())
        _log("scoreboard.unfreeze" if frozen else "scoreboard.freeze")
        db.session.commit()
    return redirect(url_for("admin.index"))


@bp.post("/scoreboard/live-token")
@admin_required
def regenerate_live_token():
    if CsrfForm().validate_on_submit():
        sb_live.regenerate_live_token()
        _log("scoreboard.live_token_regenerate")
        db.session.commit()
        flash(t("New live scoreboard link created. The old link no longer works."), "success")
    return redirect(url_for("admin.index"))
