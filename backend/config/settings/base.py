"""
Base Django settings for Finventory SaaS Platform.

This module contains settings shared across all environments.
Environment-specific overrides live in development.py / production.py.

Architecture note:
    - All secrets loaded via python-decouple (never hardcoded)
    - Apps are organised by domain under apps/
    - Logging uses structlog for structured, machine-parseable output
"""

import os
from pathlib import Path

# Ensure the logs directory exists so RotatingFileHandler can write to it.
# This is a no-op if the directory already exists.
Path(__file__).resolve().parent.parent.parent.joinpath("logs").mkdir(exist_ok=True)

from decouple import Csv, config

# ─── Paths ────────────────────────────────────────────────────────────────────
# BASE_DIR points to the `backend/` folder (one level above this settings pkg)
BASE_DIR = Path(__file__).resolve().parent.parent.parent

# ─── Core ─────────────────────────────────────────────────────────────────────
# Never use this default in production — production.py raises ImproperlyConfigured if it detects it
SECRET_KEY = config("SECRET_KEY", default="change-me-in-production-never-commit-real-key")

# Dedicated key for EncryptedCharField (apps/core/fields.py) — MFA secrets, SMTP
# passwords, e-invoicing API keys. Empty by default so dev/test keep using the
# SECRET_KEY fallback fields.py already has; production.py below requires this
# to be set (finding M-9 — it was never wired to any settings file, so setting
# the environment variable alone previously did nothing).
FIELD_ENCRYPTION_KEY = config("FIELD_ENCRYPTION_KEY", default="")
DEBUG = config("DEBUG", default=False, cast=bool)
ALLOWED_HOSTS: list[str] = config("ALLOWED_HOSTS", default="localhost,127.0.0.1", cast=Csv())

# Current version (the "Last updated" date) of the Terms, Privacy Policy, and DPA.
# Bump this when the legal documents materially change to re-prompt all users
# for acceptance (see AcceptTermsView + the frontend re-acceptance gate).
LEGAL_TERMS_VERSION = config("LEGAL_TERMS_VERSION", default="2026-07-13")

# ─── Third-party API keys ──────────────────────────────────────────────────────
# Paystack secret key — used for NUBAN account name resolution on the employee form.
# Get yours at https://dashboard.paystack.com/#/settings/developers
PAYSTACK_SECRET_KEY = config("PAYSTACK_SECRET_KEY", default="")
PAYSTACK_PUBLIC_KEY = config("PAYSTACK_PUBLIC_KEY", default="")

# Flutterwave secret key — used as an automatic fallback for NUBAN account name
# resolution whenever Paystack's resolver fails or is unavailable (e.g. Paystack
# test-mode/KYC restrictions blocking live bank resolution for some accounts).
# Get yours at https://dashboard.flutterwave.com/settings/apis
FLUTTERWAVE_SECRET_KEY = config("FLUTTERWAVE_SECRET_KEY", default="")

# Nango (nango.dev) — embedded auth + API-proxy for the Connectors feature
# (Slack, Google Sheets). apps.connectors.nango fails loudly
# (NangoNotConfiguredError, surfaced as a clear 503 from the API) rather than
# silently no-op-ing when these are unset, so the gap is visible instead of
# masquerading as "it just doesn't work". Set:
#   NANGO_SECRET_KEY     — from Nango's Environment Settings. This is the
#                           only key Nango's current Connect-Sessions API
#                           needs server-side; there is no separate
#                           client-facing "public key" in Nango's current
#                           auth model (unlike Paystack) — the frontend uses
#                           a short-lived session token minted server-side
#                           via this secret key instead. NANGO_PUBLIC_KEY
#                           below is kept only in case a future Nango API
#                           version reintroduces one; it is not read by any
#                           code path today.
#   NANGO_WEBHOOK_SECRET  — the "webhook signing key" from the same page
#                           (falls back to NANGO_SECRET_KEY if unset)
#   NANGO_SLACK_INTEGRATION_ID, NANGO_GOOGLE_SHEETS_INTEGRATION_ID,
#   NANGO_GOOGLE_DRIVE_INTEGRATION_ID, NANGO_GOOGLE_CALENDAR_INTEGRATION_ID,
#   NANGO_GOOGLE_MAIL_INTEGRATION_ID —
#     must match the integration IDs (unique_key) configured in the Nango
#     dashboard for the already-registered Slack/Google OAuth apps
#     (defaults: "slack", "google-sheets", "google-drive", "google-calendar",
#     "google-mail" — confirmed live against the real Nango API during
#     implementation, Aug 2026: create_connect_session succeeds for Google
#     Drive, Google Calendar, and Gmail using these exact default
#     integration IDs, so no env var override is actually needed unless the
#     product owner renamed them in the Nango dashboard. Gmail reuses the
#     SAME Google OAuth client already live for Sheets/Drive/Calendar — no
#     new Google Cloud console work was needed for it).
NANGO_SECRET_KEY = config("NANGO_SECRET_KEY", default="")
NANGO_PUBLIC_KEY = config("NANGO_PUBLIC_KEY", default="")  # currently unused — see note above
NANGO_WEBHOOK_SECRET = config("NANGO_WEBHOOK_SECRET", default="")
NANGO_SLACK_INTEGRATION_ID = config("NANGO_SLACK_INTEGRATION_ID", default="slack")
NANGO_GOOGLE_SHEETS_INTEGRATION_ID = config("NANGO_GOOGLE_SHEETS_INTEGRATION_ID", default="google-sheets")
NANGO_GOOGLE_DRIVE_INTEGRATION_ID = config("NANGO_GOOGLE_DRIVE_INTEGRATION_ID", default="google-drive")
NANGO_GOOGLE_CALENDAR_INTEGRATION_ID = config("NANGO_GOOGLE_CALENDAR_INTEGRATION_ID", default="google-calendar")
NANGO_GOOGLE_MAIL_INTEGRATION_ID = config("NANGO_GOOGLE_MAIL_INTEGRATION_ID", default="google-mail")

