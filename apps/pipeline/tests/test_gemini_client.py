"""Offline tests for GoogleGenAIClient, LlmError, Gemini schema normalization, and import guard."""

from __future__ import annotations

import ast
import copy
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import httpx
import httpx2
import pytest
from django.conf import settings as django_settings
from google import genai
from google.genai import errors as genai_errors
from google.genai import types as genai_types

from apps.pipeline.llm import (
    GoogleGenAIClient,
    LlmClient,
    LlmError,
    OpenAiLlmClient,
    _normalize_gemini_json_schema,
    create_gemini_client,
    create_llm1_v4_client,
    create_llm2_v4_client,
    map_google_genai_error,
    resolve_llm_provider,
    resolve_stage_model,
)
from apps.pipeline.schemas.llm1_v4 import Llm1ResponseV4
from apps.pipeline.schemas.llm2_v4 import Llm2ResponseV4

_FORBIDDEN_GEMINI_SCHEMA_KEYS = frozenset(
    {"pattern", "minLength", "maxLength", "minItems", "maxItems", "oneOf", "discriminator"}
)


def _walk_schema_keys(node: Any) -> set[str]:
    keys: set[str] = set()
    if isinstance(node, dict):
        for k, v in node.items():
            keys.add(str(k))
            keys.update(_walk_schema_keys(v))
    elif isinstance(node, list):
        for item in node:
            keys.update(_walk_schema_keys(item))
    return keys


def _find_object_nodes(node: Any) -> list[dict[str, Any]]:
    nodes: list[dict[str, Any]] = []
    if isinstance(node, dict):
        if node.get("type") == "object" and isinstance(node.get("properties"), dict):
            nodes.append(node)
        for v in node.values():
            nodes.extend(_find_object_nodes(v))
    elif isinstance(node, list):
        for item in node:
            nodes.extend(_find_object_nodes(item))
    return nodes


