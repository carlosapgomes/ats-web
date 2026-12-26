"""Base Django settings for ATS Web."""

import os
from pathlib import Path

from dotenv import load_dotenv

from config.settings.secrets import _environment_or_file

BASE_DIR = Path(__file__).resolve().parent.parent.parent

load_dotenv(BASE_DIR / ".env")

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "apps.accounts",
    "apps.cases",
    "apps.admin_ui",
    "apps.dashboard",
    "apps.intake",
    "apps.llm",
    "apps.pipeline",
    "apps.doctor",
    "apps.scheduler",
    "django_q",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "apps.accounts.middleware.ActiveRoleMiddleware",
    "apps.accounts.middleware.IntranetGuardMiddleware",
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
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "apps.accounts.context_processors.role_context",
                "apps.accounts.context_processors.queue_counts",
                "apps.accounts.context_processors.app_display_name",
                "apps.accounts.context_processors.notification_unread_count",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"

AUTH_USER_MODEL = "accounts.User"

LOGIN_URL = "/login/"
LOGIN_REDIRECT_URL = "/"
LOGOUT_REDIRECT_URL = "/login/"

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

LANGUAGE_CODE = "pt-br"
TIME_ZONE = "America/Bahia"
USE_I18N = True
USE_TZ = True

STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
STATICFILES_DIRS = [BASE_DIR / "static"]

MEDIA_URL = "media/"
MEDIA_ROOT = BASE_DIR / "media"

# Upload limits
DATA_UPLOAD_MAX_MEMORY_SIZE = 20 * 1024 * 1024  # 20 MB
FILE_UPLOAD_MAX_MEMORY_SIZE = 20 * 1024 * 1024  # 20 MB

# INTAKE limits — upload múltiplo NIR
INTAKE_MAX_FILES_PER_BATCH = 30
INTAKE_MAX_UPLOAD_BYTES_PER_FILE = 20 * 1024 * 1024  # 20 MB
INTAKE_MAX_UPLOAD_BYTES_PER_BATCH = 600 * 1024 * 1024  # 600 MB

# Attachment limits — anexos clínicos
INTAKE_MAX_ATTACHMENTS_PER_CASE = 10
INTAKE_MAX_ATTACHMENT_BYTES_PER_FILE = 20 * 1024 * 1024  # 20 MB
INTAKE_MAX_ATTACHMENT_BYTES_PER_CASE = 200 * 1024 * 1024  # 200 MB

# Regulation report gate — deterministic detection thresholds
# Minimum cleaned text length to evaluate as a regulation report
INTAKE_REGULATION_MIN_TEXT_CHARS = 500
# Minimum number of operational section labels that must be present
INTAKE_REGULATION_MIN_OPERATIONAL_SECTIONS = 3

# Intranet Guard
# Range CIDR da intranet (ex: "10.0.0.0/8" ou "192.168.0.0/16")
# Se vazio, papéis nir/scheduler são bloqueados de qualquer IP.
INTRANET_IP_RANGE = os.environ.get("INTRANET_IP_RANGE", "")

# Exam type intake flag (Slice 002, R3)
# Bloqueia APENAS novos uploads de colonoscopia no intake. Default false.
# Casos colonoscopia já criados continuam processáveis: NENHUM worker/
# pipeline/fila consulta esta flag (inspeção obrigatória do slice).
COLONOSCOPY_INTAKE_ENABLED = os.environ.get("COLONOSCOPY_INTAKE_ENABLED", "false").lower() in (
    "true",
    "1",
    "yes",
)