# Telegram (api.telegram.org) — the Telegram connector, apps.connectors.
# telegram. NOT brokered by Nango (there's no per-org OAuth grant here — see
# that module's docstring): one shared bot token for the whole platform,
# correlated to a specific org via a linking code exchanged over Telegram's
# own /start deep-link convention. apps.connectors.telegram fails loudly
# (TelegramNotConfiguredError) when TELEGRAM_BOT_TOKEN is unset, same
# discipline as Nango's settings above. Set:
#   TELEGRAM_BOT_TOKEN     — from @BotFather. Already provisioned as a
#                            Railway env var on audity-backend in production
#                            (bot: @AudityNotifyBot, confirmed live via
#                            getMe during implementation, Aug 2026).
#   TELEGRAM_BOT_USERNAME  — for building the t.me/<username>?start=<code>
#                            deep link (default: "AudityNotifyBot", matches
#                            production).
#   TELEGRAM_WEBHOOK_SECRET — optional defense-in-depth; if set, Telegram
#                            echoes it back on every webhook call and
#                            apps.connectors.views.telegram_webhook rejects
#                            anything that doesn't match. NOT required for
#                            the feature to work correctly (see
#                            telegram.verify_webhook_secret's docstring) —
#                            but if set here, the SAME value must also be
#                            passed to the one-time `setup_telegram_webhook`
#                            management command's --secret flag, run AFTER
#                            this backend revision is deployed (setWebhook
#                            reconfigures the live bot's single global
#                            webhook target immediately — see that
#                            management command's docstring for why it must
#                            never run against a not-yet-deployed URL).
TELEGRAM_BOT_TOKEN = config("TELEGRAM_BOT_TOKEN", default="")
TELEGRAM_BOT_USERNAME = config("TELEGRAM_BOT_USERNAME", default="AudityNotifyBot")
TELEGRAM_WEBHOOK_SECRET = config("TELEGRAM_WEBHOOK_SECRET", default="")

# Frontend base URL (kept for reference; verify-email now uses backend URL directly)
FRONTEND_URL = config("FRONTEND_URL", default="http://localhost:3000")
# Backend public URL — used to build email verification links for desktop app
BACKEND_URL = config("BACKEND_URL", default="http://localhost:8000")

# Help-desk: every support ticket (and customer reply) is emailed here.
SUPPORT_TICKET_EMAIL = config("SUPPORT_TICKET_EMAIL", default="support@auditytechnologies.com")

# Groq AI key — powers the "Explain My Money" AI assistant (free globally)
# Get yours free at https://console.groq.com/keys
GROQ_API_KEY = config("GROQ_API_KEY", default="")

# NOTE: AI bank reconciliation reuses GROQ_API_KEY defined below

# ─── PostHog Analytics ────────────────────────────────────────────────────────
POSTHOG_API_KEY = config("POSTHOG_API_KEY", default="")
POSTHOG_HOST = config("POSTHOG_HOST", default="https://us.i.posthog.com")

# ─── FIRS E-Invoicing (DigiTax) ───────────────────────────────────────────────
# DigiTax (Namiri Technology Ltd) is the NITDA-accredited System Integrator + APP
# that mediates between Audity and the FIRS FIRSMBS e-invoicing system.
#
# These are platform-level defaults. Per-org credentials are stored encrypted in
# FirsConfig.app_api_key (EncryptedCharField) and take precedence over these vars.
# Set DIGITAX_APP_API_KEY here as a fallback for single-tenant deployments.
#
# Sandbox vs production is controlled per-org via FirsConfig.use_sandbox.
DIGITAX_APP_API_KEY    = config("DIGITAX_APP_API_KEY", default="")
DIGITAX_BASE_URL       = config("DIGITAX_BASE_URL", default="https://api.digitax.tech/ng/v1")
DIGITAX_SANDBOX_URL    = config("DIGITAX_SANDBOX_URL", default="https://api-dev.digitax.tech/ng/v1")
# HMAC-SHA256 secret used to verify authenticity of DigiTax webhook callbacks.
# Set this to a long random string and register the same value on your DigiTax dashboard.
DIGITAX_WEBHOOK_SECRET = config("DIGITAX_WEBHOOK_SECRET", default="")

# ─── Application Definition ───────────────────────────────────────────────────
DJANGO_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
]

THIRD_PARTY_APPS = [
    "rest_framework",
    "rest_framework_simplejwt",
    "rest_framework_simplejwt.token_blacklist",
    "corsheaders",
    "django_filters",
    "drf_spectacular",
    "django_celery_beat",
    "anymail",
    "django_prometheus",   # exposes /metrics for Prometheus → Grafana
]

