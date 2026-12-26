"""Testes unitários para segredos *_FILE, settings Gemini e validação fail-closed em prod."""

from __future__ import annotations

import importlib
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from django.core.exceptions import ImproperlyConfigured

import config.settings.base as base_settings
from config.settings.db import _environment_or_file as db_environment_or_file
from config.settings.secrets import _environment_or_file

_CONTROLLED_ENV_KEYS = (
    "LLM_PROVIDER",
    "OPENAI_API_KEY",
    "OPENAI_API_KEY_FILE",
    "OPENAI_MODEL",
    "OPENAI_BASE_URL",
    "GEMINI_API_KEY",
    "GEMINI_API_KEY_FILE",
    "GOOGLE_API_KEY",
    "GEMINI_MODEL",
    "LLM1_MODEL",
    "LLM2_MODEL",
    "GEMINI_SERVICE_TIER",
    "GEMINI_THINKING_LEVEL",
    "GEMINI_STANDARD_TIMEOUT_SECONDS",
    "GEMINI_FLEX_TIMEOUT_SECONDS",
    "GEMINI_FLEX_SLA_SECONDS",
    "GEMINI_FLEX_FALLBACK_TO_STANDARD",
    "CASE_LOCK_LEASE_SECONDS_LLM",
    "Q_CLUSTER_LLM_WORKERS",
    "Q_CLUSTER_LLM_TIMEOUT",
    "Q_CLUSTER_LLM_RETRY",
    "DATABASE_URL",
    "DB_PASSWORD",
    "DB_PASSWORD_FILE",
    "DJANGO_SECRET_KEY",
    "ALLOWED_HOSTS",
)


def _valid_q_cluster() -> dict[str, Any]:
    return {
        "name": "ats",
        "timeout": 900,
        "retry": 1200,
        "ALT_CLUSTERS": {
            "pdf": {"timeout": 180, "retry": 300},
            "llm": {"timeout": 900, "retry": 1200},
        },
    }


@contextmanager
def _clean_settings_env(
    monkeypatch: pytest.MonkeyPatch,
    overrides: dict[str, str] | None = None,
) -> Iterator[None]:
    """Isolate os.environ from .env and host env, then restore base settings on exit."""
    with monkeypatch.context() as mp:
        mp.setattr("dotenv.load_dotenv", lambda *args, **kwargs: False)
        for key in _CONTROLLED_ENV_KEYS:
            mp.delenv(key, raising=False)
        if overrides:
            for key, value in overrides.items():
                mp.setenv(key, value)
        try:
            yield
        finally:
            pass
    importlib.reload(base_settings)