# Flags de procedimentos especializados (Slice 002, R1/D4; rollout no Slice 009)
# Independentes e web-only: bloqueiam APENAS novos uploads/correção/reenvio do
# respectivo tipo. Default false. Nenhum worker/pipeline/fila/médico consulta
# estas flags — caso existente sempre conclui. O rollout ativa Ecoendoscopia
# antes de CPRE, cada uma em passo próprio e com aprovação humana.
ECHOENDOSCOPY_INTAKE_ENABLED = os.environ.get("ECHOENDOSCOPY_INTAKE_ENABLED", "false").lower() in (
    "true",
    "1",
    "yes",
)
CPRE_INTAKE_ENABLED = os.environ.get("CPRE_INTAKE_ENABLED", "false").lower() in (
    "true",
    "1",
    "yes",
)

# Header do proxy/tunnel com IP real do cliente
# Cloudflare Tunnel padrão usa CF-Connecting-IP
TRUSTED_PROXY_HEADER = os.environ.get("TRUSTED_PROXY_HEADER", "HTTP_CF_CONNECTING_IP")

# SSL termina no Cloudflare Tunnel — Django deve confiar no header X-Forwarded-Proto
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")

# Origens confiáveis para CSRF (necessário para HTTPS via tunnel)
# Ex: "https://app.example.com"
CSRF_TRUSTED_ORIGINS = [
    origin.strip() for origin in os.environ.get("CSRF_TRUSTED_ORIGINS", "").split(",") if origin.strip()
]

# Nome do app exibido no cabeçalho, título da página e meta tags
APP_DISPLAY_NAME = os.environ.get("APP_DISPLAY_NAME", "Regulação")

# LLM Configuration
LLM_CLIENT_FACTORY = "apps.pipeline.llm.create_openai_client"
LLM_PROVIDER = os.environ.get("LLM_PROVIDER", "openai").strip().lower()
OPENAI_API_KEY = _environment_or_file("OPENAI_API_KEY", default="")
OPENAI_MODEL = os.environ.get("OPENAI_MODEL", "gpt-4o")
OPENAI_BASE_URL = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1")
GEMINI_API_KEY = _environment_or_file(
    "GEMINI_API_KEY",
    default=os.environ.get("GOOGLE_API_KEY", ""),
)
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")
LLM1_MODEL = os.environ.get("LLM1_MODEL", "")
LLM2_MODEL = os.environ.get("LLM2_MODEL", "")


def _parse_int_env(name: str, default: str) -> int | str:
    """Parse an integer env var, preserving invalid raw strings for prod validation."""
    raw = os.environ.get(name, default).strip()
    try:
        return int(raw)
    except ValueError:
        return raw


GEMINI_SERVICE_TIER = os.environ.get("GEMINI_SERVICE_TIER", "").strip().lower()
GEMINI_THINKING_LEVEL = os.environ.get("GEMINI_THINKING_LEVEL", "").strip().lower()
GEMINI_STANDARD_TIMEOUT_SECONDS: int | str = _parse_int_env("GEMINI_STANDARD_TIMEOUT_SECONDS", "120")
GEMINI_FLEX_TIMEOUT_SECONDS: int | str = _parse_int_env("GEMINI_FLEX_TIMEOUT_SECONDS", "420")
GEMINI_FLEX_SLA_SECONDS: int | str = _parse_int_env("GEMINI_FLEX_SLA_SECONDS", "900")
GEMINI_FLEX_FALLBACK_TO_STANDARD: bool = os.environ.get("GEMINI_FLEX_FALLBACK_TO_STANDARD", "true").strip().lower() in (
    "true",
    "1",
    "yes",
)

Q_CLUSTER_LLM_WORKERS: int | str = _parse_int_env("Q_CLUSTER_LLM_WORKERS", "4")
Q_CLUSTER_LLM_TIMEOUT: int | str = _parse_int_env("Q_CLUSTER_LLM_TIMEOUT", "1080")
Q_CLUSTER_LLM_RETRY: int | str = _parse_int_env("Q_CLUSTER_LLM_RETRY", "1200")

