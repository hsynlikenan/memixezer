from datetime import timedelta
import json
import secrets
from functools import wraps
from pathlib import Path

from ..i18n import N_, t
from flask import (Blueprint, Response, abort, current_app, flash, g, jsonify, redirect,
                   render_template, request, send_file, url_for)
from flask_login import current_user
from flask_wtf import FlaskForm
from flask_wtf.file import FileField
from werkzeug.utils import secure_filename
from wtforms import BooleanField, DateField, DateTimeLocalField, IntegerField, SelectField, StringField, TextAreaField
from wtforms.validators import DataRequired, Length, NumberRange, Optional

from .. import uploads
from ..extensions import client_ip, db, login_manager
from ..forms import BulkUserForm
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError

from ..models import (ANSWER_STATUSES, CATEGORIES, DIFFICULTIES, Announcement, AnswerFile, AnswerSubmission, AuditLog,
                      Challenge, ChallengeFile, Event, FlagProgress, Hint, HintUnlock, QUESTION_TYPES, QuestionFile, QuizAnswer, QuizAttempt,
                      QuizQuestion, Setting, Solve, Submission, User, audit, utcnow)
from . import scoreboard as sb_live
from ..services import challenges as ch_svc
from ..services import events as event_svc
from ..services import quiz as quiz_svc
from ..services import hints as hint_svc
from ..services import access
from ..models import event_challenges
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
    case_insensitive = BooleanField("Case-insensitive flags", default=True)
    flag_mode = SelectField("Flag mode", choices=[("any", "Any one flag solves it"),
                                                  ("all", "All flags are required")], default="any")
    answer_type = SelectField("Answer type", choices=[("flag", "Flag only"), ("manual", "Answer + files (manual review)"),
                                                      ("both", "Flag or manual answer")], default="flag")
    hint = TextAreaField("Hint (optional)", validators=[Length(max=2000)])
    title_az = StringField("Title (Azerbaijani, optional)", validators=[Length(max=120)])
    description_az = TextAreaField("Description (Azerbaijani, optional)", validators=[Length(max=10000)])
    file = FileField("Attachment")
    is_visible = BooleanField("Visible", default=True)


MAX_EVENT_MINUTES = 7 * 24 * 60


class EventForm(FlaskForm):
    title = StringField(N_("Title"), validators=[DataRequired(), Length(max=120)])
    description = TextAreaField(N_("Description"), validators=[Length(max=5000)])
    kind = SelectField(N_("Type"), choices=[("ctf", N_("CTF (challenges)")), ("quiz", N_("Quiz (question set)"))], default="ctf")
    starts_at = DateTimeLocalField(N_("Start time (Baku, optional)"), format="%Y-%m-%dT%H:%M", validators=[Optional()])
    ends_at = DateTimeLocalField(N_("End time (Baku, optional)"), format="%Y-%m-%dT%H:%M", validators=[Optional()])
    duration_minutes = IntegerField(N_("Duration in minutes (optional, used when no end time is set)"),
                                    validators=[Optional(), NumberRange(min=1, max=MAX_EVENT_MINUTES)])
    is_dry_run = BooleanField(N_("Dry run (test event, hidden from players' scoreboard)"))
    scoreboard_visible = BooleanField(N_("Show this event's scoreboard to competitors"), default=True)
    ending_soon_enabled = BooleanField(N_("Show an “ending soon” warning to competitors"))
    ending_soon_minutes = IntegerField(N_("Minutes before the end"), default=5,
                                       validators=[Optional(), NumberRange(min=1, max=24 * 60)])
    ending_soon_message = StringField(N_("Warning text (English)"), validators=[Optional(), Length(max=200)])
    ending_soon_message_az = StringField(N_("Warning text (Azerbaijani)"), validators=[Optional(), Length(max=200)])
    quiz_one_by_one = BooleanField(N_("Quiz: show one question at a time"))
    quiz_attempts = IntegerField(N_("Quiz: attempts allowed"), default=1, validators=[Optional(), NumberRange(min=1, max=20)])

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
        "uploads": uploads.disk_usage(),  # {"bytes", "files", "human"} of the uploads folder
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
        form.file.errors.append(t(str(e)))
        return False
    cfg = current_app.config
    incoming = uploads.files_from(request, "files")
    if len(ch.files) + len(incoming) > cfg["CHALLENGE_MAX_FILES"]:
        form.file.errors.append(t("At most {n} files per challenge.", n=cfg["CHALLENGE_MAX_FILES"]))
        return False
    stored_now: list[uploads.Saved] = []
    try:
        for fs in incoming:
            stored_now.append(uploads.save(fs, cfg["CHALLENGE_FILE_EXTENSIONS"], cfg["CHALLENGE_FILE_MAX_MB"]))
    except uploads.UploadError as e:
        for s in stored_now:
            uploads.remove(s.stored_name)
        if saved:
            _remove_file(saved[0])
        form.file.errors.append(t(e.msg, **e.args_))
        return False
    # Flags whose hashes depend on case sensitivity / order: progress rows go stale if they change.
    old_mode = ch.flag_mode
    ch.title, ch.category, ch.difficulty = form.title.data.strip(), form.category.data, form.difficulty.data
    ch.points, ch.description, ch.is_visible = form.points.data, form.description.data or "", form.is_visible.data
    ch.case_insensitive = bool(form.case_insensitive.data)
    ch.flag_mode = form.flag_mode.data if form.flag_mode.data in ("any", "all") else "any"
    ch.answer_type = form.answer_type.data if form.answer_type.data in ("flag", "manual", "both") else "flag"
    flags_changed = bool(primary or more or form.clear_extra_flags.data)
    ch.set_flags(primary or None, more if more else ([] if (form.clear_extra_flags.data or creating) else None))
    if not creating and ch.id and (flags_changed or old_mode != ch.flag_mode):
        _clear_progress(ch.id)
    ch.hint = _opt(form.hint.data)
    ch.title_az = _opt(form.title_az.data)
    ch.description_az = _opt(form.description_az.data)
    if saved:
        old, ch.file_path, ch.file_name = ch.file_path, *saved
        _remove_file(old)
    for s in stored_now:
        ch.files.append(ChallengeFile(stored_name=s.stored_name, original_name=s.original_name,
                                      size=s.size, sha256=s.sha256))
    g.setdefault("pending_uploads", []).extend(s.stored_name for s in stored_now)
    return True


