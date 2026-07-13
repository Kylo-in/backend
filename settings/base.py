# settings/base.py
"""
Django Settings — Kylo Backend
================================
All secrets and environment-specific values are loaded from a .env file
(see .env.example).  Nothing sensitive is hard-coded here.
"""

from pathlib import Path
from datetime import timedelta
import os

from dotenv import load_dotenv
from celery.schedules import crontab

# ─────────────────────────────────────────────────────────────
# 0.  LOAD ENVIRONMENT
# ─────────────────────────────────────────────────────────────
load_dotenv()

BASE_DIR = Path(__file__).resolve().parent.parent

# Persist tiktoken's BPE vocab on disk so a cold process loads it locally
# instead of re-downloading from OpenAI (the default cache lives in the OS
# temp dir and gets wiped, forcing a ~10-20s download on the first message).
os.environ.setdefault("TIKTOKEN_CACHE_DIR", str(BASE_DIR / ".tiktoken_cache"))
os.makedirs(os.environ["TIKTOKEN_CACHE_DIR"], exist_ok=True)

def env(key, default=None, required=False):
    """
    Fetch an environment variable.
    Raises ImproperlyConfigured when required=True and the key is missing.
    """
    value = os.environ.get(key, default)
    if required and value is None:
        from django.core.exceptions import ImproperlyConfigured
        raise ImproperlyConfigured(f"Missing required environment variable: {key}")
    return value


# ─────────────────────────────────────────────────────────────
# 1.  CORE / SECURITY
# ─────────────────────────────────────────────────────────────
SECRET_KEY = env("SECRET_KEY", required=True)

DEBUG = env("DEBUG", "False").lower() in ("true", "1", "yes")

ALLOWED_HOSTS = env("ALLOWED_HOSTS", "*").split(",")

SESSION_COOKIE_SECURE = not DEBUG
CSRF_COOKIE_SECURE = not DEBUG
SECURE_CROSS_ORIGIN_OPENER_POLICY = None
X_FRAME_OPTIONS = "SAMEORIGIN"


# ─────────────────────────────────────────────────────────────
# 2.  THIRD-PARTY KEYS
# ─────────────────────────────────────────────────────────────
GOOGLE_OAUTH_CLIENT_ID = env("GOOGLE_OAUTH_CLIENT_ID")
# ── Google Calendar (book_meeting skill) ──────────────────────
# OAuth client used to connect a customer's Google Calendar so their agent
# can offer + book meeting slots. Same Google Cloud project as sign-in is
# fine; the client secret is only ever used server-side. The redirect URI
# must match the console entry exactly — when blank we derive it from the
# request (dev convenience).
GOOGLE_OAUTH_CLIENT_SECRET = env("GOOGLE_OAUTH_CLIENT_SECRET", "")
GOOGLE_OAUTH_REDIRECT_URI = env("GOOGLE_OAUTH_REDIRECT_URI", "")
OPENAI_API_KEY = env("OPENAI_API_KEY", "")
# Per-attempt cap on OpenAI calls. Default was 90s — when DNS/network stalls
# (seen live: "httpx.ConnectError: Temporary failure in name resolution"), one
# stalled attempt pinned the reply for 90s before the retry. 30s per attempt ×
# 3 attempts (2 retries) keeps the worst case at ~90s while letting a healthy
# retry answer in seconds.
OPENAI_TIMEOUT = float(env("OPENAI_TIMEOUT", "30"))
OPENAI_MAX_RETRIES = int(env("OPENAI_MAX_RETRIES", "2"))

# ── Meta (Messenger + Instagram messaging) ────────────────────
# One app serves all customers; each connects their own Page/IG via OAuth.
META_APP_ID        = env("META_APP_ID", "")
META_APP_SECRET    = env("META_APP_SECRET", "")
META_VERIFY_TOKEN  = env("META_VERIFY_TOKEN", "")   # webhook GET handshake token
META_GRAPH_VERSION = env("META_GRAPH_VERSION", "v21.0")
# Instagram connect is gated until Meta App Review grants Advanced Access on
# instagram_manage_messages (without it, visitor DMs are never delivered).
# Flip to "true" once review clears.
KYLO_INSTAGRAM_ENABLED = str(env("KYLO_INSTAGRAM_ENABLED", "false")).lower() in ("1", "true", "yes", "on")

