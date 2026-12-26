"""Production settings for ATS Web.

Usage (Docker):
    Settings are selected via DJANGO_SETTINGS_MODULE env var.
    No manual flags needed — the Docker image defaults to this module.
"""

import os
from collections.abc import Mapping
from typing import Any

from django.core.exceptions import ImproperlyConfigured

from config.settings.db import get_db_config

from .base import *  # noqa: F401,F403

DEBUG = False
_build_secret = "build-time-secret-not-for-use"
SECRET_KEY = os.environ.get("DJANGO_SECRET_KEY", _build_secret) or _build_secret
ALLOWED_HOSTS = os.environ.get("ALLOWED_HOSTS", "").split(",")

DATABASES = {"default": get_db_config(conn_max_age=600, conn_health_checks=True)}

# Security
CSRF_COOKIE_SECURE = True
SESSION_COOKIE_SECURE = True
SECURE_BROWSER_XSS_FILTER = True
SECURE_CONTENT_TYPE_NOSNIFF = True
SECURE_SSL_REDIRECT = False  # SSL terminates at Cloudflare Tunnel
X_FRAME_OPTIONS = "DENY"

# Storage
# - default: usado por FileField/ImageField para uploads em MEDIA_ROOT.
# - staticfiles: usado pelo WhiteNoise para servir arquivos estáticos coletados.
STORAGES = {
    "default": {
        "BACKEND": "django.core.files.storage.FileSystemStorage",
    },
    "staticfiles": {
        "BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage",
    },
}

# django-q2 production
Q_CLUSTER = {
    "name": "ats",
    "workers": 2,
    "timeout": 900,
    "retry": 1200,
    "save_limit": 500,
    "queue_limit": 100,
    "catch_up": False,
    "poll": 2.0,
    "label": "ATS Pipeline Worker",
    "orm": "default",
    "ALT_CLUSTERS": {
        "pdf": {
            # PDF extraction is CPU/IO bound (PyMuPDF). 6 workers gives headroom for
            # batch uploads where the NIR feeds several files at once without saturating
            # a typical server. Calibrate against the number of CPU cores.
            "workers": 6,
            "timeout": 180,
            "retry": 300,
            "save_limit": 500,
            "queue_limit": 500,
            "catch_up": False,
            "poll": 1.0,
            "orm": "default",
        },
        "llm": {
            # LLM pipeline is I/O bound (waits on LLM API). Extra workers maximize
            # throughput during batch feeding since each is mostly waiting on the API.
            "workers": Q_CLUSTER_LLM_WORKERS,  # noqa: F405
            "timeout": Q_CLUSTER_LLM_TIMEOUT,  # noqa: F405
            "retry": Q_CLUSTER_LLM_RETRY,  # noqa: F405
            "save_limit": 500,
            "queue_limit": 200,
            "catch_up": False,
            "poll": 2.0,
            "orm": "default",
        },
    },
}

_VALID_LLM_PROVIDERS = frozenset({"openai", "gemini"})
_VALID_GEMINI_SERVICE_TIERS = frozenset({"", "standard", "flex"})
_VALID_GEMINI_THINKING_LEVELS = frozenset({"", "minimal", "low", "medium", "high"})