def _discard_pending() -> None:
    """Files saved during this request whose transaction was rolled back."""
    for name in g.pop("pending_uploads", []):
        uploads.remove(name)


def _clear_progress(challenge_id: int) -> None:
    """Flag indexes changed meaning: drop partial 'all'-mode progress (never touches solves)."""
    db.session.execute(db.delete(FlagProgress).where(FlagProgress.challenge_id == challenge_id))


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
    cfg = current_app.config
    return render_template("admin/challenge_form.html", form=form, challenge=ch, events=events,
                           selected_events=selected, csrf_form=CsrfForm(), human_size=uploads.human_size,
                           file_exts=", ".join(cfg["CHALLENGE_FILE_EXTENSIONS"]),
                           file_accept=",".join("." + e for e in cfg["CHALLENGE_FILE_EXTENSIONS"]),
                           file_max_mb=cfg["CHALLENGE_FILE_MAX_MB"], max_files=cfg["CHALLENGE_MAX_FILES"])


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
        _discard_pending()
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
        _discard_pending()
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
        extra_files = [f.stored_name for f in ch.files]
        _clear_progress(ch.id)
        db.session.delete(ch)
        _log("challenge.delete", f"id={challenge_id} title={title}")
        db.session.commit()
        _remove_file(stored)
        for name in extra_files:
            uploads.remove(name)
        flash(t("Challenge deleted."), "success")
    return redirect(url_for("admin.challenges"))


@bp.post("/challenges/<int:challenge_id>/files/<int:file_id>/delete")
@admin_required
def challenge_file_delete(challenge_id: int, file_id: int):
    if CsrfForm().validate_on_submit():
        f = db.session.get(ChallengeFile, file_id)
        if f is None or f.challenge_id != challenge_id:
            abort(404)
        stored, name = f.stored_name, f.original_name
        db.session.delete(f)
        _log("challenge.file_delete", f"id={challenge_id} file={name}")
        db.session.commit()
        uploads.remove(stored)
        flash(t("File removed."), "success")
    return redirect(url_for("admin.challenge_edit", challenge_id=challenge_id))


@bp.post("/challenges/<int:challenge_id>/legacy-file/delete")
@admin_required
def challenge_legacy_file_delete(challenge_id: int):
    if CsrfForm().validate_on_submit():
        ch = db.get_or_404(Challenge, challenge_id)
        stored = ch.file_path
        ch.file_path = ch.file_name = None
        _log("challenge.file_delete", f"id={challenge_id} legacy")
        db.session.commit()
        _remove_file(stored)
        flash(t("File removed."), "success")
    return redirect(url_for("admin.challenge_edit", challenge_id=challenge_id))


@bp.post("/challenges/<int:challenge_id>/flags/add")
@admin_required
def challenge_flag_add(challenge_id: int):
    ch = db.get_or_404(Challenge, challenge_id)
    value = (request.form.get("value") or "").strip()
    if CsrfForm().validate_on_submit():
        if not value or len(value) > 200:
            flash(t("Enter a flag of 1-200 characters."), "error")
        elif ch.flag_count >= 51:
            flash(t("At most 50 other flags."), "error")
        else:
            ch.add_flag(value)
            _log("challenge.flag_add", f"id={ch.id}")
            db.session.commit()
            flash(t("Flag added."), "success")
    return redirect(url_for("admin.challenge_edit", challenge_id=challenge_id) + "#flags")


@bp.post("/challenges/<int:challenge_id>/flags/<int:index>/replace")
@admin_required
def challenge_flag_replace(challenge_id: int, index: int):
    ch = db.get_or_404(Challenge, challenge_id)
    value = (request.form.get("value") or "").strip()
    if CsrfForm().validate_on_submit():
        try:
            if len(value) > 200:
                raise ValueError
            ch.replace_flag(index, value)
        except ValueError:
            flash(t("Enter a flag of 1-200 characters."), "error")
        else:
            _clear_progress(ch.id)
            _log("challenge.flag_edit", f"id={ch.id} index={index}")
            db.session.commit()
            flash(t("Flag updated."), "success")
    return redirect(url_for("admin.challenge_edit", challenge_id=challenge_id) + "#flags")


@bp.post("/challenges/<int:challenge_id>/flags/<int:index>/delete")
@admin_required
def challenge_flag_delete(challenge_id: int, index: int):
    ch = db.get_or_404(Challenge, challenge_id)
    if CsrfForm().validate_on_submit():
        try:
            ch.remove_flag(index)
        except ValueError:
            flash(t("A challenge needs at least one flag."), "error")
        else:
            _clear_progress(ch.id)
            _log("challenge.flag_delete", f"id={ch.id} index={index}")
            db.session.commit()
            flash(t("Flag removed."), "success")
    return redirect(url_for("admin.challenge_edit", challenge_id=challenge_id) + "#flags")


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
                           form=CsrfForm(), now=utcnow(), local=event_svc.to_local,
                           remaining=event_svc.remaining_seconds, planned_end=event_svc.planned_end,
                           tz_name=current_app.config.get("TIMEZONE", "Asia/Baku"))