# ── Field-level encryption ────────────────────────────────────
# Key for at-rest encryption of sensitive model fields (e.g. channel access
# tokens). If unset, a key is derived from SECRET_KEY. Set a dedicated urlsafe
# base64 32-byte key (Fernet.generate_key()) in prod so rotating SECRET_KEY
# doesn't lock you out of stored ciphertext.
FIELD_ENCRYPTION_KEY = env("FIELD_ENCRYPTION_KEY", "")

# ── Razorpay ──────────────────────────────────────────────────
RAZORPAY_KEY_ID         = env("RAZORPAY_KEY_ID", required=True)
RAZORPAY_KEY_SECRET     = env("RAZORPAY_KEY_SECRET", required=True)
RAZORPAY_WEBHOOK_SECRET = env("RAZORPAY_WEBHOOK_SECRET", required=True)

# Trial config — 7-day preview of Free (Nano AI, 50 messages). Override the
# balance via env for temporary promo campaigns (e.g. launch events); the
# normal product behaviour is "Trial = preview of Free, no cliff."
TRIAL_DAYS             = int(env("TRIAL_DAYS", "7"))
TRIAL_MESSAGE_BALANCE  = int(env("TRIAL_MESSAGE_BALANCE", "50"))

# ── Soft-delete & cleanup retention ───────────────────────────────
# How long a soft-deleted chatbot stays restorable in the trash before the
# nightly purge hard-deletes it (and cascades its sources/pages/embeddings).
SOFT_DELETE_RETENTION_DAYS = int(env("SOFT_DELETE_RETENTION_DAYS", "30"))
# How long a discovered-but-never-attached crawl (chatbot=NULL, idle) may
# linger before the cleanup job wipes it. Abandoned-crawl TTL, in hours.
ABANDONED_CRAWL_TTL_HOURS  = int(env("ABANDONED_CRAWL_TTL_HOURS", "48"))
# Hard ceiling on pages per website crawl. Prevents an unbounded crawl from
# running up scrape/embedding cost (and time) without limit — applied as both
# the default (when the user leaves it blank) and the max (clamps any larger
# value the client sends). Env-tunable for high-volume customers.
MAX_CRAWL_PAGES            = int(env("MAX_CRAWL_PAGES", "500"))

# ── Kylo entity (used on every GST invoice we issue) ──────────────
# 15-char GSTIN of the Kylo Pvt Ltd entity (will be filled once registered).
KYLO_GSTIN          = env("KYLO_GSTIN", "")
# 2-char state code of the Kylo place of business (MH = Maharashtra by default).
# Determines whether each invoice splits as CGST+SGST (intra-state)
# or IGST (inter-state) — controlled per customer billing_state_code.
KYLO_STATE_CODE     = env("KYLO_STATE_CODE", "UP")   # Uttar Pradesh (Noida office)
KYLO_LEGAL_NAME     = env("KYLO_LEGAL_NAME", "Kylo Technologies Pvt Ltd")
# Postal address printed on every invoice. Keep on one line if possible so
# the PDF template doesn't have to re-flow.
KYLO_ADDRESS        = env("KYLO_ADDRESS", "Noida, Uttar Pradesh, India")
KYLO_SUPPORT_EMAIL  = env("KYLO_SUPPORT_EMAIL", "support@kylo.in")
# Prefix shown in invoice numbers, e.g. "KYL/2026-27/000123".
INVOICE_NUMBER_PREFIX = env("INVOICE_NUMBER_PREFIX", "KYL")

# Grace window for the expiry backstop (billing.expire_lapsed_subscriptions):
# how long PAST current_period_end before a lapsed sub is dropped to Free. A
# small buffer avoids racing a renewal charge whose webhook is still in flight.
# Set to 0 for strict "access ends exactly at the last paid period end".
BILLING_EXPIRY_GRACE_HOURS = int(env("BILLING_EXPIRY_GRACE_HOURS", "24"))

# ── Invoice PDF storage ──────────────────────────────────────────
# Dev default: local filesystem under MEDIA_ROOT/invoices/. In prod set
# INVOICE_STORAGE=s3 and the S3_* vars to push to E2E EOS / S3 / R2.
INVOICE_STORAGE     = env("INVOICE_STORAGE", "local")
INVOICE_S3_BUCKET   = env("INVOICE_S3_BUCKET", "")
INVOICE_S3_ENDPOINT = env("INVOICE_S3_ENDPOINT", "")   # blank = real AWS S3
INVOICE_S3_REGION   = env("INVOICE_S3_REGION", "ap-south-1")
INVOICE_S3_ACCESS_KEY = env("INVOICE_S3_ACCESS_KEY", "")
INVOICE_S3_SECRET_KEY = env("INVOICE_S3_SECRET_KEY", "")