LOCAL_APPS = [
    "apps.core",
    "apps.tenancy",
    "apps.authentication",
    "apps.subscriptions",
    "apps.inventory",
    "apps.suppliers",
    "apps.purchases",
    "apps.sales",
    "apps.customers",
    "apps.credits",
    "apps.expenses",
    "apps.tax",
    "apps.reports",
    "apps.quotes",
    "apps.bills",
    "apps.accounting",
    "apps.payroll",
    "apps.payments",
    "apps.budgets",
    "apps.ai",
    "apps.einvoicing",   # FIRS e-invoicing via DigiTax — gated by FirsConfig.is_enrolled
    "apps.helpdesk",     # support ticket management
    "apps.pos",          # hospitality POS: tables, orders, KOT
    "apps.storefront",   # public shop page + QR table ordering (unauthenticated)
    "apps.messaging",    # isolated in-app instant messaging (Track B)
    "apps.integrations", # paid integrations marketplace: webhooks + Zapier (Track C) — hidden from nav in v1, kept alive for existing paying customers
    "apps.connectors",   # one-click OAuth connectors (Slack, Google Sheets) via Nango
    "apps.notifications",  # in-app bell + optional email via the org's own mailbox
    "apps.mobile",       # phone app: sessions, passes, allow-list gate, level control (off unless MOBILE_API_ENABLED)
]

INSTALLED_APPS = DJANGO_APPS + THIRD_PARTY_APPS + LOCAL_APPS

# ─── Middleware ────────────────────────────────────────────────────────────────
MIDDLEWARE = [
    # Prometheus request timing — MUST be the very first middleware so it wraps
    # the whole stack (see PrometheusAfterMiddleware at the bottom of this list).
    "django_prometheus.middleware.PrometheusBeforeMiddleware",
    "django.middleware.security.SecurityMiddleware",
    # Phone replies must be JSON (no file can leave through a phone pass). Wraps the whole stack below it.
    "apps.mobile.middleware.MobileResponseGuardMiddleware",
    "apps.core.security_middleware.SecurityHeadersMiddleware",  # security headers on every response
    "corsheaders.middleware.CorsMiddleware",          # must be before CommonMiddleware
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    # PostgreSQL RLS — MUST come before TenantMiddleware so the session variable
    # is set before TenantMiddleware queries tenancy_organisation (which is RLS-protected).
    "apps.core.middleware.RLSMiddleware",
    # Custom tenant resolution middleware
    "apps.tenancy.middleware.TenantMiddleware",
    # White-label domain detection — attaches request.white_label for branded login
    "apps.tenancy.white_label_middleware.WhiteLabelMiddleware",
    # Lets the period-lock guard see who is acting (time-limited posting grants).
    "apps.accounting.period_guard.PeriodGuardMiddleware",
    # NOTE: PostHogMiddleware (server-side `api_request` per call) is intentionally
    # disabled — it fired one event on every authenticated API request, which is
    # far too noisy and costly (PostHog bills per event). Product analytics is
    # handled client-side instead (frontend `$pageview` + identified users).
    # The middleware class still exists in apps/core/posthog_middleware.py if a
    # scoped (writes-only) version is ever wanted.
    # Universal audit recorder — must run AFTER auth + tenant resolution.
    "apps.core.middleware.AuditTrailMiddleware",
    # Prometheus response timing — MUST be the very last middleware.
    "django_prometheus.middleware.PrometheusAfterMiddleware",
]

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"
ASGI_APPLICATION = "config.asgi.application"

# ─── Database ─────────────────────────────────────────────────────────────────
# Scaling note: Use connection pooling (PgBouncer) in production.
# The DATABASE_URL pattern makes cloud deployments trivial.
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": config("DB_NAME", default="finventory"),
        "USER": config("DB_USER", default="postgres"),
        # Default to empty string — production.py will raise if this is missing/weak
        "PASSWORD": config("DB_PASSWORD", default=""),
        "HOST": config("DB_HOST", default="localhost"),
        "PORT": config("DB_PORT", default="5432"),
        "CONN_MAX_AGE": config("DB_CONN_MAX_AGE", default=60, cast=int),
        "OPTIONS": {
            "connect_timeout": 10,
            # Enforce SSL for all DB connections in any environment that provides a cert
            # (Railway sets sslmode=require automatically via DATABASE_URL)
        },
    }
}

# ─── Custom Auth Model ────────────────────────────────────────────────────────
AUTH_USER_MODEL = "authentication.User"

# ─── Password Hashing ─────────────────────────────────────────────────────────
# Argon2id is the OWASP-recommended winner of the Password Hashing Competition.
# It is memory-hard (resists GPU/ASIC attacks) and is the strongest hasher
# available in Django. Existing PBKDF2 hashes are transparently upgraded to
# Argon2 on next login.
PASSWORD_HASHERS = [
    "django.contrib.auth.hashers.Argon2PasswordHasher",   # primary — all new passwords
    "django.contrib.auth.hashers.PBKDF2PasswordHasher",   # legacy — upgrades on login
    "django.contrib.auth.hashers.PBKDF2SHA1PasswordHasher",
    "django.contrib.auth.hashers.BCryptSHA256PasswordHasher",
]

