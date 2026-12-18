"""Shared upload handling for challenge files and answer attachments.

* the extension (compound ones such as .tar.gz included) must be in a configured allow-list;
* the content must match the extension's magic bytes (zip = PK, gzip = 1f8b, tar.gz = gzip with a
  tar header inside, images/PDF by signature, text = no NUL bytes);
* files are stored under a random hex name in UPLOAD_FOLDER (outside static/) and only served by
  authenticated routes; the original name is kept (secure_filename'd) for display only;
* archives are never extracted. For tar.gz only the first 512 decompressed bytes are read, so a
  gzip bomb cannot exhaust memory or disk.
"""
from __future__ import annotations

import gzip
import hashlib
import io
import secrets
import zlib
from dataclasses import dataclass
from pathlib import Path

from flask import current_app
from werkzeug.utils import secure_filename

# Longest first, so "x.tar.gz" is "tar.gz", not "gz".
COMPOUND = ("tar.gz", "tar.bz2", "tar.xz")
CHUNK = 64 * 1024


class UploadError(ValueError):
    """A user-facing rejection. ``msg`` is an i18n key, ``args`` fill its placeholders."""

    def __init__(self, msg: str, **args):
        super().__init__(msg)
        self.msg, self.args_ = msg, args


def upload_dir() -> Path:
    d = Path(current_app.config.get("UPLOAD_FOLDER") or Path(current_app.root_path).parent / "uploads")
    d.mkdir(parents=True, exist_ok=True)
    return d


def extension(filename: str) -> str:
    name = (filename or "").lower().strip()
    for ext in COMPOUND:
        if name.endswith("." + ext) and len(name) > len(ext) + 1:
            return ext
    if "." not in name.strip("."):
        return ""
    return name.rsplit(".", 1)[1]


def display_name(filename: str, ext: str) -> str:
    """secure_filename() but never losing the extension (it is what the user downloads)."""
    name = secure_filename(filename or "") or "file"
    if ext and not name.lower().endswith("." + ext):
        name = f"{name.rsplit('.', 1)[0] if '.' in name else name}.{ext}"
    return name[:200]


# --------------------------------------------------------------------------- magic bytes
def _is_tar(block: bytes) -> bool:
    return len(block) >= 262 and block[257:262] == b"ustar"


def _gunzip_head(head: bytes, path: Path | None) -> bytes:
    """First 512 decompressed bytes of a gzip stream, reading compressed data in small chunks."""
    d = zlib.decompressobj(16 + zlib.MAX_WBITS)
    out = b""
    try:
        if path is None:
            return d.decompress(head, 512)
        with open(path, "rb") as fh:
            while len(out) < 512:
                chunk = fh.read(CHUNK)
                if not chunk:
                    break
                out += d.decompress(chunk, 512 - len(out))
                while d.unconsumed_tail and len(out) < 512:
                    out += d.decompress(d.unconsumed_tail, 512 - len(out))
    except zlib.error:
        return b""
    return out


def _text_ok(head: bytes) -> bool:
    return b"\x00" not in head


