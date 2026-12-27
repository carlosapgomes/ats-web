"""Offline tests for manage.py llm_check management command."""

from __future__ import annotations

from io import StringIO
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from apps.pipeline.llm import GoogleGenAIClient, LlmError, OpenAiLlmClient


class TestLlmCheckConfigOnly:
    """R4: --config-only validates provider, stage models, and key without HTTP calls."""

    def test_config_only_valid_gemini_without_http_and_without_leaking_key(self, settings: Any) -> None:
        settings.LLM_PROVIDER = "gemini"
        settings.GEMINI_API_KEY = "gm-super-secret-token-123"
        settings.GEMINI_MODEL = "gemini-2.5-flash"
        settings.LLM1_MODEL = "gemini-2.5-pro"
        settings.LLM2_MODEL = ""
        settings.GEMINI_SERVICE_TIER = "standard"
        settings.GEMINI_THINKING_LEVEL = "low"
        settings.GEMINI_STANDARD_TIMEOUT_SECONDS = 120

        out = StringIO()
        err = StringIO()
        with patch("google.genai.Client") as mock_genai_cls:
            call_command("llm_check", "--config-only", stdout=out, stderr=err)

        mock_genai_cls.assert_not_called()
        stdout_text = out.getvalue()
        stderr_text = err.getvalue()
        assert "gemini" in stdout_text
        assert "gemini-2.5-pro" in stdout_text
        assert "gemini-2.5-flash" in stdout_text
        assert "standard" in stdout_text
        assert "low" in stdout_text
        assert "gm-super-secret-token-123" not in stdout_text
        assert "gm-super-secret-token-123" not in stderr_text

    def test_config_only_valid_openai_without_http(self, settings: Any) -> None:
        settings.LLM_PROVIDER = "openai"
        settings.OPENAI_API_KEY = "sk-super-secret-openai-999"
        settings.OPENAI_MODEL = "gpt-4o"
        settings.LLM1_MODEL = ""
        settings.LLM2_MODEL = "gpt-4o-mini"

        out = StringIO()
        err = StringIO()
        with patch("openai.OpenAI") as mock_openai_cls:
            call_command("llm_check", "--config-only", stdout=out, stderr=err)

        mock_openai_cls.assert_not_called()
        stdout_text = out.getvalue()
        assert "openai" in stdout_text
        assert "gpt-4o" in stdout_text
        assert "gpt-4o-mini" in stdout_text
        assert "sk-super-secret-openai-999" not in stdout_text
        assert "sk-super-secret-openai-999" not in err.getvalue()

    def test_config_only_fails_when_gemini_key_missing(self, settings: Any) -> None:
        settings.LLM_PROVIDER = "gemini"
        settings.GEMINI_API_KEY = ""
        settings.GOOGLE_API_KEY = ""
        settings.GEMINI_MODEL = "gemini-2.5-flash"

        with pytest.raises(CommandError, match="API key"):
            call_command("llm_check", "--config-only", stdout=StringIO(), stderr=StringIO())

    def test_config_only_fails_when_openai_key_missing(self, settings: Any) -> None:
        settings.LLM_PROVIDER = "openai"
        settings.OPENAI_API_KEY = ""
        settings.OPENAI_MODEL = "gpt-4o"

        with pytest.raises(CommandError, match="API key"):
            call_command("llm_check", "--config-only", stdout=StringIO(), stderr=StringIO())

    def test_config_only_fails_on_invalid_provider(self, settings: Any) -> None:
        settings.LLM_PROVIDER = "anthropic"

        with pytest.raises(CommandError, match="LLM_PROVIDER"):
            call_command("llm_check", "--config-only", stdout=StringIO(), stderr=StringIO())

    def test_config_only_fails_on_invalid_gemini_options(self, settings: Any) -> None:
        settings.LLM_PROVIDER = "gemini"
        settings.GEMINI_API_KEY = "gm-key"
        settings.GEMINI_MODEL = "gemini-2.5-flash"
        settings.GEMINI_SERVICE_TIER = "batch"
        settings.GEMINI_THINKING_LEVEL = "low"
        settings.GEMINI_STANDARD_TIMEOUT_SECONDS = 120

        with pytest.raises(CommandError, match="GEMINI_SERVICE_TIER"):
            call_command("llm_check", "--config-only", stdout=StringIO(), stderr=StringIO())

    def test_config_only_accepts_gemini_flex_tier(self, settings: Any) -> None:
        settings.LLM_PROVIDER = "gemini"
        settings.GEMINI_API_KEY = "gm-key"
        settings.GEMINI_MODEL = "gemini-2.5-flash"
        settings.GEMINI_SERVICE_TIER = "flex"
        settings.GEMINI_THINKING_LEVEL = "low"
        settings.GEMINI_STANDARD_TIMEOUT_SECONDS = 120
        settings.GEMINI_FLEX_TIMEOUT_SECONDS = 420

        out = StringIO()
        call_command("llm_check", "--config-only", stdout=out, stderr=StringIO())
        output = out.getvalue()
        assert "service_tier=flex" in output

    @pytest.mark.parametrize("bad_timeout", [0, -10, False, "420"])
    def test_config_only_fails_on_invalid_flex_timeout(self, settings: Any, bad_timeout: Any) -> None:
        settings.LLM_PROVIDER = "gemini"
        settings.GEMINI_API_KEY = "gm-key"
        settings.GEMINI_MODEL = "gemini-2.5-flash"
        settings.GEMINI_SERVICE_TIER = "flex"
        settings.GEMINI_THINKING_LEVEL = "low"
        settings.GEMINI_STANDARD_TIMEOUT_SECONDS = 120
        settings.GEMINI_FLEX_TIMEOUT_SECONDS = bad_timeout

        with pytest.raises(CommandError, match="GEMINI_FLEX_TIMEOUT_SECONDS"):
            call_command("llm_check", "--config-only", stdout=StringIO(), stderr=StringIO())