class TestProviderAndModelResolution:
    """R2: resolve_llm_provider, resolve_stage_model, and unified v4 factories."""

    def test_resolve_llm_provider_defaults_to_openai(self, settings: Any) -> None:
        if hasattr(settings, "LLM_PROVIDER"):
            delattr(settings, "LLM_PROVIDER")
        assert resolve_llm_provider() == "openai"

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("", "openai"),
            ("   ", "openai"),
            ("openai", "openai"),
            (" OpenAI ", "openai"),
            ("gemini", "gemini"),
            (" GEMINI ", "gemini"),
        ],
    )
    def test_resolve_llm_provider_normalizes_valid_values(self, settings: Any, raw: str, expected: str) -> None:
        settings.LLM_PROVIDER = raw
        assert resolve_llm_provider() == expected

    def test_resolve_llm_provider_rejects_unknown_value(self, settings: Any) -> None:
        settings.LLM_PROVIDER = "anthropic"
        with pytest.raises(ValueError, match="LLM_PROVIDER"):
            resolve_llm_provider()

    def test_resolve_stage_model_precedence_for_gemini(self, settings: Any) -> None:
        settings.LLM_PROVIDER = "gemini"
        settings.GEMINI_MODEL = "gemini-2.5-flash"
        settings.LLM1_MODEL = "gemini-2.5-pro"
        settings.LLM2_MODEL = ""

        assert resolve_stage_model("llm1") == "gemini-2.5-pro"
        assert resolve_stage_model("llm2") == "gemini-2.5-flash"

    def test_resolve_stage_model_precedence_for_openai(self, settings: Any) -> None:
        settings.LLM_PROVIDER = "openai"
        settings.OPENAI_MODEL = "gpt-4o"
        settings.LLM1_MODEL = ""
        settings.LLM2_MODEL = "gpt-4o-mini"

        assert resolve_stage_model("llm1") == "gpt-4o"
        assert resolve_stage_model("llm2") == "gpt-4o-mini"

    def test_unified_factories_route_to_openai_by_default(self, settings: Any) -> None:
        settings.LLM_PROVIDER = "openai"
        settings.OPENAI_API_KEY = "sk-test"
        settings.OPENAI_MODEL = "gpt-4o"

        with patch("openai.OpenAI"):
            c1 = create_llm1_v4_client()
            c2 = create_llm2_v4_client()

        assert isinstance(c1, OpenAiLlmClient)
        assert isinstance(c2, OpenAiLlmClient)
        assert c1.provider == "openai"
        assert c2.provider == "openai"

    def test_unified_factories_route_to_gemini_and_expose_metadata(self, settings: Any) -> None:
        settings.LLM_PROVIDER = "gemini"
        settings.GEMINI_API_KEY = "gm-test-key"
        settings.GEMINI_MODEL = "gemini-2.5-flash"
        settings.LLM1_MODEL = "gemini-2.5-pro"
        settings.LLM2_MODEL = ""
        settings.GEMINI_SERVICE_TIER = "standard"

        with patch("google.genai.Client"):
            c1 = create_llm1_v4_client()
            c2 = create_llm2_v4_client()

        assert isinstance(c1, GoogleGenAIClient)
        assert isinstance(c2, GoogleGenAIClient)
        assert isinstance(c1, LlmClient)
        assert c1.provider == "gemini"
        assert c1.model == "gemini-2.5-pro"
        assert c1.service_tier == "standard"
        assert c2.provider == "gemini"
        assert c2.model == "gemini-2.5-flash"
        assert c2.service_tier == "standard"

    def test_orchestrator_uses_unified_factories_when_no_client_injected(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import uuid

        from apps.cases.models import Case
        from apps.pipeline import orchestrator

        fake_llm1 = MagicMock(spec=LlmClient)
        fake_llm2 = MagicMock(spec=LlmClient)
        calls: list[str] = []

        def _f1() -> LlmClient:
            calls.append("llm1")
            return fake_llm1

        def _f2() -> LlmClient:
            calls.append("llm2")
            return fake_llm2

        captured: dict[str, Any] = {}

        def _fake_run_v4(**kwargs: Any) -> None:
            captured.update(kwargs)

        monkeypatch.setattr("apps.pipeline.llm.create_llm1_v4_client", _f1)
        monkeypatch.setattr("apps.pipeline.llm.create_llm2_v4_client", _f2)
        monkeypatch.setattr(Case.objects, "get", lambda **_: MagicMock())
        monkeypatch.setattr(orchestrator, "_run_v4_pipeline", _fake_run_v4)

        orchestrator.run_pipeline(uuid.uuid4())

        assert calls == ["llm1", "llm2"]
        assert captured["client_llm1"] is fake_llm1
        assert captured["client_llm2"] is fake_llm2


class TestNormalizeGeminiJsonSchema:
    """R3: Gemini JSON Schema normalizer preserves Pydantic contracts and drops state-exploding keys."""

    @pytest.mark.parametrize("model_cls", [Llm1ResponseV4, Llm2ResponseV4])
    def test_removes_forbidden_keys_and_preserves_bounds_and_additional_properties(self, model_cls: Any) -> None:
        raw_schema = model_cls.model_json_schema()
        raw_snapshot = copy.deepcopy(raw_schema)

        normalized = _normalize_gemini_json_schema(raw_schema)

        # Original dict is never mutated
        assert raw_schema == raw_snapshot

        found_keys = _walk_schema_keys(normalized)
        assert not (found_keys & _FORBIDDEN_GEMINI_SCHEMA_KEYS)
        assert "additionalProperties" in found_keys

        for obj in _find_object_nodes(normalized):
            assert obj.get("additionalProperties") is False
            assert set(obj["required"]) == set(obj["properties"].keys())

    def test_preserves_numeric_minimum_and_maximum(self) -> None:
        raw_schema = Llm1ResponseV4.model_json_schema()
        raw_keys = _walk_schema_keys(raw_schema)
        normalized = _normalize_gemini_json_schema(raw_schema)
        norm_keys = _walk_schema_keys(normalized)

        if "minimum" in raw_keys:
            assert "minimum" in norm_keys
        if "maximum" in raw_keys:
            assert "maximum" in norm_keys

        synthetic: dict[str, object] = {
            "type": "object",
            "properties": {
                "score": {"type": "integer", "minimum": 0, "maximum": 10},
                "code": {"type": "string", "pattern": "^[A-Z]+$", "minLength": 2, "maxLength": 5},
                "tags": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 3},
            },
        }
        norm_synthetic: Any = _normalize_gemini_json_schema(synthetic)
        assert norm_synthetic["additionalProperties"] is False
        assert norm_synthetic["properties"]["score"] == {"type": "integer", "minimum": 0, "maximum": 10}
        assert norm_synthetic["properties"]["code"] == {"type": "string"}
        assert norm_synthetic["properties"]["tags"] == {"type": "array", "items": {"type": "string"}}


