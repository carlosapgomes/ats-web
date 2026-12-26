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

    def test_base_llm_reads_gemini_env_overrides(self, monkeypatch: pytest.MonkeyPatch) -> None:
        with _clean_settings_env(
            monkeypatch,
            {
                "LLM_PROVIDER": " GEMINI ",
                "GEMINI_API_KEY": "gm-test-123",
                "GEMINI_MODEL": "gemini-2.5-pro",
                "LLM1_MODEL": "gemini-stage-1",
                "LLM2_MODEL": "gemini-stage-2",
                "GEMINI_SERVICE_TIER": "standard",
                "GEMINI_THINKING_LEVEL": "LOW",
                "GEMINI_STANDARD_TIMEOUT_SECONDS": "90",
            },
        ):
            importlib.reload(base_settings)
            assert base_settings.LLM_PROVIDER == "gemini"
            assert base_settings.GEMINI_API_KEY == "gm-test-123"
            assert base_settings.GEMINI_MODEL == "gemini-2.5-pro"
            assert base_settings.LLM1_MODEL == "gemini-stage-1"
            assert base_settings.LLM2_MODEL == "gemini-stage-2"
            assert base_settings.GEMINI_SERVICE_TIER == "standard"
            assert base_settings.GEMINI_THINKING_LEVEL == "low"
            assert base_settings.GEMINI_STANDARD_TIMEOUT_SECONDS == 90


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
    @pytest.mark.parametrize("service_tier", ["", "standard", "STANDARD"])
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

    @pytest.mark.parametrize("invalid_tier", ["flex", "FLEX", "batch", "priority", None, 1])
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

    @pytest.mark.parametrize("invalid_timeout", [0, -1, -120, "120", "abc", 12.5, True, False, None])
    def test_validate_prod_settings_rejects_invalid_timeout(
        self,
        monkeypatch: pytest.MonkeyPatch,
        invalid_timeout: Any,
    ) -> None:
        validate_prod_settings = self._load_validate_fn(monkeypatch)
        with pytest.raises(ImproperlyConfigured, match="GEMINI_STANDARD_TIMEOUT_SECONDS"):
            validate_prod_settings(
                llm_provider="gemini",
                gemini_service_tier="",
                gemini_thinking_level="",
                gemini_standard_timeout_seconds=invalid_timeout,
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

    @pytest.mark.parametrize(
        "env_overrides",
        [
            {"LLM_PROVIDER": "anthropic"},
            {"LLM_PROVIDER": ""},
            {"GEMINI_SERVICE_TIER": "flex"},
            {"GEMINI_THINKING_LEVEL": "ultra"},
            {"GEMINI_STANDARD_TIMEOUT_SECONDS": "0"},
            {"GEMINI_STANDARD_TIMEOUT_SECONDS": "-10"},
            {"GEMINI_STANDARD_TIMEOUT_SECONDS": "not-an-int"},
            {"GEMINI_STANDARD_TIMEOUT_SECONDS": "12.5"},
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