# ─────────────────────────────────────────────────────────────
# 3.  CORS / CSRF
# ─────────────────────────────────────────────────────────────
CORS_ALLOWED_ORIGINS = [
    "http://localhost:5173",
    "http://127.0.0.1:5173",
    "http://localhost:5174",
]
CORS_ALLOW_CREDENTIALS = True
CSRF_TRUSTED_ORIGINS = CORS_ALLOWED_ORIGINS

CORS_ALLOW_HEADERS = [
    "accept",
    "accept-encoding",
    "authorization",
    "content-type",
    "dnt",
    "origin",
    "user-agent",
    "x-csrftoken",
    "x-requested-with",
    "sec-fetch-dest",
    "sec-fetch-mode",
    "sec-fetch-site",
]

# ── Content Security Policy (django-csp 4.x) ──────────────────────────────────
# Applies to HTML that DJANGO serves: the admin, the embeddable chat widget, the
# widget preview page, and DRF/browsable-API + error pages. The React SPA is
# served from a separate host (FRONTEND_URL) and must set its OWN CSP there
# (nginx/CDN) — this setting does not reach it.
#
# Design notes:
#   • Framing/clickjacking is governed by X-Frame-Options (set above; the widget
#     opts out via @xframe_options_exempt so it can embed on customer sites), so
#     we deliberately do NOT set `frame-ancestors` here — adding it would break
#     widget embedding.
#   • `'unsafe-inline'` is kept for script/style because the widget and the
#     Django admin rely on inline code. Tightening this to per-response nonces is
#     a worthwhile follow-up but a larger change.
#   • To trial without risk, rename this to CONTENT_SECURITY_POLICY_REPORT_ONLY
#     (header becomes Content-Security-Policy-Report-Only — observes, never blocks).
CONTENT_SECURITY_POLICY = {
    "DIRECTIVES": {
        "default-src": ["'self'"],
        "script-src": [
            "'self'", "'unsafe-inline'",
            "https://accounts.google.com",
            "https://checkout.razorpay.com", "https://*.razorpay.com",
            "https://connect.facebook.net",   # Facebook JS SDK (Messenger/IG connect)
        ],
        "style-src": [
            "'self'", "'unsafe-inline'",
            "https://fonts.googleapis.com", "https://accounts.google.com",
        ],
        "img-src": ["'self'", "data:", "https:"],
        "font-src": ["'self'", "data:", "https://fonts.gstatic.com"],
        "connect-src": [
            "'self'",
            "https://accounts.google.com", "https://*.razorpay.com",
            "https://graph.facebook.com", "https://*.facebook.com",   # Meta Graph API
        ],
        # Permissive enough for the preview page's customer-site iframe, Google
        # OAuth, and the Razorpay checkout iframe — but not data:/javascript:.
        "frame-src": ["'self'", "https:"],
        "object-src": ["'none'"],
        "base-uri": ["'self'"],
    },
}


# ─────────────────────────────────────────────────────────────
# 4.  APPLICATIONS
# ─────────────────────────────────────────────────────────────
INSTALLED_APPS = [
    # Django core
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django.contrib.humanize",   # intcomma for invoice amounts

    # Third-party
    "corsheaders",
    "rest_framework",
    "rest_framework_simplejwt",
    "pgvector.django",
    "channels",

    # Local apps
    "apps.users",
    "apps.core",
    "apps.knowledgebase",
    "apps.chatbots",
    "apps.billing",
    "apps.flows",
    "apps.analytics",
    "apps.crm",
    "apps.catalog",
    "apps.blog",
    # "apps.api",
    "rest_framework_simplejwt.token_blacklist",

]


# ─────────────────────────────────────────────────────────────
# 5.  MIDDLEWARE
# ─────────────────────────────────────────────────────────────
MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "csp.middleware.CSPMiddleware",          # emits Content-Security-Policy header
    "django.contrib.sessions.middleware.SessionMiddleware",
    "corsheaders.middleware.CorsMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "apps.users.middleware.FedCMMiddleware",
]