class TestGoogleGenAIClient:
    """R4: GoogleGenAIClient configuration, http_options timeout, GenerateContentConfig, and metadata."""

    def test_sends_timeout_ms_json_schema_system_instruction_and_service_tier(self, settings: Any) -> None:
        settings.LLM_PROVIDER = "gemini"
        settings.GEMINI_API_KEY = "gm-secret-123"
        settings.GEMINI_MODEL = "gemini-2.5-flash"
        settings.GEMINI_STANDARD_TIMEOUT_SECONDS = 90
        settings.GEMINI_SERVICE_TIER = "standard"
        settings.GEMINI_THINKING_LEVEL = "low"

        with patch("google.genai.Client") as mock_genai_cls:
            mock_client = MagicMock()
            mock_genai_cls.return_value = mock_client
            mock_resp = MagicMock()
            mock_resp.text = '{"schema_version": "4.0"}'
            mock_client.models.generate_content.return_value = mock_resp

            client = create_llm1_v4_client()
            result = client.complete(system_prompt="sys-prompt", user_prompt="user-prompt")

        assert result == '{"schema_version": "4.0"}'
        mock_genai_cls.assert_called_once_with(
            api_key="gm-secret-123",
            http_options={"timeout": 90_000},
        )
        call_kwargs = mock_client.models.generate_content.call_args.kwargs
        assert call_kwargs["model"] == "gemini-2.5-flash"
        assert call_kwargs["contents"] == "user-prompt"
        config = call_kwargs["config"]
        assert isinstance(config, genai_types.GenerateContentConfig)
        assert config.system_instruction == "sys-prompt"
        assert config.response_mime_type == "application/json"
        assert config.response_json_schema is not None
        assert config.response_schema is None
        assert config.service_tier == genai_types.ServiceTier.STANDARD
        assert config.thinking_config is not None
        assert config.thinking_config.thinking_level == genai_types.ThinkingLevel.LOW

    def test_omits_thinking_config_and_service_tier_when_empty(self, settings: Any) -> None:
        settings.LLM_PROVIDER = "gemini"
        settings.GEMINI_API_KEY = "gm-secret-123"
        settings.GEMINI_MODEL = "gemini-2.5-flash"
        settings.GEMINI_STANDARD_TIMEOUT_SECONDS = 120
        settings.GEMINI_SERVICE_TIER = ""
        settings.GEMINI_THINKING_LEVEL = ""

        with patch("google.genai.Client") as mock_genai_cls:
            mock_client = MagicMock()
            mock_genai_cls.return_value = mock_client
            mock_resp = MagicMock()
            mock_resp.text = '{"ok": true}'
            mock_client.models.generate_content.return_value = mock_resp

            client = create_llm2_v4_client()
            assert isinstance(client, GoogleGenAIClient)
            assert client.service_tier == ""
            client.complete(system_prompt="sys", user_prompt="usr")

        config = mock_client.models.generate_content.call_args.kwargs["config"]
        assert config.thinking_config is None
        assert config.service_tier is None

    def test_create_gemini_client_uses_flex_timeout_for_flex_tier_and_standard_otherwise(self, settings: Any) -> None:
        settings.GEMINI_API_KEY = "gm-secret-flex"
        settings.GEMINI_FLEX_TIMEOUT_SECONDS = 420
        settings.GEMINI_STANDARD_TIMEOUT_SECONDS = 120
        settings.GEMINI_THINKING_LEVEL = "low"

        with patch("google.genai.Client") as mock_genai_cls:
            settings.GEMINI_SERVICE_TIER = "flex"
            flex_client = create_gemini_client(model="gemini-2.5-flash")
            assert flex_client.service_tier == "flex"
            assert flex_client.timeout_seconds == 420

            settings.GEMINI_SERVICE_TIER = "standard"
            std_client = create_gemini_client(model="gemini-2.5-flash")
            assert std_client.service_tier == "standard"
            assert std_client.timeout_seconds == 120

            settings.GEMINI_SERVICE_TIER = ""
            default_client = create_gemini_client(model="gemini-2.5-flash")
            assert default_client.service_tier == ""
            assert default_client.timeout_seconds == 120

            settings.GEMINI_SERVICE_TIER = "flex"
            explicit_client = create_gemini_client(model="gemini-2.5-flash", timeout_seconds=250)
            assert explicit_client.service_tier == "flex"
            assert explicit_client.timeout_seconds == 250

        assert mock_genai_cls.call_args_list[0].kwargs == {
            "api_key": "gm-secret-flex",
            "http_options": {"timeout": 420_000},
        }
        assert mock_genai_cls.call_args_list[1].kwargs == {
            "api_key": "gm-secret-flex",
            "http_options": {"timeout": 120_000},
        }
        assert mock_genai_cls.call_args_list[2].kwargs == {
            "api_key": "gm-secret-flex",
            "http_options": {"timeout": 120_000},
        }
        assert mock_genai_cls.call_args_list[3].kwargs == {
            "api_key": "gm-secret-flex",
            "http_options": {"timeout": 250_000},
        }

    def test_with_overrides_returns_new_instance_preserves_attributes_and_never_exposes_api_key(
        self, settings: Any
    ) -> None:
        settings.GEMINI_API_KEY = "gm-top-secret-xyz"
        settings.GEMINI_FLEX_TIMEOUT_SECONDS = 420
        settings.GEMINI_STANDARD_TIMEOUT_SECONDS = 120
        settings.GEMINI_SERVICE_TIER = "flex"
        settings.GEMINI_THINKING_LEVEL = "medium"

        schema: dict[str, object] = {"type": "object", "properties": {"ok": {"type": "boolean"}}}

        with patch("google.genai.Client") as mock_genai_cls:
            flex_sdk = MagicMock(name="flex_sdk")
            std_sdk = MagicMock(name="std_sdk")
            mock_genai_cls.side_effect = [flex_sdk, std_sdk]

            std_resp = MagicMock()
            std_resp.text = '{"ok": true}'
            std_sdk.models.generate_content.return_value = std_resp

            original = create_gemini_client(model="gemini-2.5-pro", response_json_schema=schema)
            overridden = original.with_overrides(service_tier="standard", timeout_seconds=120)

            assert overridden is not original
            assert original.service_tier == "flex"
            assert original.timeout_seconds == 420
            assert original._client is flex_sdk

            assert overridden.service_tier == "standard"
            assert overridden.timeout_seconds == 120
            assert overridden._client is std_sdk
            assert overridden.model == "gemini-2.5-pro"
            assert overridden._thinking_level == "medium"
            assert overridden._schema == original._schema
            assert overridden._schema is not original._schema

            assert "gm-top-secret-xyz" not in repr(original)
            assert "gm-top-secret-xyz" not in repr(overridden)

            result = overridden.complete(system_prompt="sys", user_prompt="usr")
            assert result == '{"ok": true}'

        assert mock_genai_cls.call_args_list[0].kwargs == {
            "api_key": "gm-top-secret-xyz",
            "http_options": {"timeout": 420_000},
        }
        assert mock_genai_cls.call_args_list[1].kwargs == {
            "api_key": "gm-top-secret-xyz",
            "http_options": {"timeout": 120_000},
        }
        call_kwargs = std_sdk.models.generate_content.call_args.kwargs
        config = call_kwargs["config"]
        assert config.service_tier == genai_types.ServiceTier.STANDARD
        assert config.thinking_config is not None
        assert config.thinking_config.thinking_level == genai_types.ThinkingLevel.MEDIUM
        assert config.response_json_schema == overridden._schema

    def test_with_overrides_without_timeout_reuses_http_client_and_validates_timeout(self, settings: Any) -> None:
        settings.GEMINI_API_KEY = "gm-secret-reuse"
        settings.GEMINI_SERVICE_TIER = "flex"
        settings.GEMINI_FLEX_TIMEOUT_SECONDS = 420

        with patch("google.genai.Client") as mock_genai_cls:
            flex_sdk = MagicMock(name="flex_sdk")
            mock_genai_cls.return_value = flex_sdk

            original = create_gemini_client(model="gemini-2.5-flash")
            tier_only = original.with_overrides(service_tier="standard")

            assert mock_genai_cls.call_count == 1
            assert tier_only is not original
            assert tier_only._client is original._client
            assert tier_only.timeout_seconds == 420
            assert tier_only.service_tier == "standard"
            assert original.service_tier == "flex"

            with pytest.raises(ValueError, match="timeout_seconds"):
                original.with_overrides(timeout_seconds=0)
            with pytest.raises(ValueError, match="timeout_seconds"):
                original.with_overrides(timeout_seconds=True)