# ─── Password Validation ──────────────────────────────────────────────────────
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator", "OPTIONS": {"min_length": 10}},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

# ─── Internationalisation ──────────────────────────────────────────────────────
LANGUAGE_CODE = "en-us"
TIME_ZONE = config("TIME_ZONE", default="UTC")
USE_I18N = True
USE_TZ = True

# ─── Static & Media Files ─────────────────────────────────────────────────────
STATIC_URL = "/static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
MEDIA_URL = "/media/"
MEDIA_ROOT = BASE_DIR / "media"

# ─── Default Primary Key ──────────────────────────────────────────────────────
# Using UUID throughout for tenant-safety and horizontal scale.
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# ─── Django REST Framework ────────────────────────────────────────────────────
# Accounts exempt from the global per-user rate limit (named scopes such as
# login and register still apply). Comma-separated emails; empty by default so
# no environment is exempt unless it says so. Used for the E2E smoke account,
# whose single suite run costs more requests than the hourly ceiling allows —
# see ExemptibleUserRateThrottle in apps/core/throttles.py.
# Webhooks now need the Custom Webhooks add-on or an Enterprise plan. Webhook
# subscriptions that were already running free keep delivering until this date
# (YYYY-MM-DD), then pause (never deleted) until the add-on is bought. Empty =
# no grace period for them. Set it to about 60 days after the release that
# introduces the gate, after telling owners.
WEBHOOK_LEGACY_GRACE_UNTIL = config("WEBHOOK_LEGACY_GRACE_UNTIL", default="")

THROTTLE_EXEMPT_EMAILS = frozenset(
    e.strip().lower()
    for e in config("THROTTLE_EXEMPT_EMAILS", default="").split(",")
    if e.strip()
)

# How many proxies sit in front of the app (the AWS load balancer = 1). DRF's throttles use it to
# pick the caller's address from the RIGHT end of X-Forwarded-For, which only our own proxy writes.
# Without it a caller could send a made-up header and get a fresh rate-limit bucket every request.
NUM_PROXIES = config("NUM_PROXIES", default=1, cast=int)

REST_FRAMEWORK = {
    "NUM_PROXIES": NUM_PROXIES,
    "DEFAULT_AUTHENTICATION_CLASSES": [
        "apps.authentication.backends.VersionedJWTAuthentication",
        # Phone app: "Authorization: Mobile <pass>". Deny-by-default allow-list lives inside
        # this class (apps/mobile/authentication.py); it ignores every other header word.
        "apps.mobile.authentication.MobileAuthentication",
    ],
    "DEFAULT_PERMISSION_CLASSES": [
        "rest_framework.permissions.IsAuthenticated",
        "apps.core.permissions.IsVerified",
        "apps.core.permissions.PlanMemberLimitActive",
    ],
    "DEFAULT_RENDERER_CLASSES": [
        # Same as JSONRenderer for everyone, except replies to a phone pass, which are cut
        # down to the fields the phone is allowed to see (apps/mobile/renderers.py).
        "apps.mobile.renderers.MobileAwareJSONRenderer",
    ],
    # Disable DRF's ?format= query param interception — report views handle
    # ?format=excel/pdf internally via dispatch_export; DRF has no Excel/PDF
    # renderers and would return 406 NotAcceptable before the view runs.
    "URL_FORMAT_OVERRIDE": None,
    "DEFAULT_PARSER_CLASSES": [
        "rest_framework.parsers.JSONParser",
        "rest_framework.parsers.MultiPartParser",
    ],
    "DEFAULT_FILTER_BACKENDS": [
        "django_filters.rest_framework.DjangoFilterBackend",
        "rest_framework.filters.SearchFilter",
        "rest_framework.filters.OrderingFilter",
    ],
    # Global pagination prevents accidental full-table dumps
    "DEFAULT_PAGINATION_CLASS": "apps.core.pagination.StandardResultsSetPagination",
    "PAGE_SIZE": 25,
    "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
    # Structured error responses across the board
    "EXCEPTION_HANDLER": "apps.core.exceptions.custom_exception_handler",
    # Rate limiting — per-scope limits applied on auth endpoints
    "DEFAULT_THROTTLE_CLASSES": [
        "rest_framework.throttling.AnonRateThrottle",
        "apps.core.throttles.ExemptibleUserRateThrottle",
    ],
    "DEFAULT_THROTTLE_RATES": {
        # ── Global fallback limits ─────────────────────────────────────────
        "anon": "60/hour",             # Unauthenticated catch-all
        "user": "1000/hour",           # Authenticated catch-all
        # ── Auth endpoints (per-IP) ────────────────────────────────────────
        "login": "20/minute",          # LoginRateThrottle — brute-force guard
        "register": "3/hour",          # RegisterRateThrottle — signup spam guard
        "token_refresh": "10/minute",  # TokenRefreshRateThrottle
        "password_change": "3/hour",   # PasswordChangeRateThrottle
        "password_reset_request": "5/hour",   # PasswordResetRequestRateThrottle
        "password_reset_confirm": "10/hour",  # PasswordResetConfirmRateThrottle
        "resend_verification": "3/hour",      # ResendVerificationRateThrottle
        "check_verification": "30/minute",    # CheckVerificationRateThrottle
        "mfa_verify": "10/minute",            # MFAVerifyRateThrottle
        "offline_verifier": "5/hour",         # OfflineVerifierRateThrottle — offline re-auth issuance
        # ── Business endpoints ─────────────────────────────────────────────
        "storefront_browse": "120/minute",  # browsing a public shop
        "storefront_order": "10/minute",    # placing an order writes to the DB
        "storefront_quote": "20/minute",    # the checkout price check (no writes, but still free work)
        "bank_resolve": "20/minute",   # BankResolveRateThrottle — Paystack proxy
        "invitation": "10/hour",       # InvitationRateThrottle — team management
        "webhook": "300/minute",       # WebhookRateThrottle — Paystack inbound events
        "public_read": "30/minute",    # PublicReadRateThrottle — plan listing etc.
        "ping": "120/minute",          # PingRateThrottle — Tauri offline probe (15s interval)
        "ai_support": "20/minute",     # AISupportRateThrottle — public support chat widget
        "financial_write": "60/minute", # FinancialWriteThrottle — invoice/payment/expense writes
        # ── Phone app (apps/mobile/throttles.py). Per-address limits are generous on purpose:
        # many phones share one carrier address. The real brakes are per person, per 2-step
        # challenge and per phone session (see views).
        "mobile_login": "60/minute",
        "mobile_mfa": "60/minute",
        "mobile_refresh": "120/minute",
    },
}