# ─────────────────────────────────────────────────────────────
# 6.  URLS & WSGI
# ─────────────────────────────────────────────────────────────
ROOT_URLCONF    = "kylobackend.urls"
WSGI_APPLICATION = "kylobackend.wsgi.application"
ASGI_APPLICATION = "kylobackend.asgi.application"

# Channels layer — powers WebSocket group messaging (agent-reply fan-out).
# Token streaming to a socket uses direct sends and needs no layer. InMemory is
# fine for a single ASGI process and adds no dependency. For multi-worker prod
# where an agent reply posted on one worker must reach a socket held by another,
# install `channels-redis` and switch to RedisChannelLayer on REDIS_URL:
#   CHANNEL_LAYERS = {"default": {
#       "BACKEND": "channels_redis.core.RedisChannelLayer",
#       "CONFIG": {"hosts": [env("REDIS_URL", "redis://127.0.0.1:6379/0")]}}}
CHANNEL_LAYERS = {
    "default": {"BACKEND": "channels.layers.InMemoryChannelLayer"},
}


# ─────────────────────────────────────────────────────────────
# 7.  TEMPLATES
# ─────────────────────────────────────────────────────────────
TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]


# ─────────────────────────────────────────────────────────────
# 8.  DATABASE
# ─────────────────────────────────────────────────────────────
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME":     env("DB_NAME",     required=True),
        "USER":     env("DB_USER",     required=True),
        "PASSWORD": env("DB_PASSWORD", required=True),
        "HOST":     env("DB_HOST",     "localhost"),
        "PORT":     env("DB_PORT",     "5432"),
    }
}


# ─────────────────────────────────────────────────────────────
# 9.  AUTH & PASSWORD VALIDATION
# ─────────────────────────────────────────────────────────────
AUTH_USER_MODEL = "users.User"

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]


# ─────────────────────────────────────────────────────────────
# 10.  REST FRAMEWORK & JWT
# ─────────────────────────────────────────────────────────────
REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": (
        # JWT auth + per-session revocation (Profile ▸ Security ▸ Active sessions).
        "apps.users.authentication.SessionAwareJWTAuthentication",
    ),
    "DEFAULT_PERMISSION_CLASSES": (
        "rest_framework.permissions.IsAuthenticated",
    ),
    "DEFAULT_THROTTLE_RATES": {
        "user":            "1000/day",   # global UserRateThrottle fallback
        "anon":            "100/day",    # global AnonRateThrottle fallback
        "change_password": "5/hour",     # ChangePasswordThrottle
        "two_fa_toggle":   "10/hour",    # TwoFAToggleThrottle

        # ── Auth brute-force / abuse guards (apps/users/throttles.py) ──
        # Each endpoint pairs an IP-scoped limit with an account-scoped one.
        "login_ip":            "10/min",   # one IP → many accounts
        "login_account":       "5/min",    # many IPs → one account
        "otp_ip":              "10/min",   # 2FA OTP guesses per IP
        "otp_account":         "5/min",    # 2FA OTP guesses per account
        "pwd_reset_ip":        "5/hour",   # reset emails triggered per IP
        "pwd_reset_account":   "3/hour",   # reset emails per target address
        "pwd_reset_confirm":   "10/hour",  # reset-token submissions per IP
        "signup":              "10/hour",  # new accounts per IP

        # ── Dashboard "Test your bot" preview chat (apps/chatbots/throttles.py) ──
        # The preview path is intentionally unmetered so owners can iterate on
        # their bot without burning their conversation budget. Rate caps stop
        # the endpoint becoming a free LLM faucet. Two windows applied together
        # so neither bursts nor pacing escape.
        "preview_chat_hour":   "50/hour",  # burst window
        "preview_chat_day":    "200/day",  # defense-in-depth pacing window
    },
}

SIMPLE_JWT = {
    "ACCESS_TOKEN_LIFETIME":  timedelta(minutes=30),
    "REFRESH_TOKEN_LIFETIME": timedelta(days=7),
    "ROTATE_REFRESH_TOKENS":  True,
    "BLACKLIST_AFTER_ROTATION": True,
    "AUTH_HEADER_TYPES": ("Bearer",),
}

PASSWORD_RESET_TOKEN_LIFETIME     = timedelta(hours=2)
EMAIL_VERIFICATION_TOKEN_LIFETIME = timedelta(days=1)
# Team invites (Epic 2.8): stale invites can't be accepted indefinitely.
TEAM_INVITE_TOKEN_LIFETIME        = timedelta(days=14)