class TestSecretsHelper:
    """R1: _environment_or_file em secrets.py, reexport em db.py e precedência *_FILE."""

    def test_environment_or_file_is_reexported_in_db(self) -> None:
        assert db_environment_or_file is _environment_or_file

    def test_file_takes_precedence_over_env_and_strips_newline(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        secret_file = tmp_path / "gemini_key"
        secret_file.write_text("file-secret-value\n", encoding="utf-8")
        monkeypatch.setenv("GEMINI_API_KEY_FILE", str(secret_file))
        monkeypatch.setenv("GEMINI_API_KEY", "env-secret-value")

        assert _environment_or_file("GEMINI_API_KEY") == "file-secret-value"

    def test_missing_file_raises_improperly_configured(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        missing_path = tmp_path / "missing-secret"
        monkeypatch.setenv("GEMINI_API_KEY_FILE", str(missing_path))
        monkeypatch.setenv("GEMINI_API_KEY", "env-secret-do-not-leak")

        with pytest.raises(ImproperlyConfigured) as exc_info:
            _environment_or_file("GEMINI_API_KEY")
        assert "env-secret-do-not-leak" not in str(exc_info.value)

    def test_empty_file_raises_improperly_configured(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        empty_file = tmp_path / "empty-secret"
        empty_file.write_text("   \n", encoding="utf-8")
        monkeypatch.setenv("GEMINI_API_KEY_FILE", str(empty_file))

        with pytest.raises(ImproperlyConfigured):
            _environment_or_file("GEMINI_API_KEY")

    def test_gemini_api_key_precedence_file_over_gemini_over_google(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        secret_file = tmp_path / "gemini_api_key"
        secret_file.write_text("from-file\n", encoding="utf-8")

        with _clean_settings_env(
            monkeypatch,
            {
                "GEMINI_API_KEY_FILE": str(secret_file),
                "GEMINI_API_KEY": "from-gemini-env",
                "GOOGLE_API_KEY": "from-google-env",
            },
        ):
            importlib.reload(base_settings)
            assert base_settings.GEMINI_API_KEY == "from-file"

        with _clean_settings_env(
            monkeypatch,
            {
                "GEMINI_API_KEY": "from-gemini-env",
                "GOOGLE_API_KEY": "from-google-env",
            },
        ):
            importlib.reload(base_settings)
            assert base_settings.GEMINI_API_KEY == "from-gemini-env"

        with _clean_settings_env(
            monkeypatch,
            {
                "GOOGLE_API_KEY": "from-google-env",
            },
        ):
            importlib.reload(base_settings)
            assert base_settings.GEMINI_API_KEY == "from-google-env"

    def test_gemini_api_key_file_empty_fails_closed_on_base_load(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        empty_file = tmp_path / "empty_gemini"
        empty_file.write_text("", encoding="utf-8")

        with _clean_settings_env(
            monkeypatch,
            {
                "GEMINI_API_KEY_FILE": str(empty_file),
                "GEMINI_API_KEY": "should-not-fallback",
            },
        ):
            with pytest.raises(ImproperlyConfigured) as exc_info:
                importlib.reload(base_settings)
            assert "should-not-fallback" not in str(exc_info.value)

    def test_openai_api_key_file_precedence_and_fail_closed(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        secret_file = tmp_path / "openai_key"
        secret_file.write_text("sk-from-file\n", encoding="utf-8")

        with _clean_settings_env(
            monkeypatch,
            {
                "OPENAI_API_KEY_FILE": str(secret_file),
                "OPENAI_API_KEY": "sk-from-env",
            },
        ):
            importlib.reload(base_settings)
            assert base_settings.OPENAI_API_KEY == "sk-from-file"


class TestBaseLlmSettings:
    """R2: variáveis Gemini e defaults em config/settings/base.py."""

    def test_base_llm_defaults_without_env_vars(self, monkeypatch: pytest.MonkeyPatch) -> None:
        with _clean_settings_env(monkeypatch):
            importlib.reload(base_settings)
            assert base_settings.LLM_PROVIDER == "openai"
            assert base_settings.OPENAI_API_KEY == ""
            assert base_settings.GEMINI_API_KEY == ""
            assert base_settings.GEMINI_MODEL == "gemini-2.5-flash"
            assert base_settings.LLM1_MODEL == ""
            assert base_settings.LLM2_MODEL == ""
            assert base_settings.GEMINI_SERVICE_TIER == ""
            assert base_settings.GEMINI_THINKING_LEVEL == ""
            assert base_settings.GEMINI_STANDARD_TIMEOUT_SECONDS == 120
            assert base_settings.GEMINI_FLEX_TIMEOUT_SECONDS == 420
            assert base_settings.GEMINI_FLEX_SLA_SECONDS == 900
            assert base_settings.GEMINI_FLEX_FALLBACK_TO_STANDARD is True
            assert base_settings.CASE_LOCK_LEASE_SECONDS_LLM == 600
            assert base_settings.Q_CLUSTER_LLM_WORKERS == 4
            assert base_settings.Q_CLUSTER_LLM_TIMEOUT == 1080
            assert base_settings.Q_CLUSTER_LLM_RETRY == 1200

    def test_base_llm_reads_gemini_env_overrides(self, monkeypatch: pytest.MonkeyPatch) -> None:
        with _clean_settings_env(
            monkeypatch,
            {
                "LLM_PROVIDER": " GEMINI ",
                "GEMINI_API_KEY": "gm-test-123",
                "GEMINI_MODEL": "gemini-2.5-pro",
                "LLM1_MODEL": "gemini-stage-1",
                "LLM2_MODEL": "gemini-stage-2",
                "GEMINI_SERVICE_TIER": "flex",
                "GEMINI_THINKING_LEVEL": "LOW",
                "GEMINI_STANDARD_TIMEOUT_SECONDS": "90",
                "GEMINI_FLEX_TIMEOUT_SECONDS": "360",
                "GEMINI_FLEX_SLA_SECONDS": "840",
                "GEMINI_FLEX_FALLBACK_TO_STANDARD": "false",
                "CASE_LOCK_LEASE_SECONDS_LLM": "540",
                "Q_CLUSTER_LLM_WORKERS": "6",
                "Q_CLUSTER_LLM_TIMEOUT": "1000",
                "Q_CLUSTER_LLM_RETRY": "1150",
            },
        ):
            importlib.reload(base_settings)
            assert base_settings.LLM_PROVIDER == "gemini"
            assert base_settings.GEMINI_API_KEY == "gm-test-123"
            assert base_settings.GEMINI_MODEL == "gemini-2.5-pro"
            assert base_settings.LLM1_MODEL == "gemini-stage-1"
            assert base_settings.LLM2_MODEL == "gemini-stage-2"
            assert base_settings.GEMINI_SERVICE_TIER == "flex"
            assert base_settings.GEMINI_THINKING_LEVEL == "low"
            assert base_settings.GEMINI_STANDARD_TIMEOUT_SECONDS == 90
            assert base_settings.GEMINI_FLEX_TIMEOUT_SECONDS == 360
            assert base_settings.GEMINI_FLEX_SLA_SECONDS == 840
            assert base_settings.GEMINI_FLEX_FALLBACK_TO_STANDARD is False
            assert base_settings.CASE_LOCK_LEASE_SECONDS_LLM == 540
            assert base_settings.Q_CLUSTER_LLM_WORKERS == 6
            assert base_settings.Q_CLUSTER_LLM_TIMEOUT == 1000
            assert base_settings.Q_CLUSTER_LLM_RETRY == 1150


class TestProdFailClosedValidation:
    """R3: função pura de validação e boot fail-closed de config/settings/prod.py."""

    @staticmethod
    def _load_validate_fn(monkeypatch: pytest.MonkeyPatch) -> Any:
        with _clean_settings_env(monkeypatch):
            importlib.reload(base_settings)
            if "config.settings.prod" in sys.modules:
                prod_mod = importlib.reload(sys.modules["config.settings.prod"])
            else:
                prod_mod = importlib.import_module("config.settings.prod")
            return prod_mod.validate_prod_settings

    @pytest.mark.parametrize("llm_provider", ["openai", "gemini", "OPENAI", " Gemini "])
    @pytest.mark.parametrize("service_tier", ["", "standard", "STANDARD", "flex", "FLEX"])
    @pytest.mark.parametrize("thinking_level", ["", "minimal", "low", "medium", "high", "HIGH"])
    def test_validate_prod_settings_accepts_valid_combinations(
        self,
        monkeypatch: pytest.MonkeyPatch,
        llm_provider: str,
        service_tier: str,
        thinking_level: str,
    ) -> None:
        validate_prod_settings = self._load_validate_fn(monkeypatch)
        validate_prod_settings(
            llm_provider=llm_provider,
            gemini_service_tier=service_tier,
            gemini_thinking_level=thinking_level,
            gemini_standard_timeout_seconds=120,
            gemini_flex_timeout_seconds=420,
            gemini_flex_sla_seconds=900,
            case_lock_lease_seconds_llm=600,
            q_cluster_llm_workers=4,
            q_cluster=_valid_q_cluster(),
        )

    @pytest.mark.parametrize("invalid_provider", ["", "   ", "anthropic", "vertex", None, 123])
    def test_validate_prod_settings_rejects_invalid_provider(
        self,
        monkeypatch: pytest.MonkeyPatch,
        invalid_provider: Any,
    ) -> None:
        validate_prod_settings = self._load_validate_fn(monkeypatch)
        with pytest.raises(ImproperlyConfigured, match="LLM_PROVIDER"):
            validate_prod_settings(
                llm_provider=invalid_provider,
                gemini_service_tier="",
                gemini_thinking_level="",
                gemini_standard_timeout_seconds=120,
                q_cluster=_valid_q_cluster(),
            )

    @pytest.mark.parametrize("invalid_tier", ["batch", "priority", None, 1])
    def test_validate_prod_settings_rejects_invalid_service_tier(
        self,
        monkeypatch: pytest.MonkeyPatch,
        invalid_tier: Any,
    ) -> None:
        validate_prod_settings = self._load_validate_fn(monkeypatch)
        with pytest.raises(ImproperlyConfigured, match="GEMINI_SERVICE_TIER"):
            validate_prod_settings(
                llm_provider="gemini",
                gemini_service_tier=invalid_tier,
                gemini_thinking_level="",
                gemini_standard_timeout_seconds=120,
                q_cluster=_valid_q_cluster(),
            )

    @pytest.mark.parametrize("invalid_level", ["ultra", "none", "off", "disabled", None, 1])
    def test_validate_prod_settings_rejects_invalid_thinking_level(
        self,
        monkeypatch: pytest.MonkeyPatch,
        invalid_level: Any,
    ) -> None:
        validate_prod_settings = self._load_validate_fn(monkeypatch)
        with pytest.raises(ImproperlyConfigured, match="GEMINI_THINKING_LEVEL"):
            validate_prod_settings(
                llm_provider="gemini",
                gemini_service_tier="",
                gemini_thinking_level=invalid_level,
                gemini_standard_timeout_seconds=120,
                q_cluster=_valid_q_cluster(),
            )

    @pytest.mark.parametrize("invalid_int", [0, -1, -120, "120", "abc", 12.5, True, False, None])
    @pytest.mark.parametrize(
        ("param_name", "match_pattern"),
        [
            ("gemini_standard_timeout_seconds", "GEMINI_STANDARD_TIMEOUT_SECONDS"),
            ("gemini_flex_timeout_seconds", "GEMINI_FLEX_TIMEOUT_SECONDS"),
            ("gemini_flex_sla_seconds", "GEMINI_FLEX_SLA_SECONDS"),
            ("case_lock_lease_seconds_llm", "CASE_LOCK_LEASE_SECONDS_LLM"),
            ("q_cluster_llm_workers", "Q_CLUSTER_LLM_WORKERS"),
        ],
    )
    def test_validate_prod_settings_rejects_invalid_positive_ints(
        self,
        monkeypatch: pytest.MonkeyPatch,
        invalid_int: Any,
        param_name: str,
        match_pattern: str,
    ) -> None:
        validate_prod_settings = self._load_validate_fn(monkeypatch)
        kwargs: dict[str, Any] = {
            "llm_provider": "gemini",
            "gemini_service_tier": "flex",
            "gemini_thinking_level": "",
            "gemini_standard_timeout_seconds": 120,
            "gemini_flex_timeout_seconds": 420,
            "gemini_flex_sla_seconds": 900,
            "case_lock_lease_seconds_llm": 600,
            "q_cluster_llm_workers": 4,
            "q_cluster": _valid_q_cluster(),
        }
        kwargs[param_name] = invalid_int
        with pytest.raises(ImproperlyConfigured, match=match_pattern):
            validate_prod_settings(**kwargs)

    @pytest.mark.parametrize("lease", [420, 300, 1])
    def test_validate_prod_settings_rejects_lease_lte_flex_timeout_in_flex_mode(
        self,
        monkeypatch: pytest.MonkeyPatch,
        lease: int,
    ) -> None:
        validate_prod_settings = self._load_validate_fn(monkeypatch)
        with pytest.raises(ImproperlyConfigured, match="CASE_LOCK_LEASE_SECONDS_LLM"):
            validate_prod_settings(
                llm_provider="gemini",
                gemini_service_tier="flex",
                gemini_thinking_level="",
                gemini_standard_timeout_seconds=120,
                gemini_flex_timeout_seconds=420,
                gemini_flex_sla_seconds=900,
                case_lock_lease_seconds_llm=lease,
                q_cluster_llm_workers=4,
                q_cluster=_valid_q_cluster(),
            )

    @pytest.mark.parametrize("service_tier", ["", "standard"])
    def test_validate_prod_settings_allows_lease_lte_flex_timeout_outside_flex_mode(
        self,
        monkeypatch: pytest.MonkeyPatch,
        service_tier: str,
    ) -> None:
        validate_prod_settings = self._load_validate_fn(monkeypatch)
        validate_prod_settings(
            llm_provider="gemini",
            gemini_service_tier=service_tier,
            gemini_thinking_level="",
            gemini_standard_timeout_seconds=120,
            gemini_flex_timeout_seconds=420,
            gemini_flex_sla_seconds=900,
            case_lock_lease_seconds_llm=300,
            q_cluster_llm_workers=4,
            q_cluster=_valid_q_cluster(),
        )

    @pytest.mark.parametrize(
        ("target", "timeout", "retry"),
        [
            ("base", 900, 900),
            ("base", 900, 600),
            ("pdf", 180, 180),
            ("pdf", 180, 100),
            ("llm", 900, 900),
            ("llm", 900, 899),
        ],
    )
    def test_validate_prod_settings_rejects_retry_lte_timeout(
        self,
        monkeypatch: pytest.MonkeyPatch,
        target: str,
        timeout: int,
        retry: int,
    ) -> None:
        validate_prod_settings = self._load_validate_fn(monkeypatch)
        q_cluster = _valid_q_cluster()
        if target == "base":
            q_cluster["timeout"] = timeout
            q_cluster["retry"] = retry
        else:
            q_cluster["ALT_CLUSTERS"][target]["timeout"] = timeout
            q_cluster["ALT_CLUSTERS"][target]["retry"] = retry

        with pytest.raises(ImproperlyConfigured, match="Q_CLUSTER"):
            validate_prod_settings(
                llm_provider="openai",
                gemini_service_tier="",
                gemini_thinking_level="",
                gemini_standard_timeout_seconds=120,
                q_cluster=q_cluster,
            )

    def test_prod_reload_with_build_time_defaults_succeeds(self, monkeypatch: pytest.MonkeyPatch) -> None:
        with _clean_settings_env(monkeypatch):
            importlib.reload(base_settings)
            if "config.settings.prod" in sys.modules:
                prod_settings = importlib.reload(sys.modules["config.settings.prod"])
            else:
                prod_settings = importlib.import_module("config.settings.prod")
            assert prod_settings.LLM_PROVIDER == "openai"
            assert prod_settings.DATABASES == {"default": {}}
            llm_cluster = prod_settings.Q_CLUSTER["ALT_CLUSTERS"]["llm"]
            assert llm_cluster["workers"] == 4
            assert llm_cluster["timeout"] == 1080
            assert llm_cluster["retry"] == 1200

    def test_prod_reload_with_valid_flex_env_succeeds(self, monkeypatch: pytest.MonkeyPatch) -> None:
        with _clean_settings_env(
            monkeypatch,
            {
                "LLM_PROVIDER": "gemini",
                "GEMINI_SERVICE_TIER": "flex",
                "GEMINI_FLEX_TIMEOUT_SECONDS": "420",
                "GEMINI_FLEX_SLA_SECONDS": "900",
                "CASE_LOCK_LEASE_SECONDS_LLM": "600",
                "Q_CLUSTER_LLM_WORKERS": "5",
                "Q_CLUSTER_LLM_TIMEOUT": "1100",
                "Q_CLUSTER_LLM_RETRY": "1250",
            },
        ):
            importlib.reload(base_settings)
            if "config.settings.prod" in sys.modules:
                prod_settings = importlib.reload(sys.modules["config.settings.prod"])
            else:
                prod_settings = importlib.import_module("config.settings.prod")
            assert prod_settings.GEMINI_SERVICE_TIER == "flex"
            llm_cluster = prod_settings.Q_CLUSTER["ALT_CLUSTERS"]["llm"]
            assert llm_cluster["workers"] == 5
            assert llm_cluster["timeout"] == 1100
            assert llm_cluster["retry"] == 1250

    @pytest.mark.parametrize(
        "env_overrides",
        [
            {"LLM_PROVIDER": "anthropic"},
            {"LLM_PROVIDER": ""},
            {"GEMINI_SERVICE_TIER": "batch"},
            {"GEMINI_SERVICE_TIER": "flex", "CASE_LOCK_LEASE_SECONDS_LLM": "420"},
            {"GEMINI_SERVICE_TIER": "flex", "CASE_LOCK_LEASE_SECONDS_LLM": "300"},
            {"GEMINI_THINKING_LEVEL": "ultra"},
            {"GEMINI_STANDARD_TIMEOUT_SECONDS": "0"},
            {"GEMINI_STANDARD_TIMEOUT_SECONDS": "-10"},
            {"GEMINI_STANDARD_TIMEOUT_SECONDS": "not-an-int"},
            {"GEMINI_STANDARD_TIMEOUT_SECONDS": "12.5"},
            {"GEMINI_FLEX_TIMEOUT_SECONDS": "0"},
            {"GEMINI_FLEX_TIMEOUT_SECONDS": "abc"},
            {"GEMINI_FLEX_SLA_SECONDS": "0"},
            {"GEMINI_FLEX_SLA_SECONDS": "abc"},
            {"CASE_LOCK_LEASE_SECONDS_LLM": "0"},
            {"CASE_LOCK_LEASE_SECONDS_LLM": "abc"},
            {"Q_CLUSTER_LLM_WORKERS": "0"},
            {"Q_CLUSTER_LLM_WORKERS": "abc"},
            {"Q_CLUSTER_LLM_TIMEOUT": "0"},
            {"Q_CLUSTER_LLM_TIMEOUT": "abc"},
            {"Q_CLUSTER_LLM_RETRY": "1080"},
            {"Q_CLUSTER_LLM_RETRY": "900"},
            {"Q_CLUSTER_LLM_RETRY": "abc"},
        ],
    )
    def test_prod_reload_fails_closed_for_invalid_env_settings(
        self,
        monkeypatch: pytest.MonkeyPatch,
        env_overrides: dict[str, str],
    ) -> None:
        with _clean_settings_env(monkeypatch, env_overrides):
            importlib.reload(base_settings)
            with pytest.raises(ImproperlyConfigured):
                if "config.settings.prod" in sys.modules:
                    importlib.reload(sys.modules["config.settings.prod"])
                else:
                    importlib.import_module("config.settings.prod")