def _all_challenges() -> list[Challenge]:
    return db.session.scalars(db.select(Challenge).order_by(Challenge.category, Challenge.title)).all()


def _event_form_page(form: EventForm, ev: Event | None, selected: set[int]):
    return render_template("admin/event_form.html", form=form, event=ev,
                           challenges=_all_challenges(), selected=selected, csrf_form=CsrfForm(),
                           ordered=access.ordered_challenges(ev, visible_only=False) if ev is not None else [],
                           tz_name=current_app.config.get("TIMEZONE", "Asia/Baku"))


def _apply_event(form: EventForm, ev: Event) -> None:
    ev.title = form.title.data.strip()
    ev.description = (form.description.data or "").strip()
    ev.kind = form.kind.data if form.kind.data in ("ctf", "quiz") else "ctf"
    # The admin types Baku wall time; the DB stores naive UTC.
    ev.starts_at = event_svc.from_local(form.starts_at.data)
    ev.ends_at = event_svc.from_local(form.ends_at.data)
    ev.duration_minutes = form.duration_minutes.data or None
    if ev.status == "active" and ev.ends_at is None and ev.duration_minutes and ev.started_at:
        ev.ends_at = ev.started_at + timedelta(minutes=ev.duration_minutes) + timedelta(seconds=ev.paused_seconds or 0)
    ev.is_dry_run = bool(form.is_dry_run.data)
    ev.scoreboard_visible = bool(form.scoreboard_visible.data)
    ev.ending_soon_enabled = bool(form.ending_soon_enabled.data)
    ev.ending_soon_minutes = form.ending_soon_minutes.data or 5
    ev.ending_soon_message = (form.ending_soon_message.data or "").strip() or None
    ev.ending_soon_message_az = (form.ending_soon_message_az.data or "").strip() or None
    ev.quiz_one_by_one = bool(form.quiz_one_by_one.data)
    ev.quiz_attempts = form.quiz_attempts.data or 1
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
    if request.method == "GET":
        form.starts_at.data = event_svc.to_local(ev.starts_at)
        form.ends_at.data = event_svc.to_local(ev.ends_at)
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


@bp.post("/events/<int:event_id>/pause")
@admin_required
def event_pause(event_id: int):
    ev = _event_action(event_id)
    if ev is not None:
        if event_svc.pause(ev):
            _log("event.pause", f"#{ev.id} {ev.title}")
            db.session.commit()
            flash(t("“{title}” is paused. Submissions are refused until you resume.", title=ev.title), "success")
        else:
            flash(t("That event isn't running."), "error")
    return redirect(url_for("admin.events"))


@bp.post("/events/<int:event_id>/resume")
@admin_required
def event_resume(event_id: int):
    ev = _event_action(event_id)
    if ev is not None:
        if event_svc.resume(ev):
            _log("event.resume", f"#{ev.id} {ev.title}")
            db.session.commit()
            flash(t("“{title}” is running again.", title=ev.title), "success")
        else:
            flash(t("That event isn't paused."), "error")
    return redirect(url_for("admin.events"))


@bp.post("/events/<int:event_id>/time")
@admin_required
def event_time(event_id: int):
    """Add or subtract minutes: preset buttons send minutes=±5/±10/±30, the custom box any value."""
    ev = _event_action(event_id)
    if ev is None:
        return redirect(url_for("admin.events"))
    raw = (request.form.get("minutes") or "").strip()
    try:
        minutes = int(raw)
    except ValueError:
        minutes = 0
    if request.form.get("sign") == "-":
        minutes = -abs(minutes)
    if minutes == 0 or abs(minutes) > event_svc.MAX_ADJUST_MINUTES:
        flash(t("Enter a whole number of minutes (not zero)."), "error")
        return redirect(url_for("admin.events"))
    try:
        event_svc.adjust_time(ev, minutes)
    except ValueError:
        flash(t("A finished event can't be changed. Start it again first."), "error")
        return redirect(url_for("admin.events"))
    _log("event.time", f"#{ev.id} {ev.title} {minutes:+d} min")
    db.session.commit()
    event_svc.tick(force=True)
    flash(t("“{title}”: time changed by {minutes} min.", title=ev.title, minutes=f"{minutes:+d}"), "success")
    return redirect(url_for("admin.events"))


@bp.get("/events/status.json")
@admin_required
def events_status():
    """ADMIN ONLY: live state for the countdowns on the events page and dashboard."""
    event_svc.tick()
    rows = db.session.scalars(db.select(Event).where(Event.status != "ended")).all()
    return jsonify({"events": [{"id": e.id, "status": e.admin_status,
                                "remaining": event_svc.remaining_seconds(e)} for e in rows]})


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
        attempts = quiz_svc.reset(ev)
        _log("event.reset", f"#{ev.id} {ev.title} solves={solves} submissions={subs} quiz_attempts={attempts}")
        db.session.commit()
        if ev.is_quiz:
            flash(t("Reset “{title}”: removed {n} quiz attempts.", title=ev.title, n=attempts), "success")
        else:
            flash(t("Reset “{title}”: removed {solves} solves and {subs} submissions.", title=ev.title, solves=solves, subs=subs), "success")
    return redirect(url_for("admin.events"))