# Multi-workspace switcher (Phase 1). Now LIVE: membership_for/account_owner
# resolve data against the user's ACTIVE workspace (User.active_organization),
# defaulting to their Personal workspace. Set the env var to "false" to fall
# back to legacy single-membership behaviour if ever needed.
WORKSPACE_SWITCHER_ENABLED        = str(env("WORKSPACE_SWITCHER_ENABLED", "true")).lower() in ("1", "true", "yes", "on")

# ── Widget conversation sessionisation ────────────────────────
# A returning visitor whose previous message is older than this many minutes
# starts a brand-new conversation (and is metered as one), instead of forever
# appending to a single thread. Mirrors the standard analytics "session"
# timeout. Env-tunable.
CONVERSATION_INACTIVITY_MINUTES = int(env("CONVERSATION_INACTIVITY_MINUTES", "30"))


# ─────────────────────────────────────────────────────────────
# 11.  EMAIL (AWS SES)
# ─────────────────────────────────────────────────────────────
AWS_ACCESS_KEY_ID     = env("AWS_ACCESS_KEY_ID")
AWS_SECRET_ACCESS_KEY = env("AWS_SECRET_ACCESS_KEY")
AWS_SES_REGION_NAME   = env("AWS_SES_REGION_NAME", "us-east-1")
AWS_SES_REGION_ENDPOINT = f"email.{AWS_SES_REGION_NAME}.amazonaws.com"

EMAIL_BACKEND    = "django_ses.SESBackend"
DEFAULT_FROM_EMAIL = env("DEFAULT_FROM_EMAIL", "support@kylo.in")
SERVER_EMAIL     = DEFAULT_FROM_EMAIL

# Public https image for the email header logo. Blank → the header renders a
# "Kylo" text wordmark instead. Must be defined here for the email service's
# getattr(settings, "EMAIL_LOGO_URL") to see the .env value.
EMAIL_LOGO_URL = env("EMAIL_LOGO_URL", "")
# Optional dark-mode variant (white logo). When set alongside EMAIL_LOGO_URL,
# the email header swaps to it on dark-theme clients via prefers-color-scheme.
EMAIL_LOGO_URL_DARK = env("EMAIL_LOGO_URL_DARK", "")

# Invoice PDF logo. If set (e.g. a public S3 URL), WeasyPrint fetches it at
# render time. If blank, the invoice falls back to the bundled local icon
# embedded as a data URI (self-contained, no network). Keep this image SMALL —
# the receipt email attaches the invoice PDF, so a heavy logo bloats every send.
INVOICE_LOGO_URL = env("INVOICE_LOGO_URL", "")


# ─────────────────────────────────────────────────────────────
# 12.  FRONTEND URL
# ─────────────────────────────────────────────────────────────
# Used when building password-reset / email-verification links.
# Set FRONTEND_URL=https://kylo.in in production .env.
FRONTEND_URL = env("FRONTEND_URL", "http://localhost:1111").rstrip("/")


# ─────────────────────────────────────────────────────────────
# 13.  CELERY
# ─────────────────────────────────────────────────────────────
_REDIS_URL = env("REDIS_URL", "redis://localhost:6379/0")

CELERY_BROKER_URL        = _REDIS_URL
CELERY_RESULT_BACKEND    = _REDIS_URL
CELERY_ACCEPT_CONTENT    = ["json"]
CELERY_TASK_SERIALIZER   = "json"
CELERY_RESULT_SERIALIZER = "json"
CELERY_TIMEZONE          = "UTC"
CELERY_TASK_TRACK_STARTED = True
CELERY_TASK_TIME_LIMIT   = 30 * 60  # 30 minutes

# Task queue routing (chat / ingest isolation) lives in settings/prod.py — it
# needs dedicated workers per queue (celery-chat, celery-ingest), which only the
# production host runs. In dev a SINGLE worker handles everything on the default
# "celery" queue, so base.py intentionally has NO routing: otherwise widget chat
# would route to a "chat" queue no local worker consumes and replies would hang.