def _validate_positive_int(name: str, value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ImproperlyConfigured(f"{name} deve ser um inteiro positivo (> 0).")
    return value


def _validate_q_cluster_timings(cluster_name: str, cluster_config: Mapping[str, Any]) -> None:
    timeout = cluster_config.get("timeout")
    retry = cluster_config.get("retry")
    if (
        isinstance(timeout, bool)
        or isinstance(retry, bool)
        or not isinstance(timeout, (int, float))
        or not isinstance(retry, (int, float))
        or timeout <= 0
        or retry <= 0
        or retry <= timeout
    ):
        raise ImproperlyConfigured(
            f"Q_CLUSTER '{cluster_name}' exige timeout > 0 e retry > timeout (timeout={timeout!r}, retry={retry!r})."
        )


def validate_prod_settings(
    *,
    llm_provider: object,
    gemini_service_tier: object,
    gemini_thinking_level: object,
    gemini_standard_timeout_seconds: object,
    q_cluster: Mapping[str, Any],
    gemini_flex_timeout_seconds: object = 420,
    gemini_flex_sla_seconds: object = 900,
    case_lock_lease_seconds_llm: object = 600,
    q_cluster_llm_workers: object = 4,
) -> None:
    """Validate production LLM and queue settings fail-closed."""
    normalized_provider = llm_provider.strip().lower() if isinstance(llm_provider, str) else None
    if normalized_provider not in _VALID_LLM_PROVIDERS:
        raise ImproperlyConfigured(
            f"LLM_PROVIDER inválido: {llm_provider!r}. Valores aceitos: {sorted(_VALID_LLM_PROVIDERS)}."
        )

    normalized_tier = gemini_service_tier.strip().lower() if isinstance(gemini_service_tier, str) else None
    if normalized_tier not in _VALID_GEMINI_SERVICE_TIERS:
        raise ImproperlyConfigured(
            f"GEMINI_SERVICE_TIER inválido: {gemini_service_tier!r}. "
            f"Valores aceitos: {sorted(_VALID_GEMINI_SERVICE_TIERS)}."
        )

    normalized_thinking = gemini_thinking_level.strip().lower() if isinstance(gemini_thinking_level, str) else None
    if normalized_thinking not in _VALID_GEMINI_THINKING_LEVELS:
        raise ImproperlyConfigured(
            f"GEMINI_THINKING_LEVEL inválido: {gemini_thinking_level!r}. "
            f"Valores aceitos: {sorted(_VALID_GEMINI_THINKING_LEVELS)}."
        )

    _validate_positive_int("GEMINI_STANDARD_TIMEOUT_SECONDS", gemini_standard_timeout_seconds)
    flex_timeout = _validate_positive_int("GEMINI_FLEX_TIMEOUT_SECONDS", gemini_flex_timeout_seconds)
    _validate_positive_int("GEMINI_FLEX_SLA_SECONDS", gemini_flex_sla_seconds)
    lease_llm = _validate_positive_int("CASE_LOCK_LEASE_SECONDS_LLM", case_lock_lease_seconds_llm)
    _validate_positive_int("Q_CLUSTER_LLM_WORKERS", q_cluster_llm_workers)

    if normalized_tier == "flex" and lease_llm <= flex_timeout:
        raise ImproperlyConfigured(
            "CASE_LOCK_LEASE_SECONDS_LLM deve ser maior que GEMINI_FLEX_TIMEOUT_SECONDS "
            f"em modo flex (lease={lease_llm}, flex_timeout={flex_timeout})."
        )

    _validate_q_cluster_timings("default", q_cluster)
    alt_clusters = q_cluster.get("ALT_CLUSTERS", {})
    if not isinstance(alt_clusters, Mapping):
        raise ImproperlyConfigured("Q_CLUSTER['ALT_CLUSTERS'] deve ser um mapeamento válido.")
    for cluster_name, cluster_config in alt_clusters.items():
        if not isinstance(cluster_config, Mapping):
            raise ImproperlyConfigured(f"Q_CLUSTER['ALT_CLUSTERS'][{cluster_name!r}] deve ser um mapeamento válido.")
        _validate_q_cluster_timings(str(cluster_name), cluster_config)


validate_prod_settings(
    llm_provider=LLM_PROVIDER,  # noqa: F405
    gemini_service_tier=GEMINI_SERVICE_TIER,  # noqa: F405
    gemini_thinking_level=GEMINI_THINKING_LEVEL,  # noqa: F405
    gemini_standard_timeout_seconds=GEMINI_STANDARD_TIMEOUT_SECONDS,  # noqa: F405
    q_cluster=Q_CLUSTER,
    gemini_flex_timeout_seconds=GEMINI_FLEX_TIMEOUT_SECONDS,  # noqa: F405
    gemini_flex_sla_seconds=GEMINI_FLEX_SLA_SECONDS,  # noqa: F405
    case_lock_lease_seconds_llm=CASE_LOCK_LEASE_SECONDS_LLM,  # noqa: F405
    q_cluster_llm_workers=Q_CLUSTER_LLM_WORKERS,  # noqa: F405
)