@bp.post("/events/<int:event_id>/delete")
@admin_required
def event_delete(event_id: int):
    ev = _event_action(event_id)
    if ev is not None:
        title = ev.title
        quiz_svc.reset(ev)  # removes quiz answer files from disk; rows go with the event
        db.session.delete(ev)
        _log("event.delete", f"#{event_id} {title}")
        db.session.commit()
        flash(t("Deleted “{title}” and its results.", title=title), "success")
    return redirect(url_for("admin.events"))


# ---- quiz builder, results and grading -------------------------------------------------------

QTYPE_LABELS = {"short": N_("Short answer"), "single": N_("Single choice"), "multi": N_("Multiple choice"),
                "long": N_("Long answer (graded by hand)"), "file": N_("File upload (graded by hand)")}


def _quiz_event(event_id: int) -> Event:
    ev = db.get_or_404(Event, event_id)
    if not ev.is_quiz:
        flash(t("This event is not a quiz. Change its type to “Quiz” first."), "error")
        abort(redirect(url_for("admin.event_edit", event_id=ev.id)))
    return ev


def _csrf_ok() -> bool:
    if CsrfForm().validate_on_submit():
        return True
    flash(t("Your form expired. Please try again."), "error")
    return False


def _int(name: str, default: int, lo: int, hi: int) -> int | None:
    raw = (request.form.get(name) or "").strip()
    if raw == "":
        return default
    try:
        v = int(raw)
    except ValueError:
        return None
    return v if lo <= v <= hi else None


def _lines(raw: str) -> list[str]:
    return [x.strip() for x in (raw or "").splitlines() if x.strip()]


def _question_from_form(q: QuizQuestion) -> list[str]:
    """Fill ``q`` from request.form. Returns a list of (translated) error messages."""
    f = request.form
    errors: list[str] = []
    qtype = f.get("qtype", "short")
    if qtype not in QUESTION_TYPES:
        qtype = "short"
    q.qtype = qtype
    q.text = (f.get("text") or "").strip()[:10000]
    q.text_az = (f.get("text_az") or "").strip()[:10000] or None
    q.hint = (f.get("hint") or "").strip()[:2000] or None
    q.case_sensitive = bool(f.get("case_sensitive"))
    if not q.text:
        errors.append(t("Enter the question text."))
    points = _int("points", 1, 0, 10000)
    negative = _int("negative_points", 0, 0, 10000)
    penalty = _int("hint_penalty", 0, 0, 10000)
    if points is None or negative is None or penalty is None:
        errors.append(t("Points must be whole numbers between 0 and 10000."))
    else:
        q.points, q.negative_points, q.hint_penalty = points, negative, min(penalty, points)
    options = [o[:500] for o in _lines(f.get("options", ""))][:20]
    correct_raw = _lines(f.get("correct", "").replace(",", "\n") if qtype in ("single", "multi")
                         else f.get("correct", ""))
    if qtype in ("single", "multi"):
        if len(options) < 2:
            errors.append(t("A choice question needs at least two options (one per line)."))
        idx: list[int] = []
        for c in correct_raw:
            if c.isdigit() and 1 <= int(c) <= len(options) and int(c) - 1 not in idx:
                idx.append(int(c) - 1)
            else:
                errors.append(t("“{v}” is not an option number between 1 and {n}.", v=c[:20], n=len(options)))
        if not idx:
            errors.append(t("Enter the number of the correct option."))
        elif qtype == "single" and len(idx) != 1:
            errors.append(t("A single-choice question has exactly one correct option."))
        q.options, q.correct = json.dumps(options), json.dumps(sorted(idx))
    elif qtype == "short":
        answers = [c[:500] for c in correct_raw][:50]
        if not answers:
            errors.append(t("Enter at least one accepted answer."))
        q.options, q.correct = "[]", json.dumps(answers)
    else:
        q.options, q.correct = "[]", "[]"
    return errors


def _question_form_values(q: QuizQuestion | None) -> dict:
    if request.method == "POST":
        return {k: request.form.get(k, "") for k in ("qtype", "text", "text_az", "options", "correct", "points",
                                                     "negative_points", "hint", "hint_penalty", "case_sensitive")}
    if q is None:
        return {"qtype": "short", "points": 1, "negative_points": 0, "hint_penalty": 0}
    correct = q.correct_list()
    return {"qtype": q.qtype, "text": q.text, "text_az": q.text_az or "", "options": "\n".join(q.option_list()),
            "correct": ", ".join(str(int(c) + 1) for c in correct) if q.qtype in ("single", "multi")
            else "\n".join(str(c) for c in correct),
            "points": q.points, "negative_points": q.negative_points, "hint": q.hint or "",
            "hint_penalty": q.hint_penalty, "case_sensitive": "y" if q.case_sensitive else ""}


def _attempt_count(ev: Event) -> int:
    return db.session.scalar(db.select(func.count(QuizAttempt.id)).where(QuizAttempt.event_id == ev.id)) or 0


@bp.get("/events/<int:event_id>/questions")
@admin_required
def quiz_questions(event_id: int):
    ev = _quiz_event(event_id)
    return render_template("admin/questions.html", ev=ev, questions=list(ev.questions), form=CsrfForm(),
                           labels=QTYPE_LABELS, attempts=_attempt_count(ev),
                           total=sum(q.points for q in ev.questions))


