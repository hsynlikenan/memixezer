"""Configuration. All secrets come from the environment (.env), never from code."""
import os
from datetime import timedelta


def _flag(name: str, default: bool = False) -> bool:
    return os.environ.get(name, "1" if default else "0").strip().lower() in ("1", "true", "yes", "on")


class Config:
    SECRET_KEY = os.environ.get("SECRET_KEY")
    FLAG_PEPPER = os.environ.get("FLAG_PEPPER")
    APP_NAME = os.environ.get("APP_NAME", "khazarctfdemo")
    # Logo: the part of APP_NAME rendered in gold (must be a suffix of APP_NAME).
    APP_NAME_ACCENT = os.environ.get("APP_NAME_ACCENT", "ctfdemo")

    # Filled in by create_app() (instance/ctf.db) when DATABASE_URL is not set.
    SQLALCHEMY_DATABASE_URI = os.environ.get("DATABASE_URL")
    SQLALCHEMY_TRACK_MODIFICATIONS = False

    # Session / cookies
    SESSION_COOKIE_NAME = "ctf_session"
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"
    SESSION_COOKIE_SECURE = _flag("SESSION_COOKIE_SECURE", False)
    # Number of reverse proxies in front of the app that append to X-Forwarded-For.
    # 0 = use the socket peer address (local dev). PythonAnywhere: 1.
    TRUSTED_PROXY_COUNT = int(os.environ.get("TRUSTED_PROXY_COUNT", "0"))
    PERMANENT_SESSION_LIFETIME = timedelta(hours=8)
    SESSION_REFRESH_EACH_REQUEST = True

    # CSRF
    WTF_CSRF_TIME_LIMIT = 8 * 3600

    # Uploads. Files live in UPLOAD_FOLDER (default <project>/uploads, outside static/) under
    # random names and are only served by login-protected routes.
    CHALLENGE_FILE_EXTENSIONS = ["zip", "gz", "tar", "tar.gz", "tgz", "7z", "rar", "bz2", "xz",
                                 "pcap", "pcapng", "txt", "pdf", "png", "jpg", "jpeg", "gif", "bin",
                                 "elf", "exe", "py", "c", "js", "json", "csv", "docx", "mp3", "wav", "mp4"]
    CHALLENGE_FILE_MAX_MB = int(os.environ.get("CHALLENGE_FILE_MAX_MB", "25"))
    CHALLENGE_MAX_FILES = 10
    SUBMISSION_FILE_EXTENSIONS = ["png", "jpg", "jpeg", "webp", "pdf", "zip", "gz", "tar", "tar.gz", "tgz",
                                  "7z", "rar"]
    SUBMISSION_FILE_MAX_MB = int(os.environ.get("SUBMISSION_FILE_MAX_MB", "10"))
    SUBMISSION_MAX_FILES = int(os.environ.get("SUBMISSION_MAX_FILES", "5"))
    # Files attached to quiz questions by admins (served to participants as attachments only).
    QUESTION_FILE_EXTENSIONS = ["zip", "gz", "tar", "pdf", "png", "jpg", "txt", "pcap"]
    QUESTION_FILE_MAX_MB = int(os.environ.get("QUESTION_FILE_MAX_MB", "25"))
    QUESTION_MAX_FILES = int(os.environ.get("QUESTION_MAX_FILES", "10"))
    # Whole request cap (several files in one form). Per-file limits above are enforced separately.
    MAX_CONTENT_LENGTH = int(os.environ.get("MAX_REQUEST_MB", "60")) * 1024 * 1024

    # Event times are entered and shown to admins in this zone; stored as naive UTC.
    TIMEZONE = os.environ.get("CTF_TIMEZONE", "Asia/Baku")

    # Rate limiting
    RATELIMIT_STORAGE_URI = os.environ.get("RATELIMIT_STORAGE_URI", "memory://")
    RATELIMIT_HEADERS_ENABLED = True  # adds Retry-After to Flask-Limiter's 429s (M5)
    RATELIMIT_HEADER_RETRY_AFTER_VALUE = "delta-seconds"  # seconds, easy for JS to read
    LOGIN_LIMIT_PER_IP = "10/minute"
    LOGIN_LIMIT_PER_USER = "5/minute"
    # Server-side submit cooldown (app/ratelimit.py), stored in SQLite so it holds across workers.
    SUBMIT_COOLDOWN_ENABLED = _flag("SUBMIT_COOLDOWN_ENABLED", True)
    SUBMIT_COOLDOWN_SECONDS = int(os.environ.get("SUBMIT_COOLDOWN_SECONDS", "10"))

    # Accounts
    BULK_MAX_USERS = 50
    # Startup migration m004 (rename players to userN and top up to 50 accounts) is opt-in.
    ACCOUNT_TOPUP = _flag("CTF_ACCOUNT_TOPUP")
    MIN_PASSWORD_LENGTH = 12
    GENERATED_PASSWORD_LENGTH = 16