CELERY_BEAT_SCHEDULE = {
    "process-job-queue-every-10-seconds": {
        "task": "apps.core.tasks.process_job_queue",
        "schedule": timedelta(seconds=10),
        "options": {"queue": "celery"},
    },
    "reap-stuck-jobs-every-2-minutes": {
        "task": "apps.knowledgebase.tasks.reap_stuck_jobs",
        "schedule": timedelta(minutes=2),
        "options": {"queue": "celery"},
    },
    # Analytics rollup — recompute yesterday's DailyStats so the dashboard
    # is correct even if signals were missed during downtime.
    "analytics-recompute-daily-stats": {
        "task": "apps.analytics.tasks.recompute_daily_stats",
        "schedule": crontab(hour=0, minute=30),
        "options": {"queue": "celery"},
    },
    # Drop per-conversation events older than 180 days.
    "analytics-prune-old-events": {
        "task": "apps.analytics.tasks.prune_old_events",
        "schedule": crontab(hour=3, minute=15, day_of_week="sunday"),
        "options": {"queue": "celery"},
    },
    # Weekly performance digest. Monday 08:30 UTC — picks a window after
    # the previous night's DailyStats rollup so the numbers are correct.
    # Per-user notif_weekly_digest=True is the opt-in gate inside the task.
    "send-weekly-digests": {
        "task": "apps.analytics.tasks.send_weekly_digests",
        "schedule": crontab(hour=8, minute=30, day_of_week="monday"),
        "options": {"queue": "celery"},
    },
    # Retention purge — permanently delete chatbots left in the trash past
    # SOFT_DELETE_RETENTION_DAYS, cascading their sources/pages/embeddings.
    # Daily at 02:00 UTC (quiet window).
    "purge-soft-deleted-chatbots": {
        "task": "apps.chatbots.tasks.purge_soft_deleted_chatbots",
        "schedule": crontab(hour=2, minute=0),
        "options": {"queue": "celery"},
    },
    # Abandoned-crawl TTL — reap orphaned (chatbot=NULL) discovered-but-never
    # -saved crawls idle past ABANDONED_CRAWL_TTL_HOURS. Hourly at :20.
    "purge-abandoned-crawls": {
        "task": "apps.knowledgebase.tasks.purge_abandoned_crawls",
        "schedule": crontab(minute=20),
        "options": {"queue": "celery"},
    },
    # Invoice reconciliation — backfill GST invoices for paid subscription
    # charges whose `subscription.charged` webhook never arrived. Every 15 min;
    # a self-lock prevents overlapping sweeps. If this regularly reconciles
    # anything, the live Razorpay webhook is missing deliveries.
    "reconcile-invoices-every-15-minutes": {
        "task": "billing.reconcile_invoices",
        "schedule": crontab(minute="*/15"),
        "options": {"queue": "celery"},
    },
    # Expiry backstop — once the last paid period ends, drop the subscription to
    # Free (covers cancel/halt/past_due whose webhook was missed). Hourly at :05
    # so loss-of-access is timely; a grace window (BILLING_EXPIRY_GRACE_HOURS)
    # keeps it from racing an in-flight renewal charge.
    "expire-lapsed-subscriptions-hourly": {
        "task": "billing.expire_lapsed_subscriptions",
        "schedule": crontab(minute=5),
        "options": {"queue": "celery"},
    },
    # Renewal reminders — daily 09:00 UTC; emails active paid subs renewing in
    # ~3 days. The 1-day window means each sub is reminded exactly once.
    "send-renewal-reminders-daily": {
        "task": "billing.send_renewal_reminders",
        "schedule": crontab(hour=9, minute=0),
        "options": {"queue": "celery"},
    },
    # Card-expiry reminders — daily 09:30 UTC; emails subs whose saved card
    # expires this month / next month (once per card).
    "send-card-expiry-reminders-daily": {
        "task": "billing.send_card_expiry_reminders",
        "schedule": crontab(hour=9, minute=30),
        "options": {"queue": "celery"},
    },
}


# ─────────────────────────────────────────────────────────────
# 14.  REDIS CACHE
# ─────────────────────────────────────────────────────────────
CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.redis.RedisCache",
        # Use DB 1 for cache to keep it separate from Celery (DB 0).
        "LOCATION": env("REDIS_URL", "redis://127.0.0.1:6379/1"),
    }
}


# ─────────────────────────────────────────────────────────────
# 15.  STATIC & MEDIA FILES
# ─────────────────────────────────────────────────────────────
STATIC_URL  = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
MEDIA_ROOT  = BASE_DIR / "media"