class TestLlmErrorAndMapGoogleGenAIError:
    """R5: LlmError inheritance, map_google_genai_error matrix, and PHI-free messages."""

    def test_llm_error_inherits_runtime_error_and_sets_error_code(self) -> None:
        err = LlmError("msg", kind="rate_limit", transient=True, status_code=429)
        assert isinstance(err, RuntimeError)
        assert err.kind == "rate_limit"
        assert err.transient is True
        assert err.status_code == 429
        assert err.error_code == "llm_rate_limit"

    @pytest.mark.parametrize(
        ("exc_factory", "expected_kind", "expected_transient", "expected_status"),
        [
            (
                lambda: genai_errors.APIError(401, {"error": {"message": "SECRET_PHI_BAD_KEY"}}, None),
                "auth",
                False,
                401,
            ),
            (
                lambda: genai_errors.APIError(403, {"error": {"message": "SECRET_PHI_FORBIDDEN"}}, None),
                "auth",
                False,
                403,
            ),
            (
                lambda: genai_errors.APIError(429, {"error": {"message": "SECRET_PHI_QUOTA"}}, None),
                "rate_limit",
                True,
                429,
            ),
            (lambda: genai_errors.APIError(500, {"error": {"message": "SECRET_PHI_500"}}, None), "other", True, 500),
            (lambda: genai_errors.APIError(502, {"error": {"message": "SECRET_PHI_502"}}, None), "other", True, 502),
            (lambda: genai_errors.APIError(503, {"error": {"message": "SECRET_PHI_503"}}, None), "other", True, 503),
            (lambda: genai_errors.APIError(504, {"error": {"message": "SECRET_PHI_504"}}, None), "other", True, 504),
            (lambda: genai_errors.APIError(400, {"error": {"message": "SECRET_PHI_400"}}, None), "other", False, 400),
            (lambda: genai_errors.APIError(404, {"error": {"message": "SECRET_PHI_404"}}, None), "other", False, 404),
            (lambda: TimeoutError("SECRET_PHI_TIMEOUT"), "timeout", True, None),
            (lambda: httpx.ReadTimeout("SECRET_PHI_HTTPX_TIMEOUT"), "timeout", True, None),
            (lambda: httpx2.ReadTimeout("SECRET_PHI_HTTPX2_TIMEOUT"), "timeout", True, None),
            (lambda: httpx.ConnectError("SECRET_PHI_HTTPX_CONN"), "network", True, None),
            (lambda: httpx2.ConnectError("SECRET_PHI_HTTPX2_CONN"), "network", True, None),
        ],
    )
    def test_map_google_genai_error_matrix_and_no_phi(
        self,
        exc_factory: Any,
        expected_kind: str,
        expected_transient: bool,
        expected_status: int | None,
    ) -> None:
        raw_exc = exc_factory()
        mapped = map_google_genai_error(raw_exc)

        assert isinstance(mapped, LlmError)
        assert isinstance(mapped, RuntimeError)
        assert mapped.kind == expected_kind
        assert mapped.transient is expected_transient
        assert mapped.status_code == expected_status
        assert mapped.error_code == f"llm_{expected_kind}"
        assert "SECRET_PHI_" not in str(mapped)

    @pytest.mark.parametrize("empty_text", [None, "", "   \n "])
    def test_google_genai_client_raises_invalid_response_on_empty_text(
        self, settings: Any, empty_text: str | None
    ) -> None:
        settings.LLM_PROVIDER = "gemini"
        settings.GEMINI_API_KEY = "gm-key"
        settings.GEMINI_MODEL = "gemini-2.5-flash"

        with patch("google.genai.Client") as mock_genai_cls:
            mock_client = MagicMock()
            mock_genai_cls.return_value = mock_client
            mock_resp = MagicMock()
            mock_resp.text = empty_text
            mock_client.models.generate_content.return_value = mock_resp

            client = create_llm1_v4_client()
            with pytest.raises(LlmError) as exc_info:
                client.complete(system_prompt="sys", user_prompt="usr")

        assert exc_info.value.kind == "invalid_response"
        assert exc_info.value.transient is False
        assert exc_info.value.error_code == "llm_invalid_response"

    def test_google_genai_client_maps_runtime_transport_errors_without_phi(self, settings: Any) -> None:
        settings.LLM_PROVIDER = "gemini"
        settings.GEMINI_API_KEY = "gm-key"
        settings.GEMINI_MODEL = "gemini-2.5-flash"

        with patch("google.genai.Client") as mock_genai_cls:
            mock_client = MagicMock()
            mock_genai_cls.return_value = mock_client
            mock_client.models.generate_content.side_effect = httpx2.ReadTimeout("Paciente Joao Silva CPF 123")

            client = create_llm1_v4_client()
            with pytest.raises(LlmError) as exc_info:
                client.complete(system_prompt="sys", user_prompt="usr")

        assert exc_info.value.kind == "timeout"
        assert exc_info.value.transient is True
        assert "Joao Silva" not in str(exc_info.value)


