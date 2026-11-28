"""Challenge import / export.

Exports never contain plaintext flags: only the salted HMAC pairs. Those hashes are
peppered with FLAG_PEPPER, so they only validate on an instance with the same pepper;
each record carries a short ``pepper_id`` fingerprint so imports can detect a mismatch.

Imports accept either hashed pairs (from an export) or plaintext ``flag`` /
``extra_flags`` for authoring by hand. Every row is validated into a report first;
nothing is written until the admin confirms.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import re
from dataclasses import dataclass, field

from flask import current_app

from ..extensions import db
from ..models import CATEGORIES, DIFFICULTIES, Challenge, Event
from ..security import csv_safe

FORMAT_VERSION = 1
MAX_ROWS = 500
HEX32 = re.compile(r"^[0-9a-f]{32}$")
HEX64 = re.compile(r"^[0-9a-f]{64}$")

CSV_COLUMNS = ["title", "category", "difficulty", "points", "description", "hint", "title_az",
               "description_az", "is_visible", "case_insensitive", "events", "flag", "extra_flags",
               "flag_salt", "flag_hash", "extra_flag_hashes", "pepper_id"]


def pepper_id() -> str:
    return hashlib.sha256(current_app.config["FLAG_PEPPER"].encode()).hexdigest()[:12]


# --------------------------------------------------------------------------- export
def _record(ch: Challenge) -> dict:
    return {
        "title": ch.title, "category": ch.category, "difficulty": ch.difficulty, "points": ch.points,
        "description": ch.description or "", "hint": ch.hint or "", "title_az": ch.title_az or "",
        "description_az": ch.description_az or "", "is_visible": bool(ch.is_visible),
        "case_insensitive": bool(ch.case_insensitive),
        "events": sorted(e.title for e in ch.events) if hasattr(ch, "events") else [],
        "flag_salt": ch.flag_salt, "flag_hash": ch.flag_hash,
        "extra_flag_hashes": [list(p) for p in ch.flag_pairs()[1:]],
        "pepper_id": pepper_id(),
    }


def _challenge_events(challenges: list[Challenge]) -> dict[int, list[str]]:
    out: dict[int, list[str]] = {c.id: [] for c in challenges}
    for ev in db.session.scalars(db.select(Event)).all():
        for c in ev.challenges:
            if c.id in out:
                out[c.id].append(ev.title)
    return out


def export_records(challenges: list[Challenge]) -> list[dict]:
    evs = _challenge_events(challenges)
    rows = []
    for ch in challenges:
        rec = _record(ch)
        rec["events"] = sorted(evs.get(ch.id, []))
        rows.append(rec)
    return rows


def export_json(challenges: list[Challenge]) -> str:
    return json.dumps({"format": "ctf-challenges", "version": FORMAT_VERSION,
                       "challenges": export_records(challenges)}, indent=2, ensure_ascii=False)


def export_csv(challenges: list[Challenge]) -> str:
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=CSV_COLUMNS, extrasaction="ignore")
    w.writeheader()
    for rec in export_records(challenges):
        row = dict(rec)
        row["is_visible"] = "1" if rec["is_visible"] else "0"
        row["case_insensitive"] = "1" if rec["case_insensitive"] else "0"
        row["events"] = "\n".join(rec["events"])
        row["extra_flag_hashes"] = json.dumps(rec["extra_flag_hashes"]) if rec["extra_flag_hashes"] else ""
        row["flag"] = row["extra_flags"] = ""
        w.writerow({k: csv_safe(str(v)) if isinstance(v, str) else v for k, v in row.items()})
    return buf.getvalue()


# --------------------------------------------------------------------------- import
@dataclass
class RowResult:
    index: int                 # 1-based row number in the file
    title: str
    action: str = "create"     # create | update | error
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    data: dict = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return not self.errors


def _bool(v, default: bool) -> bool:
    if v is None or v == "":
        return default
    if isinstance(v, bool):
        return v
    s = str(v).strip().lower()
    if s in {"1", "true", "yes", "y", "on"}:
        return True
    if s in {"0", "false", "no", "n", "off"}:
        return False
    raise ValueError(f"not a yes/no value: {v!r}")


def _text(v) -> str:
    s = "" if v is None else str(v)
    # Undo csv_safe's leading apostrophe on values that were neutralised on export.
    if s[:2] in {"'=", "'+", "'-", "'@", "'\t", "'\r"}:
        s = s[1:]
    return s


def _lines(v) -> list[str]:
    if isinstance(v, list):
        return [str(x).strip() for x in v if str(x).strip()]
    return [x.strip() for x in _text(v).splitlines() if x.strip()]


def _pick(value: str, options: tuple[str, ...]) -> str | None:
    for o in options:
        if o.lower() == value.strip().lower():
            return o
    return None


def parse_upload(filename: str, raw: bytes) -> list[dict]:
    """Return raw row dicts. Raises ValueError with a readable message on a malformed file."""
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ValueError("File must be UTF-8 encoded.")
    name = (filename or "").lower()
    if name.endswith(".json") or text.lstrip().startswith(("{", "[")):
        try:
            doc = json.loads(text)
        except json.JSONDecodeError as e:
            raise ValueError(f"Invalid JSON: {e.msg} (line {e.lineno}).")
        rows = doc.get("challenges") if isinstance(doc, dict) else doc
        if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
            raise ValueError('JSON must be a list of challenge objects or {"challenges": [...]}.')
    else:
        reader = csv.DictReader(io.StringIO(text))
        if not reader.fieldnames or "title" not in [f.strip() for f in reader.fieldnames]:
            raise ValueError("CSV must have a header row with at least a 'title' column.")
        rows = [{(k or "").strip(): v for k, v in r.items()} for r in reader]
    if not rows:
        raise ValueError("The file contains no challenges.")
    if len(rows) > MAX_ROWS:
        raise ValueError(f"At most {MAX_ROWS} challenges per import.")
    return rows


def validate_rows(rows: list[dict]) -> list[RowResult]:
    existing = {c.title.lower(): c for c in db.session.scalars(db.select(Challenge)).all()}
    event_titles = {e.title.lower(): e.title for e in db.session.scalars(db.select(Event)).all()}
    pid = pepper_id()
    seen: set[str] = set()
    results = []
    for i, r in enumerate(rows, start=1):
        title = _text(r.get("title")).strip()
        res = RowResult(index=i, title=title or f"(row {i})")
        err, warn = res.errors.append, res.warnings.append
        d: dict = {"title": title}

        if not title:
            err("Title is required.")
        elif len(title) > 120:
            err("Title is longer than 120 characters.")
        elif title.lower() in seen:
            err("Duplicate title in this file.")
        seen.add(title.lower())

        cat = _pick(_text(r.get("category")), CATEGORIES)
        if not cat:
            err(f"Category must be one of {', '.join(CATEGORIES)}.")
        d["category"] = cat
        diff = _pick(_text(r.get("difficulty")) or "Easy", DIFFICULTIES)
        if not diff:
            err(f"Difficulty must be one of {', '.join(DIFFICULTIES)}.")
        d["difficulty"] = diff
        try:
            pts = int(str(r.get("points", "")).strip())
            if not 1 <= pts <= 10000:
                raise ValueError
            d["points"] = pts
        except (TypeError, ValueError):
            err("Points must be a whole number from 1 to 10000.")

        for key, limit in (("description", 10000), ("hint", 2000), ("title_az", 120), ("description_az", 10000)):
            val = _text(r.get(key))
            if len(val) > limit:
                err(f"{key} is longer than {limit} characters.")
            d[key] = val
        for key, default in (("is_visible", True), ("case_insensitive", False)):
            try:
                d[key] = _bool(r.get(key), default)
            except ValueError as e:
                err(f"{key}: {e}.")

        # Flags: plaintext takes precedence over hashes.
        flag = _text(r.get("flag")).strip()
        extras = _lines(r.get("extra_flags"))
        if len(flag) > 200 or any(len(x) > 200 for x in extras):
            err("Flags must be at most 200 characters.")
        if len(extras) > 50:
            err("At most 50 extra flags.")
        salt, fhash = _text(r.get("flag_salt")).strip(), _text(r.get("flag_hash")).strip()
        extra_hashes = r.get("extra_flag_hashes") or []
        if isinstance(extra_hashes, str):
            try:
                extra_hashes = json.loads(extra_hashes) if extra_hashes.strip() else []
            except ValueError:
                err("extra_flag_hashes is not valid JSON.")
                extra_hashes = []
        has_hash = bool(salt or fhash)
        if has_hash and not (HEX32.match(salt) and HEX64.match(fhash)):
            err("flag_salt/flag_hash are malformed.")
        if not isinstance(extra_hashes, list) or not all(
                isinstance(p, list) and len(p) == 2 and HEX32.match(str(p[0])) and HEX64.match(str(p[1]))
                for p in extra_hashes):
            err("extra_flag_hashes must be a list of [salt, hash] pairs.")
            extra_hashes = []
        src_pid = _text(r.get("pepper_id")).strip()
        if has_hash and not flag:
            if src_pid and src_pid != pid:
                err("Hashed flags come from an instance with a different FLAG_PEPPER; supply a plaintext flag.")
            elif not src_pid:
                warn("Hashed flags have no pepper_id; they only work if FLAG_PEPPER matches the source.")
        d.update(flag=flag, extra_flags=extras if extras else None,
                 flag_salt=salt if (has_hash and not flag) else None,
                 flag_hash=fhash if (has_hash and not flag) else None,
                 extra_flag_hashes=extra_hashes if (extra_hashes and not extras) else None)

        target = existing.get(title.lower()) if title else None
        res.action = "update" if target else "create"
        if not target and not flag and not has_hash:
            err("A flag (or flag_salt + flag_hash) is required for a new challenge.")
        if target and not flag and not has_hash and d.get("case_insensitive") != bool(target.case_insensitive):
            err("Changing case sensitivity needs the flag re-supplied.")

        evs = []
        for name in _lines(r.get("events")):
            if name.lower() in event_titles:
                evs.append(event_titles[name.lower()])
            else:
                warn(f"Event '{name}' doesn't exist; skipped.")
        d["events"] = evs

        if res.errors:
            res.action = "error"
        res.data = d
        results.append(res)
    return results


def apply_rows(results: list[RowResult]) -> tuple[int, int]:
    """Write valid rows. Returns (created, updated). Caller commits."""
    existing = {c.title.lower(): c for c in db.session.scalars(db.select(Challenge)).all()}
    events = {e.title: e for e in db.session.scalars(db.select(Event)).all()}
    created = updated = 0
    for res in results:
        if not res.ok:
            continue
        d = res.data
        ch = existing.get(d["title"].lower())
        if ch is None:
            ch = Challenge(title=d["title"])
            db.session.add(ch)
            created += 1
        else:
            updated += 1
        ch.category, ch.difficulty, ch.points = d["category"], d["difficulty"], d["points"]
        ch.description = d["description"]
        ch.hint = d["hint"] or None
        ch.title_az = d["title_az"] or None
        ch.description_az = d["description_az"] or None
        ch.is_visible = d["is_visible"]
        ch.case_insensitive = d["case_insensitive"]
        if d["flag"]:
            ch.set_flags(d["flag"], d["extra_flags"] or [])
        elif d["flag_hash"]:
            ch.flag_salt, ch.flag_hash = d["flag_salt"], d["flag_hash"]
            ch.extra_flags = json.dumps(d["extra_flag_hashes"] or [])
        elif d["extra_flags"] is not None:
            ch.set_flags(None, d["extra_flags"])
        for name in d["events"]:
            ev = events.get(name)
            if ev is not None and ch not in ev.challenges:
                ev.challenges.append(ch)
    db.session.flush()
    return created, updated


def results_to_payload(results: list[RowResult]) -> str:
    return json.dumps([r.data for r in results if r.ok], ensure_ascii=False)