@bp.route("/events/<int:event_id>/questions/new", methods=["GET", "POST"])
@admin_required
def quiz_question_new(event_id: int):
    ev = _quiz_event(event_id)
    if request.method == "POST" and _csrf_ok():
        q = QuizQuestion(event_id=ev.id, position=len(ev.questions))
        errors = _question_from_form(q)
        if not errors:
            db.session.add(q)
            db.session.flush()
            _log("quiz.question.create", f"event #{ev.id} q#{q.id}")
            db.session.commit()
            flash(t("Question added."), "success")
            if request.form.get("again"):
                return redirect(url_for("admin.quiz_question_new", event_id=ev.id))
            return redirect(url_for("admin.quiz_questions", event_id=ev.id))
        for e in errors:
            flash(e, "error")
    return render_template("admin/question_form.html", ev=ev, q=None, v=_question_form_values(None),
                           form=CsrfForm(), labels=QTYPE_LABELS, types=QUESTION_TYPES)


@bp.route("/quiz/questions/<int:question_id>/edit", methods=["GET", "POST"])
@admin_required
def quiz_question_edit(question_id: int):
    q = db.get_or_404(QuizQuestion, question_id)
    ev = q.event
    if request.method == "POST" and _csrf_ok():
        errors = _question_from_form(q)
        if not errors:
            _log("quiz.question.edit", f"event #{ev.id} q#{q.id}")
            db.session.commit()
            flash(t("Question saved."), "success")
            return redirect(url_for("admin.quiz_questions", event_id=ev.id))
        db.session.rollback()
        for e in errors:
            flash(e, "error")
    allowed, max_mb, max_files = uploads.question_file_rules()
    return render_template("admin/question_form.html", ev=ev, q=q, v=_question_form_values(q),
                           form=CsrfForm(), labels=QTYPE_LABELS, types=QUESTION_TYPES,
                           attempts=_attempt_count(ev), file_exts=", ".join(allowed),
                           file_accept=",".join("." + e for e in allowed),
                           file_max_mb=max_mb, file_max_files=max_files)


@bp.post("/quiz/questions/<int:question_id>/<string:action>")
@admin_required
def quiz_question_action(question_id: int, action: str):
    if action not in ("delete", "duplicate", "up", "down"):
        abort(404)
    q = db.get_or_404(QuizQuestion, question_id)
    ev = q.event
    if _csrf_ok():
        if action == "delete":
            names = db.session.scalars(db.select(QuizAnswer.stored_name).where(
                QuizAnswer.question_id == q.id, QuizAnswer.stored_name.is_not(None))).all()
            names += [f.stored_name for f in q.files]  # attachments go with the question (cascade)
            ev.questions.remove(q)
            db.session.delete(q)
            quiz_svc.renumber(ev)
            _log("quiz.question.delete", f"event #{ev.id} q#{question_id}")
            db.session.commit()
            for n in names:
                uploads.remove(n)
            for att in db.session.scalars(db.select(QuizAttempt).where(
                    QuizAttempt.event_id == ev.id, QuizAttempt.submitted_at.is_not(None))):
                quiz_svc.recompute(att)
            db.session.commit()
            flash(t("Question deleted."), "success")
        elif action == "duplicate":
            quiz_svc.renumber(ev)
            for other in ev.questions:
                if other.position > q.position:
                    other.position += 1
            copy = quiz_svc.copy_question(q, position=q.position + 1)
            db.session.add(copy)
            db.session.flush()
            _log("quiz.question.duplicate", f"event #{ev.id} q#{q.id} -> q#{copy.id}")
            db.session.commit()
            flash(t("Question duplicated."), "success")
        else:
            quiz_svc.move(q, -1 if action == "up" else 1)
            db.session.commit()
    return redirect(url_for("admin.quiz_questions", event_id=ev.id) + f"#q{question_id}")


@bp.get("/events/<int:event_id>/questions/preview")
@admin_required
def quiz_preview(event_id: int):
    ev = _quiz_event(event_id)
    return render_template("admin/quiz_preview.html", ev=ev, questions=list(ev.questions), labels=QTYPE_LABELS)


@bp.get("/events/<int:event_id>/results")
@admin_required
def quiz_results(event_id: int):
    ev = _quiz_event(event_id)
    return render_template("admin/quiz_results.html", ev=ev, attempts=quiz_svc.results(ev),
                           pending=quiz_svc.pending_count(ev), max_score=sum(q.points for q in ev.questions))


@bp.get("/events/<int:event_id>/results.csv")
@admin_required
def quiz_results_csv(event_id: int):
    ev = _quiz_event(event_id)
    _log("quiz.results.export", f"event #{ev.id}")
    db.session.commit()
    return Response("﻿" + quiz_svc.results_csv(ev), mimetype="text/csv",
                    headers={"Content-Disposition": f"attachment; filename=quiz-{ev.id}-results.csv",
                             "Cache-Control": "private, no-store"})


@bp.get("/quiz/attempts/<int:attempt_id>")
@admin_required
def quiz_attempt(attempt_id: int):
    att = db.get_or_404(QuizAttempt, attempt_id)
    have = quiz_svc.answers_map(att)
    rows = [(q, have.get(q.id), quiz_svc.stored_value(q, have.get(q.id))) for q in att.event.questions]
    return render_template("admin/quiz_attempt.html", att=att, ev=att.event, rows=rows, form=CsrfForm(),
                           labels=QTYPE_LABELS, preview_types=uploads.PREVIEW_TYPES, human_size=uploads.human_size)


@bp.post("/quiz/answers/<int:answer_id>/grade")
@admin_required
def quiz_grade(answer_id: int):
    a = db.get_or_404(QuizAnswer, answer_id)
    att = a.attempt
    if _csrf_ok():
        if att.submitted_at is None:
            flash(t("This attempt has not been submitted yet."), "error")
        else:
            raw = (request.form.get("points") or "").strip()
            comment = (request.form.get("comment") or "").strip()
            points = None
            if raw != "":
                try:
                    points = int(raw)
                except ValueError:
                    flash(t("Points must be a whole number."), "error")
                    return redirect(url_for("admin.quiz_attempt", attempt_id=att.id))
            quiz_svc.manual_grade(a, points, comment)
            _log("quiz.grade", f"attempt #{att.id} answer #{a.id} points={a.points}")
            db.session.commit()
            flash(t("Saved. Score is now {n}.", n=att.score or 0), "success")
    return redirect(url_for("admin.quiz_attempt", attempt_id=att.id) + f"#a{answer_id}")


