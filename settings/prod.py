# settings/prod.py
"""
Django Production Settings — Kylo Backend
==========================================
This file overrides base settings for production.
Usage: set DJANGO_SETTINGS_MODULE=kylobackend.prod in your production .env
"""

from .base import *  # noqa: F401, F403
import os
from pathlib import Path


# Helper function for environment variables
def env(key, default=None, required=False):
    value = os.getenv(key, default)
    if required and value is None:
        raise ValueError(f"Environment variable {key} is required for production")
    return value


# ─────────────────────────────────────────────────────────────
# 1.  CORE / SECURITY
# ─────────────────────────────────────────────────────────────
DEBUG = False

SECRET_KEY = env("SECRET_KEY", required=True)

ALLOWED_HOSTS = env("ALLOWED_HOSTS", "kylo.in,www.kylo.in").split(",")

# HTTPS hardening
SESSION_COOKIE_SECURE = True
CSRF_COOKIE_SECURE = True
SECURE_SSL_REDIRECT = True
SECURE_HSTS_SECONDS = 31_536_000  # 1 year
SECURE_HSTS_INCLUDE_SUBDOMAINS = True
SECURE_HSTS_PRELOAD = True
SECURE_BROWSER_XSS_FILTER = True
SECURE_CONTENT_TYPE_NOSNIFF = True
X_FRAME_OPTIONS = "DENY"


# ─────────────────────────────────────────────────────────────
# 2.  ALLOWED ORIGINS (tighten CORS for prod)
# ─────────────────────────────────────────────────────────────
CORS_ALLOWED_ORIGINS = [
    "https://kylo.in",
    "https://www.kylo.in",
    "https://chat.kylo.in",
]
CSRF_TRUSTED_ORIGINS = [
    "https://chat.kylo.in",
    "https://api.kylo.in",
]


# ─────────────────────────────────────────────────────────────
# 3.  DATABASE
# ─────────────────────────────────────────────────────────────
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": env("DB_NAME", required=True),
        "USER": env("DB_USER", required=True),
        "PASSWORD": env("DB_PASSWORD", required=True),
        "HOST": env("DB_HOST", required=True),
        "PORT": env("DB_PORT", "5432"),
        "CONN_MAX_AGE": 60,  # persistent connections (seconds)
        "OPTIONS": {
            "sslmode": "require",  # enforce SSL in production
        },
    }
}


# ─────────────────────────────────────────────────────────────
# 4.  CACHES (Redis — separate DB index from Celery)
# ─────────────────────────────────────────────────────────────
CACHES = {
    "default": {
        "BACKEND": "django_redis.cache.RedisCache",  # matches CLIENT_CLASS below
        "LOCATION": env("REDIS_URL", required=True),
        "OPTIONS": {
            "CLIENT_CLASS": "django_redis.client.DefaultClient",
        },
        "KEY_PREFIX": "kylo_prod",
    }
}


# ─────────────────────────────────────────────────────────────
# 5.  CELERY
# ─────────────────────────────────────────────────────────────
_REDIS_URL = env("REDIS_URL", required=True)

CELERY_BROKER_URL = _REDIS_URL
CELERY_RESULT_BACKEND = _REDIS_URL

# In production use a dedicated broker transport options for reliability
CELERY_BROKER_TRANSPORT_OPTIONS = {
    "visibility_timeout": 3600,  # 1 hour
    "max_retries": 5,
}

# ── Task queue routing (PROD ONLY) ───────────────────────────────────────────
# Keep workloads in separate lanes so one can't starve another:
#   • latency-sensitive widget chat replies → "chat" queue
#   • heavy KB ingestion (crawl/embed, up to an hour) → "ingest" queue
#   • everything else (job dispatcher, billing emails, analytics, cleanup) → "celery"
# REQUIRES a worker per queue on the host:
#   celery-worker  -Q celery   (or no -Q)
#   celery-chat    -Q chat
#   celery-ingest  -Q ingest
# This is intentionally NOT in base.py: dev runs a single worker on the default
# queue, so routing chat to "chat" there would strand replies (nothing consumes it).
CELERY_TASK_DEFAULT_QUEUE = "celery"
CELERY_TASK_ROUTES = {
    "apps.chatbots.tasks.generate_widget_reply": {"queue": "chat"},
    "apps.chatbots.tasks.log_routing_decision": {"queue": "chat"},
    "apps.knowledgebase.tasks.process_build_job": {"queue": "ingest"},
    "apps.knowledgebase.tasks.process_document_job": {"queue": "ingest"},
    "apps.knowledgebase.tasks.process_text_job": {"queue": "ingest"},
}


# ─────────────────────────────────────────────────────────────
# 6.  STATIC & MEDIA FILES
# ─────────────────────────────────────────────────────────────
# Serve static files via WhiteNoise (or your CDN/nginx).
# Install: pip install whitenoise
MIDDLEWARE.insert(1, "whitenoise.middleware.WhiteNoiseMiddleware")  # noqa: F405

STATIC_URL = "/static/"
STATIC_ROOT = BASE_DIR / "staticfiles"  # noqa: F405

