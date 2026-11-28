"""Tiny EN/AZ translation layer.

English source strings are the keys; ``app/translations/az.json`` maps them to
Azerbaijani. A missing key falls back to English. The language comes from the
``lang`` cookie, then the browser's Accept-Language, then English.

JavaScript gets its strings from ``/i18n/<lang>.js`` (an external script, so the
strict CSP stays intact), which defines ``window.t(key, params)``.
"""
import hashlib
import json
import re
from pathlib import Path

from flask import Blueprint, Response, abort, current_app, g, has_request_context, redirect, request, url_for

LANGS = ("en", "az")
DEFAULT_LANG = "en"
COOKIE = "lang"
COOKIE_MAX_AGE = 365 * 24 * 3600

_ROOT = Path(__file__).resolve().parent
CATALOG_PATH = _ROOT / "translations" / "az.json"
JS_DIR = _ROOT / "static" / "js"

# Matches t("...") / N_("...") calls in Python, Jinja and JS source.
KEY_RE = re.compile(r"""(?<![\w.$])(?:t|N_)\(\s*(?:"((?:[^"\\]|\\.)*)"|'((?:[^'\\]|\\.)*)')""")

bp = Blueprint("i18n", __name__)

_catalogs: dict[str, dict[str, str]] = {}
_js_cache: dict[str, tuple[str, str]] = {}


def _unescape(raw: str) -> str:
    return raw.replace("\\\"", "\"").replace("\\'", "'").replace("\\\\", "\\")


def extract_keys(text: str) -> set[str]:
    return {_unescape(a or b) for a, b in KEY_RE.findall(text)}


def catalog(lang: str) -> dict[str, str]:
    if lang == "en":
        return {}
    if lang not in _catalogs:
        with open(CATALOG_PATH, encoding="utf-8") as fh:
            _catalogs[lang] = json.load(fh)
    return _catalogs[lang]


def current_lang() -> str:
    if has_request_context():
        return getattr(g, "lang", None) or resolve_lang()
    return DEFAULT_LANG


def resolve_lang() -> str:
    cookie = request.cookies.get(COOKIE)
    if cookie in LANGS:
        return cookie
    best = request.accept_languages.best_match(LANGS)
    return best if best in LANGS else DEFAULT_LANG


def N_(s: str) -> str:
    """Mark a string for translation without translating it yet."""
    return s


def t(key: str, **kw) -> str:
    text = catalog(current_lang()).get(key) or key
    return text.format(**kw) if kw else text


def localized(obj, field: str) -> str:
    """``title``/``description`` of a challenge in the current language (AZ when set)."""
    base = getattr(obj, field) or ""
    if current_lang() == "az":
        return getattr(obj, f"{field}_az", None) or base
    return base


def upper(s: str) -> str:
    """Locale-aware uppercase: Azerbaijani i→İ, ı→I."""
    if current_lang() == "az":
        s = s.replace("i", "İ")
    return s.upper()


def js_keys() -> list[str]:
    keys: set[str] = set()
    for path in sorted(JS_DIR.glob("*.js")):
        keys |= extract_keys(path.read_text(encoding="utf-8"))
    return sorted(keys)


def _js_bundle(lang: str) -> tuple[str, str]:
    if lang not in _js_cache or current_app.debug:
        cat = catalog(lang)
        strings = {k: cat[k] for k in js_keys() if k in cat}
        body = (
            "/* generated: UI strings for " + lang + " */\n"
            "window.I18N=" + json.dumps(strings, ensure_ascii=False, sort_keys=True) + ";\n"
            "window.t=function(k,p){var s=Object.prototype.hasOwnProperty.call(window.I18N,k)?window.I18N[k]:k;"
            "if(p)s=s.replace(/\\{(\\w+)\\}/g,function(m,n){return Object.prototype.hasOwnProperty.call(p,n)?p[n]:m;});"
            "return s;};\n"
        )
        _js_cache[lang] = (body, hashlib.sha256(body.encode()).hexdigest()[:10])
    return _js_cache[lang]


def js_url() -> str:
    lang = current_lang()
    return url_for("i18n.strings", lang=lang, v=_js_bundle(lang)[1])


@bp.get("/i18n/<lang>.js")
def strings(lang: str):
    if lang not in LANGS:
        abort(404)
    body, _ver = _js_bundle(lang)
    resp = Response(body, mimetype="application/javascript")
    resp.headers["Cache-Control"] = "public, max-age=86400"
    return resp


def _safe_next(nxt: str | None) -> bool:
    return bool(nxt) and nxt.startswith("/") and not nxt.startswith("//") and "\\" not in nxt


@bp.get("/lang/<code>")
def switch(code: str):
    nxt = request.args.get("next")
    target = nxt if _safe_next(nxt) else url_for("main.index")
    resp = redirect(target)
    if code in LANGS:
        resp.set_cookie(COOKIE, code, max_age=COOKIE_MAX_AGE, samesite="Lax", httponly=True,
                        secure=bool(current_app.config.get("SESSION_COOKIE_SECURE")))
    return resp


def init_app(app):
    app.register_blueprint(bp)
    app.jinja_env.globals.update(t=t, localized=localized, upper=upper, i18n_js_url=js_url)

    @app.before_request
    def _set_lang():
        g.lang = resolve_lang()

    @app.context_processor
    def _lang():
        lang = current_lang()
        return {"lang": lang, "other_langs": LANGS}