# ─── JWT Configuration ────────────────────────────────────────────────────────
from datetime import timedelta  # noqa: E402

SIMPLE_JWT = {
    "ACCESS_TOKEN_LIFETIME": timedelta(minutes=config("JWT_ACCESS_MINUTES", default=15, cast=int)),
    "REFRESH_TOKEN_LIFETIME": timedelta(days=config("JWT_REFRESH_DAYS", default=7, cast=int)),
    "ROTATE_REFRESH_TOKENS": True,
    "BLACKLIST_AFTER_ROTATION": True,           # requires token_blacklist app
    "UPDATE_LAST_LOGIN": True,
    "ALGORITHM": "HS256",
    "SIGNING_KEY": config("SECRET_KEY", default="change-me-in-production-never-commit-real-key"),
    # Explicitly reject all other algorithms — prevents algorithm-confusion attacks
    "ALLOWED_ALGORITHMS": ["HS256"],
    "AUTH_HEADER_TYPES": ("Bearer",),
    "AUTH_HEADER_NAME": "HTTP_AUTHORIZATION",
    "USER_ID_FIELD": "id",
    "USER_ID_CLAIM": "user_id",
    # Prevent token reuse after a user is deactivated
    "CHECK_REVOCATION_ON_AUTHENTICATION": False,  # handled by BLACKLIST_AFTER_ROTATION
    # Include tenant + role claims for single-request authorization
    "TOKEN_OBTAIN_SERIALIZER": "apps.authentication.serializers.CustomTokenObtainPairSerializer",
}

# ─── Phone app (apps/mobile) ──────────────────────────────────────────────────
# Kill switch. Off by default in EVERY settings file: with it off, phone sign-in and every
# phone pass are refused and nothing else changes. Turn on per environment only.
# Phone sale and payment ceilings (naira, VAT included). Founder decision 28 Dec 2026: the tax adviser's
# numbers (1,000,000 per sale, 1,000,000 per payment, 3,000,000 per person per day).
MOBILE_SALE_MAX_AMOUNT = config("MOBILE_SALE_MAX_AMOUNT", default="1000000")
MOBILE_PAYMENT_MAX_AMOUNT = config("MOBILE_PAYMENT_MAX_AMOUNT", default="1000000")
MOBILE_DAILY_MAX_AMOUNT = config("MOBILE_DAILY_MAX_AMOUNT", default="3000000")
MOBILE_DAILY_MAX_COUNT = config("MOBILE_DAILY_MAX_COUNT", default=100, cast=int)
# Credit and part-paid phone sales stay off until the founder answers the credit-limit question (Q4).
MOBILE_ALLOW_CREDIT_SALE = config("MOBILE_ALLOW_CREDIT_SALE", default=False, cast=bool)
MOBILE_API_ENABLED = config("MOBILE_API_ENABLED", default=False, cast=bool)
# Expense create writes to the ledger, so a phone may not do it until the founder accepts it in
# writing and the senior accountant signs off (server_design.md 5.3). Off by default everywhere.
MOBILE_ALLOW_EXPENSE_CREATE = config("MOBILE_ALLOW_EXPENSE_CREATE", default=False, cast=bool)
# Largest single expense a phone may create when the switch above is on (naira). Placeholder
# taken from the plan's suggestion for decision N3; it is a founder decision.
MOBILE_EXPENSE_MAX_AMOUNT = config("MOBILE_EXPENSE_MAX_AMOUNT", default="500000")
# Own signing key for phone passes (never the web SECRET_KEY). Empty here on purpose: production
# refuses to start with the switch on and no real key (config/settings/production.py); the test
# settings derive one.
MOBILE_SIGNING_KEY = config("MOBILE_SIGNING_KEY", default="")
# Key for the emailed 6-digit codes (reset, account deletion): HMAC-SHA256, apps/mobile/codes.py. Its own key, never SECRET_KEY.
MOBILE_CODE_HMAC_KEY = config("MOBILE_CODE_HMAC_KEY", default="")
MOBILE_ACCESS_SECONDS = 10 * 60                 # access pass life
MOBILE_REFRESH_IDLE_DAYS = 14                   # refresh pass dies after this long unused
MOBILE_SESSION_MAX_DAYS = 30                    # hard limit from the full sign-in
MOBILE_REFRESH_GRACE_SECONDS = 30               # one re-issue for a lost reply
MOBILE_REFRESH_PER_SESSION_PER_HOUR = 20        # brake per phone session (a busy phone uses ~6)
MOBILE_LEVEL_RAISE_PER_HOUR = 5                 # password-checked level raises per person per hour
MOBILE_CORS_ORIGINS = config("MOBILE_CORS_ORIGINS", default="https://localhost,capacitor://localhost", cast=Csv())  # the Android app's page address; allowed for /api/v1/mobile/ only (apps/mobile/cors.py)
MOBILE_REVOKED_SESSION_KEEP_DAYS = 90           # revoked or expired sessions are deleted after this