class TestLlmCheckProbeExecution:
    """R4: default mode probes llm1/llm2 via injectable client and reports latency without secrets."""

    def test_default_mode_probes_both_stages_and_reports_metadata_and_latency(self, settings: Any) -> None:
        settings.LLM_PROVIDER = "gemini"
        settings.GEMINI_API_KEY = "gm-secret-probe-456"
        settings.GEMINI_MODEL = "gemini-2.5-flash"
        settings.LLM1_MODEL = "gemini-2.5-pro"
        settings.LLM2_MODEL = ""
        settings.GEMINI_SERVICE_TIER = "standard"
        settings.GEMINI_THINKING_LEVEL = "low"
        settings.GEMINI_STANDARD_TIMEOUT_SECONDS = 120

        sdk1 = MagicMock()
        sdk1.models.generate_content.return_value = MagicMock(text='{"ok": true}')
        sdk2 = MagicMock()
        sdk2.models.generate_content.return_value = MagicMock(text='{"ok": true}')

        c1 = GoogleGenAIClient(sdk1, "gemini-2.5-pro", service_tier="standard", thinking_level="low")
        c2 = GoogleGenAIClient(sdk2, "gemini-2.5-flash", service_tier="standard", thinking_level="low")

        out = StringIO()
        err = StringIO()
        with (
            patch("apps.pipeline.llm.create_llm1_v4_client", return_value=c1),
            patch("apps.pipeline.llm.create_llm2_v4_client", return_value=c2),
        ):
            call_command("llm_check", stdout=out, stderr=err)

        sdk1.models.generate_content.assert_called_once()
        sdk2.models.generate_content.assert_called_once()

        stdout_text = out.getvalue()
        stderr_text = err.getvalue()
        assert "llm1" in stdout_text
        assert "llm2" in stdout_text
        assert "gemini" in stdout_text
        assert "gemini-2.5-pro" in stdout_text
        assert "gemini-2.5-flash" in stdout_text
        assert "standard" in stdout_text
        assert "low" in stdout_text
        assert "latency_ms=" in stdout_text
        assert "gm-secret-probe-456" not in stdout_text
        assert "gm-secret-probe-456" not in stderr_text

    def test_default_mode_raises_command_error_on_probe_failure_without_leaking_key(self, settings: Any) -> None:
        settings.LLM_PROVIDER = "openai"
        settings.OPENAI_API_KEY = "sk-secret-do-not-leak"
        settings.OPENAI_MODEL = "gpt-4o"
        settings.LLM1_MODEL = ""
        settings.LLM2_MODEL = ""

        failing_sdk = MagicMock()
        failing_sdk.chat.completions.create.side_effect = LlmError(
            "OpenAI request failed (kind=auth, status=401)",
            kind="auth",
            transient=False,
            status_code=401,
        )
        c1 = OpenAiLlmClient(failing_sdk, "gpt-4o", "llm1_response", {})

        out = StringIO()
        err = StringIO()
        with (
            patch("apps.pipeline.llm.create_llm1_v4_client", return_value=c1),
            patch("apps.pipeline.llm.create_llm2_v4_client", return_value=c1),
            pytest.raises(CommandError) as exc_info,
        ):
            call_command("llm_check", stdout=out, stderr=err)

        assert "llm1" in str(exc_info.value)
        assert "sk-secret-do-not-leak" not in str(exc_info.value)
        assert "sk-secret-do-not-leak" not in out.getvalue()
        assert "sk-secret-do-not-leak" not in err.getvalue()

    def test_default_mode_scrubs_unexpected_exception_message_with_secret(self, settings: Any) -> None:
        settings.LLM_PROVIDER = "gemini"
        settings.GEMINI_API_KEY = "gm-raw-secret-777"
        settings.GEMINI_MODEL = "gemini-2.5-flash"
        settings.LLM1_MODEL = ""
        settings.LLM2_MODEL = ""
        settings.GEMINI_SERVICE_TIER = ""
        settings.GEMINI_THINKING_LEVEL = ""
        settings.GEMINI_STANDARD_TIMEOUT_SECONDS = 120

        bad_client = MagicMock()
        bad_client.provider = "gemini"
        bad_client.model = "gemini-2.5-flash"
        bad_client.service_tier = ""
        bad_client.complete.side_effect = RuntimeError("unexpected failure with gm-raw-secret-777")

        out = StringIO()
        err = StringIO()
        with (
            patch("apps.pipeline.llm.create_llm1_v4_client", return_value=bad_client),
            patch("apps.pipeline.llm.create_llm2_v4_client", return_value=bad_client),
            pytest.raises(CommandError) as exc_info,
        ):
            call_command("llm_check", stdout=out, stderr=err)

        assert "llm1" in str(exc_info.value)
        assert "gm-raw-secret-777" not in str(exc_info.value)
        assert "gm-raw-secret-777" not in out.getvalue()
        assert "gm-raw-secret-777" not in err.getvalue()

    def test_default_mode_supports_injected_client_factory_and_rejects_empty_response(self, settings: Any) -> None:
        from apps.pipeline.llm import StaticLlmClient
        from apps.pipeline.management.commands.llm_check import Command

        settings.LLM_PROVIDER = "gemini"
        settings.GEMINI_API_KEY = "gm-secret-injected"
        settings.GEMINI_MODEL = "gemini-2.5-flash"
        settings.LLM1_MODEL = ""
        settings.LLM2_MODEL = ""
        settings.GEMINI_SERVICE_TIER = ""
        settings.GEMINI_THINKING_LEVEL = ""
        settings.GEMINI_STANDARD_TIMEOUT_SECONDS = 120

        out = StringIO()
        call_command(
            Command(client_factory=lambda _stage: StaticLlmClient('{"ok": true}')),
            stdout=out,
        )
        assert "llm1: status=ok" in out.getvalue()
        assert "llm2: status=ok" in out.getvalue()
        assert "gm-secret-injected" not in out.getvalue()

        with pytest.raises(CommandError, match="empty_response"):
            call_command(
                Command(client_factory=lambda _stage: StaticLlmClient("   ")),
                stdout=StringIO(),
            )