@bp.get("/quiz/answers/<int:answer_id>/file")
@admin_required
def quiz_answer_file(answer_id: int):
    a = db.get_or_404(QuizAnswer, answer_id)
    if not a.stored_name:
        abort(404)
    try:
        path = uploads.safe_path(a.stored_name)
    except uploads.UploadError:
        abort(404)
    if not path.is_file():
        abort(404)
    ext = uploads.extension(a.original_name or "")
    inline = request.args.get("view") == "1" and ext in PREVIEW_MIME
    resp = send_file(path, mimetype=PREVIEW_MIME.get(ext, "application/octet-stream") if inline
                     else "application/octet-stream", as_attachment=not inline,
                     download_name=a.original_name or "answer.bin")
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Cache-Control"] = "private, no-store"
    _preview_csp(resp)
    return resp


# ---- sequential mode, challenge order --------------------------------------------------------

@bp.post("/events/<int:event_id>/sequential")
@admin_required
def event_sequential(event_id: int):
    ev = _event_action(event_id)
    if ev is not None:
        raw = request.form.get("enabled")
        ev.sequential_mode = (not ev.sequential_mode) if raw is None else raw in ("1", "on", "true", "yes")
        _log("event.sequential", f"#{ev.id} {'on' if ev.sequential_mode else 'off'}")
        db.session.commit()
        flash(t("Sequential mode is on.") if ev.sequential_mode else t("Sequential mode is off."), "success")
    return redirect(url_for("admin.event_edit", event_id=event_id))


def _write_order(ev: Event, ordered_ids: list[int]) -> None:
    for pos, cid in enumerate(ordered_ids, start=1):
        db.session.execute(event_challenges.update()
                           .where(event_challenges.c.event_id == ev.id, event_challenges.c.challenge_id == cid)
                           .values(position=pos))


@bp.post("/events/<int:event_id>/order")
@admin_required
def event_order(event_id: int):
    """Either a full order (``order`` = ids, as repeated fields or comma-separated) or one move
    (``challenge_id`` + ``direction`` up/down). Positions are rewritten as 1..n."""
    ev = _event_action(event_id)
    if ev is None:
        return redirect(url_for("admin.event_edit", event_id=event_id))
    current = [c.id for c in access.ordered_challenges(ev, visible_only=False)]
    raw = ",".join(request.form.getlist("order"))
    if raw.strip():
        wanted = [int(x) for x in raw.replace(" ", "").split(",") if x.isdigit()]
        if sorted(wanted) != sorted(current) or len(set(wanted)) != len(wanted):
            flash(t("The order does not match this event's challenges."), "error")
            return redirect(url_for("admin.event_edit", event_id=event_id))
        new = wanted
    else:
        cid = request.form.get("challenge_id", type=int)
        direction = request.form.get("direction")
        if cid not in current or direction not in ("up", "down"):
            abort(400)
        i = current.index(cid)
        j = i - 1 if direction == "up" else i + 1
        new = list(current)
        if 0 <= j < len(new):
            new[i], new[j] = new[j], new[i]
    _write_order(ev, new)
    _log("event.order", f"#{ev.id} " + ",".join(map(str, new)))
    db.session.commit()
    flash(t("Order saved."), "success")
    return redirect(url_for("admin.event_edit", event_id=event_id))


# ---- hints -------------------------------------------------------------------------------------

HINT_MAX_COST = 10000
HINT_MAX_LEN = 5000


def _hint_fields() -> dict | None:
    """Validated text/text_az/cost from the form, or None (with a flash) when invalid."""
    text = (request.form.get("text") or "").strip()
    text_az = (request.form.get("text_az") or "").strip() or None
    cost = _int("cost", 0, 0, HINT_MAX_COST)
    if not text and not text_az:
        flash(t("The hint text is required."), "error")
        return None
    if len(text) > HINT_MAX_LEN or len(text_az or "") > HINT_MAX_LEN:
        flash(t("The hint is too long."), "error")
        return None
    if cost is None:
        flash(t("The hint cost must be a whole number from 0 to {max}.", max=HINT_MAX_COST), "error")
        return None
    return {"text": text or text_az, "text_az": text_az, "cost": cost}


def _hint_back(hint_or_item) -> str:
    item = hint_svc.item_of(hint_or_item) if isinstance(hint_or_item, Hint) else hint_or_item
    if isinstance(item, QuizQuestion):
        return url_for("admin.quiz_question_edit", question_id=item.id) + "#hints"
    return url_for("admin.challenge_edit", challenge_id=item.id) + "#hints"


def _add_hint(item, **owner):
    if _csrf_ok():
        fields = _hint_fields()
        if fields is not None:
            last = max((h.position for h in item.hints), default=0)
            h = Hint(position=last + 1, **owner, **fields)
            db.session.add(h)
            db.session.flush()
            _log("hint.add", f"{'q' if 'question_id' in owner else 'ch'}#{item.id} hint#{h.id} cost={h.cost}")
            db.session.commit()
            flash(t("Hint added."), "success")
    return redirect(_hint_back(item))