STATICFILES_DIRS = [
    BASE_DIR / "apps" / "chatbots" / "static",
]

# ── File storage (Django 5 STORAGES API) ──────────────────────────────
# Two storages, kept deliberately separate:
#   • "default"      — PRIVATE uploads (invoice PDFs, KB documents). Local
#                      filesystem in dev; invoices manage their own S3 bucket
#                      via INVOICE_S3_BUCKET. NEVER made world-readable here.
#   • "public_media" — PUBLIC blog assets (cover images, OG images, author
#                      avatars) served on the marketing site. Local by default;
#                      set AWS_PUBLIC_ASSETS_BUCKET to serve from S3/CloudFront.
# Blog ImageFields opt into "public_media" via apps.blog.storages; everything
# else stays on "default", so private files can never leak into a public bucket.
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    "public_media": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
}
MEDIA_URL = "/media/"

# Public assets bucket (blog images/avatars) — e.g. kylo-public-assets.
AWS_PUBLIC_ASSETS_BUCKET = env("AWS_PUBLIC_ASSETS_BUCKET", "")
if AWS_PUBLIC_ASSETS_BUCKET:
    AWS_S3_REGION_NAME = env("AWS_S3_REGION_NAME", env("AWS_SES_REGION_NAME", "ap-south-1"))
    # Serve via a CDN when given (e.g. cdn.kylo.in), else the region S3 domain.
    # Credentials come from AWS_ACCESS_KEY_ID/SECRET or the IAM role (boto3
    # default chain) — never hard-coded here.
    AWS_PUBLIC_ASSETS_DOMAIN = env(
        "AWS_PUBLIC_ASSETS_DOMAIN",
        f"{AWS_PUBLIC_ASSETS_BUCKET}.s3.{AWS_S3_REGION_NAME}.amazonaws.com",
    )
    STORAGES["public_media"] = {
        "BACKEND": "storages.backends.s3.S3Storage",
        "OPTIONS": {
            "bucket_name": AWS_PUBLIC_ASSETS_BUCKET,
            "region_name": AWS_S3_REGION_NAME,
            "custom_domain": AWS_PUBLIC_ASSETS_DOMAIN,
            "location": "media",          # keys land under media/blog/covers/…
            "file_overwrite": False,      # never clobber a same-named upload
            "default_acl": None,          # no ACLs — bucket policy grants public read
            "querystring_auth": False,    # clean, cacheable public URLs for <img>/OG tags
            "object_parameters": {"CacheControl": "public, max-age=2592000"},
        },
    }

STATICFILES_FINDERS = [
    "django.contrib.staticfiles.finders.FileSystemFinder",
    "django.contrib.staticfiles.finders.AppDirectoriesFinder",
]


# ─────────────────────────────────────────────────────────────
# 16.  FILE UPLOAD LIMITS
# ─────────────────────────────────────────────────────────────
FILE_UPLOAD_MAX_MEMORY_SIZE = 10 * 1024 * 1024   # 10 MB
DATA_UPLOAD_MAX_MEMORY_SIZE = 10 * 1024 * 1024   # 10 MB
ALLOWED_DOCUMENT_TYPES      = ["pdf", "docx", "txt"]
MAX_DOCUMENT_SIZE           = 5 * 1024 * 1024    # 5 MB (beta)


# ─────────────────────────────────────────────────────────────
# 17.  MISC
# ─────────────────────────────────────────────────────────────
USE_PLAYWRIGHT = True

LANGUAGE_CODE = "en-us"
TIME_ZONE     = "UTC"
USE_I18N      = True
USE_TZ        = True

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"


# ─────────────────────────────────────────────────────────────
# 18.  LOGGING
# ─────────────────────────────────────────────────────────────
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "verbose": {
            "format": "{levelname} {asctime} {module} {message}",
            "style": "{",
        },
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "formatter": "verbose",
        },
        "file": {
            "class": "logging.FileHandler",
            "filename": BASE_DIR / "kylo.log",
            "formatter": "verbose",
        },
    },
    "root": {
        "handlers": ["console", "file"],
        "level": "INFO",
    },
    "loggers": {
        "django": {
            "handlers": ["console", "file"],
            "level": "INFO",
            "propagate": False,
        },
        "apps": {
            "handlers": ["console", "file"],
            "level": "DEBUG",
            "propagate": False,
        },
    },
}