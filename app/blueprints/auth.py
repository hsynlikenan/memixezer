"""Login-only authentication: login, logout, forced first-login password change.

There is no self-registration; accounts are created by an admin (bulk service).
"""
from ..i18n import N_, t
from flask import Blueprint, current_app, flash, redirect, render_template, request, session, url_for
from flask_login import current_user, login_required, login_user, logout_user
from flask_wtf import FlaskForm
from wtforms import PasswordField, StringField
from wtforms.validators import DataRequired, EqualTo, Length

from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError

from ..extensions import client_ip, db, limiter
from ..forms import ProfileForm
from ..models import User, audit, utcnow
from ..ratelimit import blocked, cooldown, hit, ip_key, refund
from ..services.users import USER_NUM_RE
from ..security import burn_password_check, hash_password, is_safe_next, password_problems, verify_password

bp = Blueprint("auth", __name__)

DEFAULT_LOGIN_LIMIT = "5 per minute"


class LoginForm(FlaskForm):
    username = StringField("Username", validators=[DataRequired(), Length(max=64)])
    password = PasswordField("Password", validators=[DataRequired(), Length(max=128)])


class ChangePasswordForm(FlaskForm):
    current_password = PasswordField("Current password", validators=[DataRequired(), Length(max=128)])
    new_password = PasswordField("New password", validators=[DataRequired(), Length(max=128)])
    confirm = PasswordField(
        "Confirm new password",
        validators=[DataRequired(), EqualTo("new_password", message=N_("Passwords do not match."))],
    )


class CsrfOnlyForm(FlaskForm):
    """Carries only the CSRF token (used for logout)."""


def _ip_limit():
    return current_app.config.get("LOGIN_LIMIT_PER_IP", DEFAULT_LOGIN_LIMIT)


def _user_limit():
    return current_app.config.get("LOGIN_LIMIT_PER_USER", DEFAULT_LOGIN_LIMIT)


def _user_key():
    # Username AND client IP: a stranger hammering "user7" from elsewhere must not lock user7 out (M1).
    return "u:" + request.form.get("username", "").strip().lower()[:64] + "|" + client_ip()


def _login_page():
    return render_template("auth/login.html", form=LoginForm())


@bp.route("/login", methods=["GET", "POST"])
@limiter.limit(_ip_limit, methods=["POST"], scope="login-ip")
@limiter.limit(_user_limit, methods=["POST"], scope="login-user", key_func=_user_key)
def login():
    if current_user.is_authenticated:
        return redirect(url_for("main.index"))
    form = LoginForm()
    if request.method == "POST":
        # Anonymous form: one attempt per 10 s per client IP (atomic, shared by all workers).
        wait = hit(ip_key("login"))
        if wait:
            return blocked(wait, _login_page)
    if form.validate_on_submit():
        username = form.username.data.strip().lower()
        user = db.session.scalar(db.select(User).where(User.username == username))
        ok = False
        if user is None:
            burn_password_check(form.password.data)  # equalise timing for unknown users
        else:
            ok = verify_password(user.password_hash, form.password.data) and user.is_enabled
        if ok:
            refund(ip_key("login"))  # people sharing one NAT/campus IP are not slowed by a success
            session.clear()
            login_user(user)
            user.reset_display_name()  # a nickname from an earlier (expired) session never carries over
            user.last_login_at = user.last_seen_at = utcnow()
            audit("auth.login", actor=user, ip=client_ip())
            db.session.commit()
            if user.must_change_password:
                return redirect(url_for("auth.change_password"))
            nxt = request.args.get("next")
            return redirect(nxt if is_safe_next(nxt) else url_for("main.index"))
        audit("auth.login_failed", f"username={username[:64]}", ip=client_ip())
        db.session.commit()
        flash(t("Invalid username or password."), "error")
    return render_template("auth/login.html", form=form)


@bp.post("/logout")
@login_required
def logout():
    if CsrfOnlyForm().validate_on_submit():
        current_user.reset_display_name()
        audit("auth.logout", actor=current_user, ip=client_ip())
        db.session.commit()
        logout_user()
        session.clear()
    return redirect(url_for("auth.login"))


def _change_password_page():
    return render_template("auth/change_password.html", form=ChangePasswordForm(),
                           forced=current_user.must_change_password,
                           min_length=current_app.config["MIN_PASSWORD_LENGTH"])


@bp.route("/change-password", methods=["GET", "POST"])
@login_required
@limiter.limit("10 per hour", methods=["POST"], scope="change-password",
               key_func=lambda: f"cp:{current_user.get_id()}")  # L1: caps guessing of the current password
@cooldown("password", html=_change_password_page)
def change_password():
    form = ChangePasswordForm()
    if form.validate_on_submit():
        user = current_user._get_current_object()
        new = form.new_password.data
        if not verify_password(user.password_hash, form.current_password.data):
            flash(t("Current password is incorrect."), "error")
        elif new == form.current_password.data:
            flash(t("New password must differ from the current one."), "error")
        else:
            problems = password_problems(new, current_app.config["MIN_PASSWORD_LENGTH"], user.username)
            if problems:
                for p in problems:
                    flash(p, "error")
            else:
                user.password_hash = hash_password(new)
                user.must_change_password = False
                user.rotate_token()  # invalidates every other session
                audit("auth.password_changed", actor=user, ip=client_ip())
                db.session.commit()
                login_user(user)  # fresh session carrying the new token
                flash(t("Password updated."), "success")
                return redirect(url_for("main.index"))
    return render_template(
        "auth/change_password.html",
        form=form,
        forced=current_user.must_change_password,
        min_length=current_app.config["MIN_PASSWORD_LENGTH"],
    )


def display_name_problem(user: User, name: str) -> str | None:
    """Uniqueness rules beyond the format check in ProfileForm (case-insensitive)."""
    low = name.lower()
    if USER_NUM_RE.fullmatch(low) and low != (user.default_name or "").lower():
        return t("Names like user123 are reserved.")
    clash = db.session.scalar(
        db.select(User.id).where(
            User.id != user.id,
            or_(func.lower(User.display_name) == low, func.lower(User.username) == low,
                func.lower(User.default_name) == low)).limit(1))
    return t("That name is already taken.") if clash else None


def _profile_page():
    user = current_user._get_current_object()
    return render_template("auth/profile.html", form=ProfileForm(), user=user)


@bp.route("/profile", methods=["GET", "POST"])
@login_required
@cooldown("profile", html=_profile_page)
def profile():
    user = current_user._get_current_object()
    form = ProfileForm(data={"display_name": user.display_name})
    if form.validate_on_submit():
        name = form.display_name.data
        problem = display_name_problem(user, name)
        if problem:
            form.display_name.errors.append(problem)
        elif name != user.display_name:
            old = user.display_name
            user.display_name = name
            audit("user.display_name", f"{old} -> {name}", actor=user, ip=client_ip())
            try:
                db.session.commit()
            except IntegrityError:  # lost a race for the same name
                db.session.rollback()
                form.display_name.errors.append(t("That name is already taken."))
            else:
                flash(t("Display name updated. It resets when you log out."), "success")
                return redirect(url_for("auth.profile"))
        else:
            return redirect(url_for("auth.profile"))
    return render_template("auth/profile.html", form=form, user=user)