@bp.post("/challenges/<int:challenge_id>/hints/add")
@admin_required
def challenge_hint_add(challenge_id: int):
    ch = db.get_or_404(Challenge, challenge_id)
    return _add_hint(ch, challenge_id=ch.id)


@bp.post("/quiz/questions/<int:question_id>/hints/add")
@admin_required
def quiz_hint_add(question_id: int):
    q = db.get_or_404(QuizQuestion, question_id)
    return _add_hint(q, question_id=q.id)


@bp.post("/hints/<int:hint_id>/edit")
@admin_required
def hint_edit(hint_id: int):
    h = db.get_or_404(Hint, hint_id)
    if _csrf_ok():
        fields = _hint_fields()
        if fields is not None:
            # A new cost applies to later unlocks only; HintUnlock.cost_charged keeps what was paid.
            for k, v in fields.items():
                setattr(h, k, v)
            _log("hint.edit", f"hint#{h.id} cost={h.cost}")
            db.session.commit()
            flash(t("Hint saved."), "success")
    return redirect(_hint_back(h))


@bp.post("/hints/<int:hint_id>/delete")
@admin_required
def hint_delete(hint_id: int):
    h = db.get_or_404(Hint, hint_id)
    back = _hint_back(h)
    if _csrf_ok():
        question_id = h.question_id
        # Deleting a hint drops its unlocks too, which refunds what they cost.
        refunded = db.session.execute(db.delete(HintUnlock).where(HintUnlock.hint_id == h.id)).rowcount or 0
        db.session.delete(h)
        _log("hint.delete", f"hint#{hint_id} unlocks_removed={refunded}")
        db.session.commit()
        if question_id is not None and refunded:
            q = db.session.get(QuizQuestion, question_id)
            if q is not None:
                for att in db.session.scalars(db.select(QuizAttempt).where(
                        QuizAttempt.event_id == q.event_id, QuizAttempt.submitted_at.is_not(None))):
                    quiz_svc.recompute(att)
                db.session.commit()
        flash(t("Hint deleted."), "success")
    return redirect(back)


@bp.get("/events/<int:event_id>/hint-unlocks")
@admin_required
def event_hint_unlocks(event_id: int):
    ev = db.get_or_404(Event, event_id)
    rows = []
    for u in hint_svc.unlocks_for_admin(ev):
        item = hint_svc.item_of(u.hint) if u.hint is not None else None
        rows.append({
            "id": u.id,
            "user_id": u.user_id,
            "username": u.user.username if u.user is not None else None,
            "hint_id": u.hint_id,
            "item_kind": "question" if isinstance(item, QuizQuestion) else "challenge",
            "item_id": item.id if item is not None else None,
            "item_title": getattr(item, "title", None) or (f"#{getattr(item, 'position', '')}" if item else None),
            "cost_charged": u.cost_charged,
            "ip": u.ip,
            "created_at": u.created_at.isoformat() if u.created_at else None,
        })
    return jsonify(event_id=ev.id, unlocks=rows)


# ---- quiz question files -----------------------------------------------------------------------

@bp.post("/quiz/questions/<int:question_id>/files/add")
@admin_required
def quiz_question_file_add(question_id: int):
    q = db.get_or_404(QuizQuestion, question_id)
    back = url_for("admin.quiz_question_edit", question_id=q.id) + "#files"
    if not _csrf_ok():
        return redirect(back)
    allowed, max_mb, max_files = uploads.question_file_rules()
    files = uploads.files_from(request, "files")
    if not files:
        flash(t("Choose a file."), "error")
        return redirect(back)
    if len(q.files) + len(files) > max_files:
        flash(t("At most {n} files per question.", n=max_files), "error")
        return redirect(back)
    saved = []
    try:
        for fs in files:
            saved.append(uploads.save(fs, allowed, max_mb))
    except uploads.UploadError as e:
        for s_ in saved:
            uploads.remove(s_.stored_name)
        flash(t(e.msg, **e.args_), "error")
        return redirect(back)
    for s_ in saved:
        db.session.add(QuestionFile(question_id=q.id, stored_name=s_.stored_name, original_name=s_.original_name,
                                    size=s_.size, sha256=s_.sha256))
    _log("quiz.question.file.add", f"q#{q.id} " + ", ".join(s_.original_name for s_ in saved))
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        for s_ in saved:
            uploads.remove(s_.stored_name)
        raise
    flash(t("File uploaded."), "success")
    return redirect(back)


@bp.post("/quiz/questions/<int:question_id>/files/<int:file_id>/delete")
@admin_required
def quiz_question_file_delete(question_id: int, file_id: int):
    f = db.get_or_404(QuestionFile, file_id)
    if f.question_id != question_id:
        abort(404)
    if _csrf_ok():
        name = f.stored_name
        db.session.delete(f)
        _log("quiz.question.file.delete", f"q#{question_id} {f.original_name}")
        db.session.commit()
        uploads.remove(name)
        flash(t("File deleted."), "success")
    return redirect(url_for("admin.quiz_question_edit", question_id=question_id) + "#files")


@bp.get("/uploads/usage.json")
@admin_required
def uploads_usage():
    return jsonify(uploads.disk_usage())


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


# ---- manual answers (write-ups and files) ----------------------------------------------------

def _preview_csp(resp):
    """Lock down a player-uploaded file served from our origin (L4).

    Images get a script-free sandbox. PDFs cannot be sandboxed (Chrome then refuses to render them),
    so they get a policy that forbids scripts, forms and framing."""
    if resp.mimetype.startswith("image/"):
        resp.headers["Content-Security-Policy"] = ("default-src 'none'; img-src 'self'; "
                                                   "style-src 'unsafe-inline'; sandbox")
    else:
        resp.headers["Content-Security-Policy"] = ("default-src 'none'; img-src 'self'; "
                                                   "style-src 'unsafe-inline'; object-src 'self'; "
                                                   "form-action 'none'; frame-ancestors 'none'")
    return resp