# ─── CORS ─────────────────────────────────────────────────────────────────────
CORS_ALLOWED_ORIGINS: list[str] = config(
    "CORS_ALLOWED_ORIGINS",
    # tauri://localhost  → Tauri v2 desktop app origin (macOS/Linux)
    # http://tauri.localhost → Tauri v2 desktop app origin on WINDOWS, which is
    #   the desktop platform we ship. Desktop requests normally go out through
    #   the Rust HTTP plugin (no CORS at all), but api.ts falls back to the
    #   WebView's own fetch when that plugin throws — and without this entry
    #   that fallback is refused by the browser, so the app cannot sign in and
    #   shows no error, because the request never reaches the server.
    # capacitor://localhost → Capacitor Android/iOS WebView origin
    # http://localhost  → Capacitor Android http scheme fallback
    default=(
        "http://localhost:3000,"
        "http://127.0.0.1:3000,"
        "tauri://localhost,"
        "http://tauri.localhost,"
        "capacitor://localhost,"
        "http://localhost"
    ),
    cast=Csv(),
)
CORS_ALLOW_CREDENTIALS = True
# Apply CORS headers to both API routes and media files so that browsers
# (e.g. the Vercel web app) can fetch uploaded logos/avatars via fetch().
CORS_URLS_REGEX = r'^/(api/|media/).*$'

# Extend default headers to include the tenant header used by all API requests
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
    "x-organisation-id",   # required for tenant resolution
    "x-bypass-cache",      # messaging polling opt-out — see api.ts
    # The browser build replays changes saved offline with this header. If it
    # is not listed, the browser refuses the replay before it leaves the
    # device, and offline saves made in a web browser never reach the server.
    "x-offline-retry",
    # Sent when a settlement CSV is uploaded, so the server knows the file name.
    "x-file-name",
    # Sent on every money-moving call (void, refund, payment, sale, top-up) so a
    # retry is safe. If it is not listed the browser refuses before the call leaves.
    "idempotency-key",
    # The phone app stamps each queued sale or payment with the device time it was saved.
    "x-client-created-at",
]

# Trusted origins for CSRF — mirrors CORS list so packaged apps can POST
CSRF_TRUSTED_ORIGINS: list[str] = config(
    "CSRF_TRUSTED_ORIGINS",
    default=(
        "http://localhost:3000,"
        "tauri://localhost,"
        "http://tauri.localhost,"
        "capacitor://localhost,"
        "http://localhost"
    ),
    cast=Csv(),
)

# ─── Admin URL ────────────────────────────────────────────────────────────────
# Obfuscate the admin path via environment variable — never use the default /admin/
# in production. Generate a random path: python -c "import secrets; print(secrets.token_hex(8))"
ADMIN_URL = config("ADMIN_URL", default="admin/")

# ─── File Upload Limits ───────────────────────────────────────────────────────
DATA_UPLOAD_MAX_MEMORY_SIZE = 10 * 1024 * 1024   # 10 MB max request body
FILE_UPLOAD_MAX_MEMORY_SIZE = 5 * 1024 * 1024    # 5 MB max file upload

# ─── Security Headers ─────────────────────────────────────────────────────────
# These are enforced in production by Django's SecurityMiddleware.
# Safe to set in all environments — browsers will honour them regardless of DEBUG.
X_FRAME_OPTIONS = "DENY"                          # Prevent clickjacking
SECURE_CONTENT_TYPE_NOSNIFF = True                # Prevent MIME-type sniffing
SECURE_BROWSER_XSS_FILTER = True                  # Legacy IE XSS filter header
REFERRER_POLICY = "strict-origin-when-cross-origin"
PERMISSIONS_POLICY = "geolocation=(), microphone=(), camera=()"

# ─── Caching (Redis) ──────────────────────────────────────────────────────────
REDIS_URL = config("REDIS_URL", default="redis://localhost:6379/0")

CACHES = {
    "default": {
        "BACKEND": "django_redis.cache.RedisCache",
        "LOCATION": REDIS_URL,
        "OPTIONS": {
            "CLIENT_CLASS": "django_redis.client.DefaultClient",
            "SOCKET_CONNECT_TIMEOUT": 5,
            "SOCKET_TIMEOUT": 5,
        },
        "KEY_PREFIX": "finventory",
    }
}