class TestGoogleGenAiBackendAndImportGuard:
    """R6: Offline inspection of google.genai._api_client HTTP backend and AST import guard."""

    def test_default_api_client_uses_httpx2_distinct_from_httpx(self) -> None:
        from google.genai import _api_client

        client = genai.Client(api_key="offline-dummy-key")
        try:
            http_client = client._api_client._httpx_client
            assert isinstance(http_client, httpx2.Client)
            assert not isinstance(http_client, httpx.Client)
            assert hasattr(_api_client, "SyncHttpx2Client")
            assert not issubclass(httpx2.TimeoutException, httpx.TimeoutException)
            assert not issubclass(httpx2.TransportError, httpx.TransportError)
        finally:
            client.close()

    def test_no_google_genai_imports_outside_apps_pipeline(self) -> None:
        base_dir = Path(django_settings.BASE_DIR)
        violations: list[str] = []

        for root_name in ("apps", "config"):
            root = base_dir / root_name
            for py_file in root.rglob("*.py"):
                rel = py_file.relative_to(base_dir)
                if rel.parts[:2] == ("apps", "pipeline"):
                    continue
                tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(rel))
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        for alias in node.names:
                            if alias.name == "google.genai" or alias.name.startswith("google.genai."):
                                violations.append(f"{rel}:{node.lineno} imports {alias.name}")
                    elif isinstance(node, ast.ImportFrom):
                        module = node.module or ""
                        if module == "google.genai" or module.startswith("google.genai."):
                            violations.append(f"{rel}:{node.lineno} from {module} import ...")
                        elif module == "google" and any(a.name == "genai" for a in node.names):
                            violations.append(f"{rel}:{node.lineno} from google import genai")

        assert violations == []