PREVIEW_MIME = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "gif": "image/gif",
                "webp": "image/webp", "pdf": "application/pdf"}


def _answer_filters() -> dict:
    status = request.args.get("status", "")
    return {"challenge_id": request.args.get("challenge_id", type=int),
            "user": request.args.get("user", "").strip()[:64],
            "status": status if status in ANSWER_STATUSES else ""}


@bp.get("/answers")
@admin_required
def answers():
    f = _answer_filters()
    stmt = db.select(AnswerSubmission).order_by(AnswerSubmission.id.desc())
    if f["challenge_id"]:
        stmt = stmt.where(AnswerSubmission.challenge_id == f["challenge_id"])
    if f["status"]:
        stmt = stmt.where(AnswerSubmission.status == f["status"])
    if f["user"]:
        like = "%" + f["user"].replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        stmt = stmt.join(User, User.id == AnswerSubmission.user_id).where(User.username.ilike(like, escape="\\"))
    page = db.paginate(stmt, per_page=PER_PAGE, error_out=False)
    pending = db.session.scalar(db.select(func.count(AnswerSubmission.id))
                                .where(AnswerSubmission.status == "pending")) or 0
    challenges = db.session.scalars(db.select(Challenge).where(Challenge.answer_type != "flag")
                                    .order_by(Challenge.title)).all()
    args = {k: v for k, v in f.items() if v}
    return render_template("admin/answers.html", page=page, filters=f, args=args, challenges=challenges,
                           statuses=ANSWER_STATUSES, pending=pending, form=CsrfForm(),
                           preview_types=uploads.PREVIEW_TYPES, image_types=uploads.IMAGE_TYPES,
                           human_size=uploads.human_size)


@bp.get("/answers/files/<int:file_id>/view")
@admin_required
def answer_file_view(file_id: int):
    """Inline preview of an image or PDF answer file (admins only)."""
    f = db.get_or_404(AnswerFile, file_id)
    mime = PREVIEW_MIME.get(f.ext)
    if mime is None:
        abort(404)
    try:
        path = uploads.safe_path(f.stored_name)
    except uploads.UploadError:
        abort(404)
    if not path.is_file():
        abort(404)
    resp = send_file(path, mimetype=mime, as_attachment=False, download_name=f.original_name)
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Cache-Control"] = "private, no-store"
    _preview_csp(resp)
    return resp


def _review(answer_id: int, status: str, points: int, comment: str) -> bool:
    """Move a pending answer to ``status``; False if someone else reviewed it first."""
    res = db.session.execute(
        db.update(AnswerSubmission)
        .where(AnswerSubmission.id == answer_id, AnswerSubmission.status == "pending")
        .values(status=status, points=points, comment=comment or None,
                reviewer_id=current_user.id, reviewed_at=utcnow()))
    return res.rowcount == 1


def _back_to_answers():
    nxt = request.form.get("next", "")
    if nxt.startswith("/admin/answers") and "//" not in nxt:
        return redirect(nxt)
    return redirect(url_for("admin.answers"))


@bp.post("/answers/<int:answer_id>/approve")
@admin_required
def answer_approve(answer_id: int):
    if not CsrfForm().validate_on_submit():
        abort(400)
    a = db.get_or_404(AnswerSubmission, answer_id)
    points = request.form.get("points", type=int)
    if points is None:
        points = a.challenge.points
    points = max(0, min(points, 10000))
    if a.event_id is not None:  # opened hints are deducted from the approved points (floor 0)
        ev = db.session.get(Event, a.event_id)
        if ev is not None:
            points = hint_svc.net_points(points, hint_svc.solve_cost(ev, a.user_id, a.challenge))
    comment = request.form.get("comment", "").strip()[:2000]
    if not _review(a.id, "approved", points, comment):
        db.session.rollback()
        flash(t("This answer was already reviewed."), "error")
        return _back_to_answers()
    awarded = points
    if a.event_id is not None:
        try:
            with db.session.begin_nested():
                db.session.add(Solve(event_id=a.event_id, user_id=a.user_id, challenge_id=a.challenge_id,
                                     points_awarded=points))
        except IntegrityError:  # already solved (flag or another answer): never award twice
            awarded = 0
            db.session.execute(db.update(AnswerSubmission).where(AnswerSubmission.id == a.id).values(points=0))
    db.session.commit()
    _log("answer.approve", f"answer #{a.id} {a.user.username} -> {a.challenge.title}: {awarded} pts")
    if awarded == points:
        flash(t("Answer approved: {points} points awarded.", points=awarded), "success")
    else:
        flash(t("Answer approved, but the player had already solved this challenge, so no points were added."), "success")
    return _back_to_answers()


@bp.post("/answers/<int:answer_id>/reject")
@admin_required
def answer_reject(answer_id: int):
    if not CsrfForm().validate_on_submit():
        abort(400)
    a = db.get_or_404(AnswerSubmission, answer_id)
    comment = request.form.get("comment", "").strip()[:2000]
    if not _review(a.id, "rejected", 0, comment):
        db.session.rollback()
        flash(t("This answer was already reviewed."), "error")
        return _back_to_answers()
    db.session.commit()
    _log("answer.reject", f"answer #{a.id} {a.user.username} -> {a.challenge.title}")
    flash(t("Answer rejected."), "success")
    return _back_to_answers()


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