# ─── Celery ───────────────────────────────────────────────────────────────────
CELERY_BROKER_URL = config("CELERY_BROKER_URL", default=REDIS_URL)
CELERY_RESULT_BACKEND = config("CELERY_RESULT_BACKEND", default=REDIS_URL)
CELERY_ACCEPT_CONTENT = ["json"]
CELERY_TASK_SERIALIZER = "json"
CELERY_RESULT_SERIALIZER = "json"
CELERY_TIMEZONE = TIME_ZONE
CELERY_TASK_TRACK_STARTED = True

# Windows-compatible worker pool.
# Celery's default prefork pool uses POSIX semaphores which Windows (WinError 5)
# rejects. 'solo' runs tasks in the same process — fine for a single-server dev
# or staging setup. On Linux/Mac the default 'prefork' is used automatically.
import sys as _sys  # noqa: E402
if _sys.platform == "win32":
    CELERY_WORKER_POOL = "solo"

# ─── Celery Beat (Periodic Tasks) ─────────────────────────────────────────────
# Start the beat scheduler alongside the worker:
#   celery -A config.celery beat --loglevel=info --scheduler django_celery_beat.schedulers:DatabaseScheduler
# Or with a simple file-based scheduler for single-server deployments:
#   celery -A config.celery beat --loglevel=info
from celery.schedules import crontab  # noqa: E402

CELERY_BEAT_SCHEDULE = {
    # Mark overdue invoices daily at 00:05
    "mark-overdue-invoices-daily": {
        "task": "sales.mark_overdue_invoices",
        "schedule": crontab(hour=0, minute=5),
    },
    # Refund / void requests nobody decided within 7 days expire (daily 00:20)
    "expire-refund-requests-daily": {
        "task": "sales.expire_refund_requests",
        "schedule": crontab(hour=0, minute=20),
    },
    # Customers' store-credit balances must equal GL 2050 (daily 00:30; alerts the managers on a gap)
    "check-store-credit-daily": {
        "task": "customers.check_store_credit_balances",
        "schedule": crontab(hour=0, minute=30),
    },
    # Delete saved answers to retried requests (idempotency records) that expired, daily at 00:40
    "purge-expired-idempotency-records-daily": {
        "task": "core.purge_expired_idempotency_records",
        "schedule": crontab(hour=0, minute=40),
    },
    # Phone app retention: expired refresh passes and long-ended phone sessions, daily at 00:50
    "cleanup-mobile-sessions-daily": {
        "task": "mobile.cleanup_mobile_sessions",
        "schedule": crontab(hour=0, minute=50),
    },
    # Phone app: anonymise people whose 30-day account deletion wait is over, daily at 01:10
    "finalize-account-deletions-daily": {
        "task": "mobile.finalize_account_deletions",
        "schedule": crontab(hour=1, minute=10),
    },
    # Generate recurring invoices daily at 00:10
    "generate-recurring-invoices-daily": {
        "task": "sales.generate_recurring_invoices",
        "schedule": crontab(hour=0, minute=10),
    },
    # Run monthly depreciation on the 1st of each month at 01:00
    "run-monthly-depreciation": {
        "task": "accounting.run_monthly_depreciation",
        "schedule": crontab(hour=1, minute=0, day_of_month=1),
    },
    # Daily control checks: ledger control accounts vs the open items behind them (03:30)
    "run-daily-control-checks": {
        "task": "accounting.run_daily_control_checks",
        "schedule": crontab(hour=3, minute=30),
    },
    # Accrue leave for the month just ended, on the 1st at 01:15
    "accrue-monthly-leave": {
        "task": "payroll.accrue_monthly_leave",
        "schedule": crontab(hour=1, minute=15, day_of_month=1),
    },
    # Post the leave-accrual GL true-up (delta vs last-posted, to account 2850
    # Accrued Leave) on the 1st at 01:20 — right after accrue-monthly-leave
    # updates the balances it reads. Without this the leave liability never
    # posts to the balance sheet (IFRS-for-SMEs Section 28: accrued-but-unpaid
    # short-term compensated absences must be recognised as a liability as
    # earned).
    "post-leave-accrual-true-up": {
        "task": "payroll.post_leave_accrual_true_up",
        "schedule": crontab(hour=1, minute=20, day_of_month=1),
    },
    # Log overdue statutory remittances daily at 06:00
    "flag-overdue-remittances": {
        "task": "payroll.flag_overdue_remittances",
        "schedule": crontab(hour=6, minute=0),
    },
    # Weekly document-expiry sweep (60/30/7-day thresholds), Monday 06:30 —
    # was fully built but never registered here, so it never fired.
    "flag-expiring-documents-weekly": {
        "task": "payroll.flag_expiring_documents",
        "schedule": crontab(hour=6, minute=30, day_of_week=1),
    },
    # Close out salary advances whose period has already been paid, daily 02:00
    "expire-stale-advances": {
        "task": "payroll.expire_stale_advances",
        "schedule": crontab(hour=2, minute=0),
    },
    # Archive previous month's expenses/income into a named folder on the 1st at 00:20
    "archive-expenses-to-monthly-folders": {
        "task": "expenses.archive_to_monthly_folders",
        "schedule": crontab(hour=0, minute=20, day_of_month=1),
    },
    # Create year-archive folders on Jan 1 at 00:30 (invoices) and 00:35 (bills)
    "create-invoice-year-archive": {
        "task": "sales.create_year_archive_folders",
        "schedule": crontab(hour=0, minute=30, month_of_year=1, day_of_month=1),
    },
    "create-bill-year-archive": {
        "task": "bills.create_year_archive_folders",
        "schedule": crontab(hour=0, minute=35, month_of_year=1, day_of_month=1),
    },
    # Check for expired trials and subscriptions every hour
    "expire-subscriptions-hourly": {
        "task": "subscriptions.expire_subscriptions",
        "schedule": crontab(hour="*", minute=0),
    },
    # Confirm pending commission entries after 48h chargeback window (every 6h)
    "confirm-pending-commissions": {
        "task": "subscriptions.confirm_pending_commissions",
        "schedule": crontab(hour="*/6", minute=15),
    },
    # Flag commission entries stuck in pending for >7 days (daily)
    "flag-stale-pending-commissions": {
        "task": "subscriptions.flag_stale_pending_commissions",
        "schedule": crontab(hour=2, minute=0),
    },
    # ── FIRS e-invoicing (DigiTax) ────────────────────────────────────────────
    # Retry FAILED / SUBMITTED-but-stale submissions every 30 minutes.
    # Only runs for organisations with FirsConfig.is_enrolled = True.
    "firs-retry-failed-submissions": {
        "task": "einvoicing.retry_failed_submissions",
        "schedule": crontab(minute="*/30"),
    },
    # Daily 23:00 — batch-report all today's B2C invoices to DigiTax.
    # B2C invoices are not cleared individually; they go through this daily batch.
    "firs-report-b2c-invoices": {
        "task": "einvoicing.report_b2c_invoices",
        "schedule": crontab(hour=23, minute=0),
    },
    # ── Tax Compliance Calendar ───────────────────────────────────────────────
    # 1st of each month at 00:45 — create VAT return obligation for prior month
    "generate-monthly-vat-obligations": {
        "task": "tax.generate_monthly_vat_obligations",
        "schedule": crontab(hour=0, minute=45, day_of_month=1),
    },
    # 1st of each month at 00:50 — create PAYE remittance obligation for prior month
    "generate-monthly-paye-obligations": {
        "task": "tax.generate_monthly_paye_obligations",
        "schedule": crontab(hour=0, minute=50, day_of_month=1),
    },
    # Daily at 06:00 — flag overdue obligations
    "flag-overdue-tax-obligations": {
        "task": "tax.flag_overdue_tax_obligations",
        "schedule": crontab(hour=6, minute=0),
    },
    # ── Integrations marketplace (Track C) ────────────────────────────────────
    # Webhook delivery should feel near-real-time, unlike the jobs above —
    # every 2 minutes rather than daily/weekly.
    "deliver-pending-webhooks": {
        "task": "integrations.deliver_pending_webhooks",
        "schedule": timedelta(minutes=2),
    },
    # ── Connectors (Slack / Google Sheets via Nango) ──────────────────────────
    "deliver-pending-connector-events": {
        "task": "connectors.deliver_pending_connector_events",
        "schedule": timedelta(minutes=2),
    },
}