# django-q2 — async task queue
Q_CLUSTER = {
    "name": "ats",
    "workers": 1,
    "timeout": 900,
    "retry": 1200,
    "save_limit": 250,
    "queue_limit": 50,
    "catch_up": False,
    "poll": 1.0,
    "label": "ATS Pipeline Worker",
    "orm": "default",
    "ALT_CLUSTERS": {
        "pdf": {
            "workers": 2,
            "timeout": 180,
            "retry": 300,
            "save_limit": 500,
            "queue_limit": 500,
            "catch_up": False,
            "poll": 1.0,
            "orm": "default",
        },
        "llm": {
            "workers": 1,
            "timeout": 900,
            "retry": 1200,
            "save_limit": 500,
            "queue_limit": 200,
            "catch_up": False,
            "poll": 2.0,
            "orm": "default",
        },
    },
}

# Periodic Summary Configuration
# Comma-separated hours (in SUMMARY_TIMEZONE) when summaries are generated.
# Default: 1, 7, 13, 19 (01:00, 07:00, 13:00, 19:00)
SUMMARY_CUTOFF_HOURS = os.environ.get("SUMMARY_CUTOFF_HOURS", "7,13,19,1")

# Timezone for summary window resolution (defaults to project TIME_ZONE)
SUMMARY_TIMEZONE = os.environ.get("SUMMARY_TIMEZONE", TIME_ZONE)

# Case lock / lease settings
CASE_LOCK_LEASE_SECONDS = 5 * 60
# Per-context lease overrides (seconds). Falls back to CASE_LOCK_LEASE_SECONDS.
CASE_LOCK_LEASE_SECONDS_DOCTOR = 60 * 60
CASE_LOCK_LEASE_SECONDS_LLM: int | str = _parse_int_env("CASE_LOCK_LEASE_SECONDS_LLM", "600")
CASE_LOCK_HEARTBEAT_SECONDS = 60
CASE_LOCK_ACTIVITY_GRACE_SECONDS = 4 * 60

# Notification inbox visibility — retention window for read notifications
# Read notifications older than this window (hours) are hidden from the list
# (never deleted). Unread notifications are always visible. Measured from read_at.
NOTIFICATION_READ_RETENTION_HOURS = 48

# Password reset timeout (seconds, default 24h)
PASSWORD_RESET_TIMEOUT = int(os.environ.get("PASSWORD_RESET_TIMEOUT", "86400"))

# Email configuration (transactional emails for auth flows only)
# See ADR-0002: emails are allowed only for transactional flows (password reset, registration)
EMAIL_BACKEND = os.environ.get("EMAIL_BACKEND", "django.core.mail.backends.smtp.EmailBackend")
EMAIL_HOST = os.environ.get("EMAIL_HOST", "smtp.example.invalid")
EMAIL_PORT = int(os.environ.get("EMAIL_PORT", "587"))
EMAIL_USE_TLS = os.environ.get("EMAIL_USE_TLS", "true").lower() in ("true", "1", "yes")
EMAIL_HOST_USER = os.environ.get("EMAIL_HOST_USER", "")
EMAIL_HOST_PASSWORD = os.environ.get("EMAIL_HOST_PASSWORD", "")
DEFAULT_FROM_EMAIL = os.environ.get("DEFAULT_FROM_EMAIL", "no-reply@app.example.com")

# URLs for password reset emails
PUBLIC_APP_BASE_URL = os.environ.get("PUBLIC_APP_BASE_URL", "https://app.example.com")
INTERNAL_APP_BASE_URL = os.environ.get("INTERNAL_APP_BASE_URL", "http://web:8000")

# Rate limit for password reset (POST only)
# Number of allowed attempts per IP/email per window
PASSWORD_RESET_RATE_LIMIT = int(os.environ.get("PASSWORD_RESET_RATE_LIMIT", "5"))
PASSWORD_RESET_RATE_WINDOW = int(os.environ.get("PASSWORD_RESET_RATE_WINDOW", "3600"))  # seconds (default 1 hour)

# Password validation
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]