SIGNATURES: dict[str, tuple[bytes, ...]] = {
    "zip": (b"PK\x03\x04", b"PK\x05\x06"),
    "docx": (b"PK\x03\x04",),
    "gz": (b"\x1f\x8b",),
    "tgz": (b"\x1f\x8b",),
    "tar.gz": (b"\x1f\x8b",),
    "7z": (b"7z\xbc\xaf\x27\x1c",),
    "rar": (b"Rar!\x1a\x07",),
    "bz2": (b"BZh",),
    "tar.bz2": (b"BZh",),
    "xz": (b"\xfd7zXZ\x00",),
    "tar.xz": (b"\xfd7zXZ\x00",),
    "png": (b"\x89PNG\r\n\x1a\n",),
    "jpg": (b"\xff\xd8\xff",),
    "jpeg": (b"\xff\xd8\xff",),
    "gif": (b"GIF87a", b"GIF89a"),
    "pdf": (b"%PDF-",),
    "pcap": (b"\xd4\xc3\xb2\xa1", b"\xa1\xb2\xc3\xd4", b"\x4d\x3c\xb2\xa1", b"\xa1\xb2\x3c\x4d"),
    "pcapng": (b"\x0a\x0d\x0d\x0a",),
    "elf": (b"\x7fELF",),
    "exe": (b"MZ",),
    "mp3": (b"ID3", b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"),
}
TEXT_TYPES = {"txt", "py", "c", "js", "json", "csv"}
IMAGE_TYPES = {"png", "jpg", "jpeg", "gif", "webp"}
PREVIEW_TYPES = IMAGE_TYPES | {"pdf"}


def content_matches(ext: str, head: bytes, path: Path | None = None) -> bool:
    """Does the content look like ``ext``? ``head`` is the first 4 KiB, ``path`` the full file."""
    if ext in SIGNATURES and not head.startswith(SIGNATURES[ext]):
        return False
    if ext == "tar.gz" or ext == "tgz":
        return _is_tar(_gunzip_head(head, path))
    if ext == "tar":
        return _is_tar(head)
    if ext == "webp":
        return head[:4] == b"RIFF" and head[8:12] == b"WEBP"
    if ext == "wav":
        return head[:4] == b"RIFF" and head[8:12] == b"WAVE"
    if ext == "mp4":
        return head[4:8] == b"ftyp"
    if ext in TEXT_TYPES:
        return _text_ok(head)
    if ext == "bin":
        return True  # arbitrary binary by definition
    return ext in SIGNATURES


# --------------------------------------------------------------------------- saving
@dataclass
class Saved:
    stored_name: str
    original_name: str
    size: int
    sha256: str
    ext: str


def save(fs, allowed: list[str], max_mb: int) -> Saved:
    """Validate and store one werkzeug FileStorage. Raises UploadError; leaves nothing on failure."""
    raw_name = getattr(fs, "filename", "") or ""
    ext = extension(raw_name)
    if not raw_name or not ext or ext not in {e.lower() for e in allowed}:
        raise UploadError("File type not allowed: {name}. Allowed: {allowed}.",
                          name=secure_filename(raw_name) or "?", allowed=", ".join(allowed))
    limit = max_mb * 1024 * 1024
    folder = upload_dir()
    stored = secrets.token_hex(16) + ".bin"
    dest = safe_path(stored, folder)
    tmp = dest.with_suffix(".part")
    digest = hashlib.sha256()
    size = 0
    head = b""
    try:
        with open(tmp, "wb") as out:
            while True:
                chunk = fs.stream.read(CHUNK)
                if not chunk:
                    break
                size += len(chunk)
                if size > limit:
                    raise UploadError("{name} is too large (max {mb} MB).",
                                      name=display_name(raw_name, ext), mb=max_mb)
                if len(head) < 4096:
                    head += chunk[:4096 - len(head)]
                digest.update(chunk)
                out.write(chunk)
        if size == 0:
            raise UploadError("{name} is empty.", name=display_name(raw_name, ext))
        if not content_matches(ext, head, tmp):
            raise UploadError("{name}: the content does not match the .{ext} file type.",
                              name=display_name(raw_name, ext), ext=ext)
        tmp.replace(dest)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return Saved(stored, display_name(raw_name, ext), size, digest.hexdigest(), ext)


def safe_path(stored_name: str, folder: Path | None = None) -> Path:
    """Resolve a stored name inside the upload folder; refuse anything that escapes it."""
    folder = (folder or upload_dir()).resolve()
    name = stored_name or ""
    if not name or name != Path(name).name or name.startswith("."):
        raise UploadError("Invalid file.")
    p = (folder / name).resolve()
    if p.parent != folder:
        raise UploadError("Invalid file.")
    return p


def remove(stored_name: str | None) -> None:
    if not stored_name:
        return
    try:
        safe_path(stored_name).unlink(missing_ok=True)
    except (UploadError, OSError):
        pass


def human_size(n: int | None) -> str:
    n = n or 0
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n} B"


# Fallback allow-list for quiz question files, used when the config does not define one.
QUESTION_FILE_EXTENSIONS = ("zip", "gz", "tar", "pdf", "png", "jpg", "txt", "pcap")


def question_file_rules() -> tuple[list[str], int, int]:
    """(allowed extensions, max MB per file, max files per question) for quiz question files.

    The config may narrow the list but never widen it beyond QUESTION_FILE_EXTENSIONS."""
    cfg = current_app.config
    allowed = [e for e in (cfg.get("QUESTION_FILE_EXTENSIONS") or QUESTION_FILE_EXTENSIONS)
               if e in QUESTION_FILE_EXTENSIONS]
    return allowed, int(cfg.get("QUESTION_FILE_MAX_MB") or 25), int(cfg.get("QUESTION_MAX_FILES") or 10)


def disk_usage(folder: Path | None = None) -> dict:
    """Total size and count of stored uploads (top level of the upload folder, temp files excluded)."""
    folder = folder or upload_dir()
    total = count = 0
    try:
        entries = list(folder.iterdir())
    except OSError:
        entries = []
    for p in entries:
        try:
            if p.is_file() and not p.is_symlink() and not p.name.startswith(".") and p.suffix != ".part":
                total += p.stat().st_size
                count += 1
        except OSError:
            continue
    return {"bytes": total, "files": count, "human": human_size(total)}


def files_from(request, field: str) -> list:
    return [f for f in request.files.getlist(field) if f and f.filename]


# Kept for tests and callers that hold bytes.
def matches_bytes(ext: str, data: bytes) -> bool:
    head = data[:4096]
    if ext in ("tar.gz", "tgz"):
        if not head.startswith(b"\x1f\x8b"):
            return False
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(data)) as g:
                return _is_tar(g.read(512))
        except (OSError, EOFError):
            return False
    return content_matches(ext, head)