# ─── OpenAPI / Spectacular ────────────────────────────────────────────────────
SPECTACULAR_SETTINGS = {
    "TITLE": "Finventory API",
    "DESCRIPTION": "Production-grade Accounting & Inventory Management SaaS",
    "VERSION": "1.0.0",
    "SERVE_INCLUDE_SCHEMA": False,
    "COMPONENT_SPLIT_REQUEST": True,
}

# ─── Logging ──────────────────────────────────────────────────────────────────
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
    "handlers": {
        "console": {
            "level": "DEBUG",
            "class": "logging.StreamHandler",
            "formatter": "verbose",
        },
        "file": {
            "level": "WARNING",
            "class": "logging.handlers.RotatingFileHandler",
            "filename": BASE_DIR / "logs" / "finventory.log",
            "maxBytes": 1024 * 1024 * 10,  # 10 MB
            "backupCount": 5,
            "formatter": "verbose",
            "delay": True,  # Don't open the file until the first log message — safe in CI/test envs where logs/ may not exist
        },
    },
    "root": {
        "handlers": ["console"],
        "level": "INFO",
    },
    "loggers": {
        "django": {
            "handlers": ["console"],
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

# ── Sales tax rules (apps/sales/rules.py) ────────────────────────────────────
# The VAT rate for a taxable product with no VAT class (Nigeria Tax Act 2025).
STANDARD_VAT_RATE = "7.5"

# VAT on a delivery charge follows the goods it travels with. ON by default (0.4.3). Set the environment
# variable SALES_DELIVERY_VAT_FOLLOWS_GOODS=false to switch it off for NEW invoices (the rollback switch):
# invoices already raised keep the treatment they were created with (Invoice.delivery_vat_applied), and the
# screens read the value from the organisation record, so nothing else needs to change.
SALES_DELIVERY_VAT_FOLLOWS_GOODS = config("SALES_DELIVERY_VAT_FOLLOWS_GOODS", default=True, cast=bool)
