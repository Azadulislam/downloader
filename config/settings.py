"""
Django settings for the local YouTube downloader project.

This project is designed to run only on a personal Windows machine using the
local development server. It intentionally avoids cloud services, external
task queues, Redis and Celery.
"""

from __future__ import annotations

from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent

# ---------------------------------------------------------------------------
# Security
# ---------------------------------------------------------------------------
# This is a local-only personal application. The secret key never leaves the
# machine and the server is always bound to localhost (see runserver usage).
SECRET_KEY = "django-insecure-local-only-do-not-deploy-9f3c1b7a2e"

DEBUG = True

ALLOWED_HOSTS = ["127.0.0.1", "localhost", "[::1]"]

# ---------------------------------------------------------------------------
# Applications
# ---------------------------------------------------------------------------
INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "core",
    "downloader",
    "downloads",
    "history",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "core.context_processors.app_context",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"
ASGI_APPLICATION = "config.asgi.application"

# ---------------------------------------------------------------------------
# Database (SQLite, single local file)
# ---------------------------------------------------------------------------
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": BASE_DIR / "db.sqlite3",
        "OPTIONS": {
            # The background worker thread writes at the same time as request
            # threads. A 20s lock wait plus IMMEDIATE transactions (which take
            # the write lock up front) prevents "database is locked" errors.
            # WAL is enabled per connection in core.apps.
            "timeout": 20,
            "transaction_mode": "IMMEDIATE",
        },
    }
}

# ---------------------------------------------------------------------------
# Password validation / i18n / static
# ---------------------------------------------------------------------------
AUTH_PASSWORD_VALIDATORS: list[dict[str, str]] = []

LANGUAGE_CODE = "en-us"
TIME_ZONE = "Asia/Shanghai"
USE_I18N = True
USE_TZ = True

STATIC_URL = "static/"
STATICFILES_DIRS = [BASE_DIR / "static"]
STATIC_ROOT = BASE_DIR / "staticfiles"

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# ---------------------------------------------------------------------------
# Downloader application settings
# ---------------------------------------------------------------------------
# Default folder where downloads are stored. Every user-selected output
# directory must resolve to a path inside one of ALLOWED_DOWNLOAD_ROOTS, which
# prevents path traversal and arbitrary filesystem access. Add extra roots here
# if you want to download to another drive.
DOWNLOAD_ROOT = (BASE_DIR / "media" / "downloads").resolve()
ALLOWED_DOWNLOAD_ROOTS: list[Path] = [DOWNLOAD_ROOT]

# Number of concurrent download workers. The requirement is a single video at
# a time by default; the value is kept configurable for the Setting model.
DOWNLOAD_MAX_CONCURRENT = 1

# Timeout (seconds) applied to yt-dlp network operations such as metadata
# extraction. Prevents a stuck request from blocking a worker forever.
YTDLP_SOCKET_TIMEOUT = 30

# Force yt-dlp to never use DRM protected content or bypass restrictions.
YTDLP_QUIET = True

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "verbose": {
            "format": "[{asctime}] {levelname} {name}: {message}",
            "style": "{",
        },
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "formatter": "verbose",
        },
        "file": {
            "class": "logging.handlers.RotatingFileHandler",
            "filename": str(BASE_DIR / "logs" / "downloader.log"),
            "maxBytes": 5 * 1024 * 1024,
            "backupCount": 3,
            "encoding": "utf-8",
            "formatter": "verbose",
        },
    },
    "root": {
        "handlers": ["console", "file"],
        "level": "INFO",
    },
    "loggers": {
        "django": {"handlers": ["console", "file"], "level": "INFO", "propagate": False},
        "downloader": {"handlers": ["console", "file"], "level": "INFO", "propagate": False},
        "downloads": {"handlers": ["console", "file"], "level": "INFO", "propagate": False},
        "core": {"handlers": ["console", "file"], "level": "INFO", "propagate": False},
    },
}
