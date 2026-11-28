import re

from flask_wtf import FlaskForm
from wtforms import IntegerField, StringField, TextAreaField
from wtforms.validators import DataRequired, NumberRange, Optional, ValidationError

from .i18n import t
from .services.users import MAX_BULK_USERS, parse_names

DISPLAY_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{3,20}$")


class BulkUserForm(FlaskForm):
    count = IntegerField("Number of accounts", validators=[Optional(), NumberRange(min=1, max=MAX_BULK_USERS)],
                         render_kw={"min": 1, "max": MAX_BULK_USERS, "inputmode": "numeric"})
    names = TextAreaField(
        "Or: one label per line (e.g. real names, admin-only)",
        render_kw={"rows": 10, "placeholder": "Ali Məmmədov\nLeyla Həsənova"},
    )

    def validate_names(self, field):
        names = parse_names(field.data)
        if not names and not self.count.data:
            raise ValidationError(t("Enter a number of accounts or at least one name."))
        if len(names) > MAX_BULK_USERS:
            raise ValidationError(t("At most {max} accounts per batch (got {n}).", max=MAX_BULK_USERS, n=len(names)))
        if any(len(n) > 80 for n in names):
            raise ValidationError(t("Each name must be at most 80 characters."))

    @property
    def parsed_names(self) -> list[str]:
        """Labels for the accounts; empty strings when only a count was given."""
        names = parse_names(self.names.data)
        return names or [""] * (self.count.data or 0)


class ProfileForm(FlaskForm):
    display_name = StringField("Display name", validators=[DataRequired()],
                               render_kw={"maxlength": 20, "autocomplete": "nickname", "spellcheck": "false"})

    def validate_display_name(self, field):
        field.data = (field.data or "").strip()
        if not DISPLAY_NAME_RE.fullmatch(field.data):
            raise ValidationError(t("Use 3–20 characters: letters, digits, _ or -."))