# Public blog assets (cover images, OG images, avatars) go to the public S3
# bucket. Set in the prod .env — the storage is configured in base.py §15 and
# activates as soon as AWS_PUBLIC_ASSETS_BUCKET is present:
#     AWS_PUBLIC_ASSETS_BUCKET=kylo-public-assets
#     AWS_S3_REGION_NAME=ap-south-1              # optional; defaults to SES region
#     AWS_PUBLIC_ASSETS_DOMAIN=cdn.kylo.in       # optional CloudFront/CDN domain
# Credentials come from AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY (set below)
# or, preferably, the instance IAM role. (Private invoice PDFs / KB documents
# stay on the "default" storage — see INVOICE_S3_BUCKET — never the public one.)
#
# NOTE (Django 5): STATICFILES_STORAGE / DEFAULT_FILE_STORAGE were removed —
# storage is the STORAGES dict in base.py. To hash + compress static assets
# with WhiteNoise (needs a clean collectstatic), set there:
#   STORAGES["staticfiles"] = {"BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage"}


# ─────────────────────────────────────────────────────────────
# 7.  EMAIL (AWS SES — same as base, but verified in prod)
# ─────────────────────────────────────────────────────────────
AWS_ACCESS_KEY_ID = env("AWS_ACCESS_KEY_ID", required=True)
AWS_SECRET_ACCESS_KEY = env("AWS_SECRET_ACCESS_KEY", required=True)
AWS_SES_REGION_NAME = env("AWS_SES_REGION_NAME", "us-east-1")
AWS_SES_REGION_ENDPOINT = f"email.{AWS_SES_REGION_NAME}.amazonaws.com"

EMAIL_BACKEND = "django_ses.SESBackend"
DEFAULT_FROM_EMAIL = env("DEFAULT_FROM_EMAIL", "support@kylo.in")
SERVER_EMAIL = DEFAULT_FROM_EMAIL


# ─────────────────────────────────────────────────────────────
# 8.  LOGGING (write errors to file + console in prod) - FIXED
# ─────────────────────────────────────────────────────────────
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "verbose": {
            "format": "{levelname} {asctime} {module} {process:d} {thread:d} {message}",
            "style": "{",
        },
        "simple": {
            "format": "{levelname} {message}",
            "style": "{",
        },
    },
    "filters": {
        "require_debug_false": {
            "()": "django.utils.log.RequireDebugFalse",
        },
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "formatter": "verbose",
        },
        "file": {
            "class": "logging.handlers.RotatingFileHandler",
            "filename": str(
                BASE_DIR / "logs" / "kylo.log"
            ),  # noqa: F405 - Convert Path to str
            "maxBytes": 1024 * 1024 * 10,  # 10 MB per file
            "backupCount": 5,  # keep last 5 rotated files
            "formatter": "verbose",
        },
        "mail_admins": {
            "level": "ERROR",
            "class": "django.utils.log.AdminEmailHandler",
            "filters": ["require_debug_false"],
        },
    },
    "root": {
        "handlers": ["console", "file"],
        "level": "WARNING",
    },
    "loggers": {
        "django": {
            "handlers": ["console", "file", "mail_admins"],
            "level": "WARNING",
            "propagate": False,
        },
        "django.security": {
            "handlers": ["console", "file", "mail_admins"],
            "level": "ERROR",
            "propagate": False,
        },
        "apps": {
            "handlers": ["console", "file"],
            "level": "INFO",
            "propagate": False,
        },
    },
}


# ─────────────────────────────────────────────────────────────
# 9.  ADMINS (receive error emails via mail_admins handler)
# ─────────────────────────────────────────────────────────────
ADMINS = [
    ("Kylo Team", env("DEFAULT_FROM_EMAIL", "support@kylo.in")),
]


# ─────────────────────────────────────────────────────────────
# 10.  PERFORMANCE
# ─────────────────────────────────────────────────────────────
# Cache database-level sessions instead of file/cookie sessions
SESSION_ENGINE = "django.contrib.sessions.backends.cache"
SESSION_CACHE_ALIAS = "default"

# Password hashers — Argon2 is stronger; install: pip install argon2-cffi
PASSWORD_HASHERS = [
    "django.contrib.auth.hashers.Argon2PasswordHasher",
    "django.contrib.auth.hashers.PBKDF2PasswordHasher",
    "django.contrib.auth.hashers.PBKDF2SHA1PasswordHasher",
]

# ─────────────────────────────────────────────────────────────
# 11.  TEMPLATES - FIXED (remove the loader conflict)
# ─────────────────────────────────────────────────────────────
# This overrides the TEMPLATES setting from base.py to fix the conflict
TEMPLATES[0]["APP_DIRS"] = False  # Set to False when using loaders
TEMPLATES[0]["OPTIONS"]["loaders"] = [
    (
        "django.template.loaders.cached.Loader",
        [
            "django.template.loaders.filesystem.Loader",
            "django.template.loaders.app_directories.Loader",
        ],
    ),
]

# Create logs directory if it doesn't exist
import os

os.makedirs(BASE_DIR / "logs", exist_ok=True)  # noqa: F405
