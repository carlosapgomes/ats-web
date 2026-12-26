"""Tests for LLM client protocol and implementations."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock, patch

import pytest


class TestStaticLlmClient:
    """Tests for StaticLlmClient."""

    def test_returns_fixed_response(self) -> None:
        from apps.pipeline.llm import StaticLlmClient

        client = StaticLlmClient(response_text="hello")
        result = client.complete(system_prompt="sys", user_prompt="usr")
        assert result == "hello"

    def test_ignores_prompt_arguments(self) -> None:
        from apps.pipeline.llm import StaticLlmClient

        client = StaticLlmClient(response_text="fixed")
        result1 = client.complete(system_prompt="a", user_prompt="b")
        result2 = client.complete(system_prompt="x", user_prompt="y")
        assert result1 == "fixed"
        assert result2 == "fixed"


class TestRecordingLlmClient:
    """Tests for RecordingLlmClient."""

    def test_captures_calls(self) -> None:
        from apps.pipeline.llm import RecordingLlmClient

        client = RecordingLlmClient(responses=["r1", "r2"])
        client.complete(system_prompt="sys1", user_prompt="usr1")
        client.complete(system_prompt="sys2", user_prompt="usr2")

        assert len(client.calls) == 2
        assert client.calls[0] == {"system_prompt": "sys1", "user_prompt": "usr1"}
        assert client.calls[1] == {"system_prompt": "sys2", "user_prompt": "usr2"}

    def test_returns_sequential_responses(self) -> None:
        from apps.pipeline.llm import RecordingLlmClient

        client = RecordingLlmClient(responses=["first", "second", "third"])
        assert client.complete(system_prompt="s", user_prompt="u") == "first"
        assert client.complete(system_prompt="s", user_prompt="u") == "second"
        assert client.complete(system_prompt="s", user_prompt="u") == "third"

    def test_returns_empty_string_when_no_responses_left(self) -> None:
        from apps.pipeline.llm import RecordingLlmClient

        client = RecordingLlmClient(responses=["only"])
        client.complete(system_prompt="s", user_prompt="u")
        result = client.complete(system_prompt="s", user_prompt="u")
        assert result == ""

    def test_default_responses_is_empty(self) -> None:
        from apps.pipeline.llm import RecordingLlmClient

        client = RecordingLlmClient()
        result = client.complete(system_prompt="s", user_prompt="u")
        assert result == ""


class TestGetLlmClient:
    """Tests for get_llm_client factory."""

    def test_returns_static_client_when_no_factory_configured(self, settings: Any) -> None:
        from apps.pipeline.llm import LlmClient, get_llm_client

        settings.LLM_CLIENT_FACTORY = None
        client = get_llm_client()
        assert isinstance(client, LlmClient)
        result = client.complete(system_prompt="sys", user_prompt="usr")
        assert "no_llm_configured" in result

    def test_calls_factory_when_configured(self, settings: Any) -> None:
        from apps.pipeline.llm import StaticLlmClient, get_llm_client

        # Configure a factory that returns a known client
        settings.LLM_CLIENT_FACTORY = None  # default, no factory

        # Test with factory path set to None - should return StaticLlmClient
        client = get_llm_client()
        assert isinstance(client, StaticLlmClient)

    def test_uses_custom_factory_path(self, settings: Any) -> None:
        from apps.pipeline.llm import get_llm_client

        # Use a simple callable via import path
        settings.LLM_CLIENT_FACTORY = "apps.pipeline.tests.test_llm_client._dummy_factory"
        client = get_llm_client()
        result = client.complete(system_prompt="s", user_prompt="u")
        assert result == "dummy-response"


def _dummy_factory() -> Any:
    """Dummy factory for testing get_llm_client with a custom path."""
    from apps.pipeline.llm import StaticLlmClient

    return StaticLlmClient(response_text="dummy-response")


class TestCreateOpenAiClient:
    """Tests for create_openai_client."""

    def test_creates_client_with_settings(self, settings: Any) -> None:
        with patch("openai.OpenAI") as mock_openai_cls:
            mock_client = MagicMock()
            mock_openai_cls.return_value = mock_client

            # Configure a mock completion response
            mock_completion = MagicMock()
            mock_choice = MagicMock()
            mock_choice.message.content = '{"key": "value"}'
            mock_completion.choices = [mock_choice]
            mock_client.chat.completions.create.return_value = mock_completion

            from apps.pipeline.llm import create_openai_client

            client = create_openai_client()
            result = client.complete(system_prompt="sys", user_prompt="usr")

            assert result == '{"key": "value"}'
            mock_openai_cls.assert_called_once_with(
                api_key=settings.OPENAI_API_KEY,
                base_url=settings.OPENAI_BASE_URL,
            )
            mock_client.chat.completions.create.assert_called_once_with(
                model=settings.OPENAI_MODEL,
                messages=[
                    {"role": "system", "content": "sys"},
                    {"role": "user", "content": "usr"},
                ],
                response_format={"type": "json_object"},
            )

    def test_raises_on_empty_content(self, settings: Any) -> None:
        with patch("openai.OpenAI") as mock_openai_cls:
            mock_client = MagicMock()
            mock_openai_cls.return_value = mock_client

            mock_completion = MagicMock()
            mock_choice = MagicMock()
            mock_choice.message.content = None
            mock_completion.choices = [mock_choice]
            mock_client.chat.completions.create.return_value = mock_completion

            from apps.pipeline.llm import LlmError, create_openai_client

            client = create_openai_client()
            with pytest.raises(RuntimeError, match="OpenAI returned empty content") as exc_info:
                client.complete(system_prompt="sys", user_prompt="usr")
            assert isinstance(exc_info.value, LlmError)
            assert exc_info.value.kind == "invalid_response"
            assert exc_info.value.transient is False
            assert exc_info.value.error_code == "llm_invalid_response"

    def test_exposes_provider_model_and_service_tier_metadata(self, settings: Any) -> None:
        with patch("openai.OpenAI"):
            from apps.pipeline.llm import OpenAiLlmClient, create_openai_client

            client = create_openai_client()
            assert isinstance(client, OpenAiLlmClient)
            assert client.provider == "openai"
            assert client.model == settings.OPENAI_MODEL
            assert client.service_tier == ""

    def test_maps_openai_errors_to_llm_error_without_phi(self, settings: Any) -> None:
        import httpx
        import openai

        from apps.pipeline.llm import LlmError, create_openai_client

        mock_request = httpx.Request("POST", "https://api.openai.com/v1/chat/completions")
        cases: list[tuple[Exception, str, bool, int | None]] = [
            (openai.APITimeoutError(request=mock_request), "timeout", True, None),
            (openai.APIConnectionError(message="SECRET_PHI_CONN", request=mock_request), "network", True, None),
            (
                openai.RateLimitError(
                    "SECRET_PHI_429",
                    response=httpx.Response(429, request=mock_request),
                    body=None,
                ),
                "rate_limit",
                True,
                429,
            ),
            (
                openai.AuthenticationError(
                    "SECRET_PHI_401",
                    response=httpx.Response(401, request=mock_request),
                    body=None,
                ),
                "auth",
                False,
                401,
            ),
            (
                openai.InternalServerError(
                    "SECRET_PHI_503",
                    response=httpx.Response(503, request=mock_request),
                    body=None,
                ),
                "other",
                True,
                503,
            ),
        ]

        for raw_exc, expected_kind, expected_transient, expected_status in cases:
            with patch("openai.OpenAI") as mock_openai_cls:
                mock_client = MagicMock()
                mock_openai_cls.return_value = mock_client
                mock_client.chat.completions.create.side_effect = raw_exc

                client = create_openai_client()
                with pytest.raises(LlmError) as exc_info:
                    client.complete(system_prompt="sys", user_prompt="usr")

                assert exc_info.value.kind == expected_kind
                assert exc_info.value.transient is expected_transient
                assert exc_info.value.status_code == expected_status
                assert exc_info.value.error_code == f"llm_{expected_kind}"
                assert "SECRET_PHI_" not in str(exc_info.value)


class TestCreateOpenAiStrictSchemaClients:
    """Tests for stage-specific OpenAI client factories with strict schema."""

    def test_llm1_client_uses_json_schema_not_json_object(self, settings: Any) -> None:
        with patch("openai.OpenAI") as mock_openai_cls:
            mock_client = MagicMock()
            mock_openai_cls.return_value = mock_client
            mock_completion = MagicMock()
            mock_choice = MagicMock()
            mock_choice.message.content = '{"schema_version": "1.1"}'
            mock_completion.choices = [mock_choice]
            mock_client.chat.completions.create.return_value = mock_completion

            from apps.pipeline.llm import create_openai_llm1_client

            client = create_openai_llm1_client()
            client.complete(system_prompt="sys", user_prompt="usr")

            call_kwargs = mock_client.chat.completions.create.call_args.kwargs
            rf = call_kwargs["response_format"]
            assert rf["type"] == "json_schema"
            assert rf["json_schema"]["strict"] is True
            assert rf["json_schema"]["name"] == "llm1_response"
            # Schema should carry the bound strict schema properties
            schema = rf["json_schema"]["schema"]
            assert "additionalProperties" in schema
            assert "agency_record_number" in schema.get("properties", {})

    def test_llm2_client_uses_json_schema_strict(self, settings: Any) -> None:
        with patch("openai.OpenAI") as mock_openai_cls:
            mock_client = MagicMock()
            mock_openai_cls.return_value = mock_client
            mock_completion = MagicMock()
            mock_choice = MagicMock()
            mock_choice.message.content = '{"schema_version": "1.1"}'
            mock_completion.choices = [mock_choice]
            mock_client.chat.completions.create.return_value = mock_completion

            from apps.pipeline.llm import create_openai_llm2_client

            client = create_openai_llm2_client()
            client.complete(system_prompt="sys", user_prompt="usr")

            call_kwargs = mock_client.chat.completions.create.call_args.kwargs
            rf = call_kwargs["response_format"]
            assert rf["type"] == "json_schema"
            assert rf["json_schema"]["strict"] is True
            assert rf["json_schema"]["name"] == "llm2_response"

    def test_llm1_client_binds_v4_strict_schema(self, settings: Any) -> None:
        """Contract test: production LLM1 client binds the V4 strict schema (R3).

        Must fail when the production factory binds an older contract.
        """
        with patch("openai.OpenAI") as mock_openai_cls:
            mock_client = MagicMock()
            mock_openai_cls.return_value = mock_client
            mock_completion = MagicMock()
            mock_choice = MagicMock()
            mock_choice.message.content = '{"schema_version": "3.0"}'
            mock_completion.choices = [mock_choice]
            mock_client.chat.completions.create.return_value = mock_completion

            from apps.pipeline.llm1_service_v4 import create_openai_llm1_v4_client

            client = create_openai_llm1_v4_client()
            client.complete(system_prompt="sys", user_prompt="usr")

            call_kwargs = mock_client.chat.completions.create.call_args.kwargs
            rf = call_kwargs["response_format"]
            assert rf["type"] == "json_schema"
            assert rf["json_schema"]["strict"] is True
            assert rf["json_schema"]["name"] == "llm1_response"

            schema = rf["json_schema"]["schema"]
            properties = schema["properties"]
            schema_version = properties["schema_version"]
            if "const" in schema_version:
                assert schema_version["const"] == "4.0"
            else:
                assert schema_version["enum"] == ["4.0"]
            assert "common_preop" in properties
            assert "requested_procedures" in properties
            assert "preop_screening" not in properties
            assert "eda" not in properties

    def test_llm2_client_binds_v4_strict_schema(self, settings: Any) -> None:
        """Contract test: production LLM2 client binds the V4 strict schema (R3).

        Must fail when the production factory binds an older contract.
        """
        with patch("openai.OpenAI") as mock_openai_cls:
            mock_client = MagicMock()
            mock_openai_cls.return_value = mock_client
            mock_completion = MagicMock()
            mock_choice = MagicMock()
            mock_choice.message.content = '{"schema_version": "3.0"}'
            mock_completion.choices = [mock_choice]
            mock_client.chat.completions.create.return_value = mock_completion

            from apps.pipeline.llm2_service_v4 import create_openai_llm2_v4_client

            client = create_openai_llm2_v4_client()
            client.complete(system_prompt="sys", user_prompt="usr")

            call_kwargs = mock_client.chat.completions.create.call_args.kwargs
            rf = call_kwargs["response_format"]
            assert rf["type"] == "json_schema"
            assert rf["json_schema"]["strict"] is True
            assert rf["json_schema"]["name"] == "llm2_response"

            schema = rf["json_schema"]["schema"]
            properties = schema["properties"]
            schema_version = properties["schema_version"]
            if "const" in schema_version:
                assert schema_version["const"] == "4.0"
            else:
                assert schema_version["enum"] == ["4.0"]
            assert "procedure_recommendations" in properties
            assert "suggestion" not in properties

    def test_create_openai_client_with_schema_uses_strict(self, settings: Any) -> None:
        with patch("openai.OpenAI") as mock_openai_cls:
            mock_client = MagicMock()
            mock_openai_cls.return_value = mock_client
            mock_completion = MagicMock()
            mock_choice = MagicMock()
            mock_choice.message.content = '{"key": "value"}'
            mock_completion.choices = [mock_choice]
            mock_client.chat.completions.create.return_value = mock_completion

            from apps.pipeline.llm import create_openai_client

            schema: dict[str, Any] = {"type": "object", "properties": {"key": {"type": "string"}}}
            client = create_openai_client(
                response_schema_name="test_response",
                response_schema=schema,
            )
            client.complete(system_prompt="sys", user_prompt="usr")

            call_kwargs = mock_client.chat.completions.create.call_args.kwargs
            rf = call_kwargs["response_format"]
            assert rf["type"] == "json_schema"
            assert rf["json_schema"]["strict"] is True
            assert rf["json_schema"]["name"] == "test_response"

    def test_create_openai_client_without_schema_uses_json_object(self, settings: Any) -> None:
        with patch("openai.OpenAI") as mock_openai_cls:
            mock_client = MagicMock()
            mock_openai_cls.return_value = mock_client
            mock_completion = MagicMock()
            mock_choice = MagicMock()
            mock_choice.message.content = '{"key": "value"}'
            mock_completion.choices = [mock_choice]
            mock_client.chat.completions.create.return_value = mock_completion

            from apps.pipeline.llm import create_openai_client

            client = create_openai_client()
            client.complete(system_prompt="sys", user_prompt="usr")

            call_kwargs = mock_client.chat.completions.create.call_args.kwargs
            assert call_kwargs["response_format"] == {"type": "json_object"}


class TestNormalizeOpenAiStrictSchema:
    """Tests for strict-mode normalization of the V2 pipeline schemas."""

    def test_adds_additional_properties_false_to_objects(self) -> None:
        from apps.pipeline.llm import _normalize_openai_strict_schema

        schema: Any = {
            "type": "object",
            "properties": {"name": {"type": "string"}},
        }
        normalized = _normalize_openai_strict_schema(schema)
        assert normalized["additionalProperties"] is False

    def test_adds_required_from_property_names(self) -> None:
        from apps.pipeline.llm import _normalize_openai_strict_schema

        schema: Any = {
            "type": "object",
            "properties": {"a": {"type": "string"}, "b": {"type": "integer"}},
        }
        normalized: Any = _normalize_openai_strict_schema(schema)
        assert set(normalized["required"]) == {"a", "b"}

    def test_recurses_into_nested_objects(self) -> None:
        from apps.pipeline.llm import _normalize_openai_strict_schema

        schema: Any = {
            "type": "object",
            "properties": {
                "inner": {
                    "type": "object",
                    "properties": {"x": {"type": "string"}},
                },
            },
        }
        normalized: Any = _normalize_openai_strict_schema(schema)
        inner: dict[str, Any] = normalized["properties"]["inner"]
        assert inner["additionalProperties"] is False
        assert set(inner["required"]) == {"x"}

    def test_recurses_into_arrays_of_objects(self) -> None:
        from apps.pipeline.llm import _normalize_openai_strict_schema

        schema: Any = {
            "type": "object",
            "properties": {
                "items": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {"k": {"type": "string"}},
                    },
                },
            },
        }
        normalized: Any = _normalize_openai_strict_schema(schema)
        items_schema: dict[str, Any] = normalized["properties"]["items"]
        inner: dict[str, Any] = items_schema["items"]
        assert inner["additionalProperties"] is False
        assert "required" in inner

    def test_does_not_modify_non_object_nodes(self) -> None:
        from apps.pipeline.llm import _normalize_openai_strict_schema

        schema: Any = {
            "type": "object",
            "properties": {"name": {"type": "string"}},
        }
        _normalize_openai_strict_schema(schema)
        # Non-object string type is preserved
        assert schema["properties"]["name"]["type"] == "string"

    def test_rewrites_oneof_to_anyof_and_drops_discriminator(self) -> None:
        """Synthetic union node is rewritten to anyOf; original is untouched."""
        from apps.pipeline.llm import _normalize_openai_strict_schema

        variants: list[dict[str, object]] = [
            {"type": "object", "properties": {"procedure_type": {"const": "eda"}}},
            {"type": "object", "properties": {"procedure_type": {"const": "colonoscopy"}}},
        ]
        schema: Any = {
            "type": "array",
            "items": {
                "oneOf": variants,
                "discriminator": {"propertyName": "procedure_type"},
            },
        }
        normalized = _normalize_openai_strict_schema(schema)
        items: dict[str, Any] = normalized["items"]
        # Same variants, same order (strict-mode keys added by the normalizer).
        assert [v["properties"]["procedure_type"]["const"] for v in items["anyOf"]] == [
            "eda",
            "colonoscopy",
        ]
        assert "oneOf" not in items
        assert "discriminator" not in items
        # Original schema was not mutated.
        assert "oneOf" in schema["items"]
        assert "discriminator" in schema["items"]

    def test_normalized_llm1_v2_schema_has_no_oneof_or_discriminator(self) -> None:
        """Normalized Llm1ResponseV2 schema keeps the union via anyOf only."""
        from apps.pipeline.llm import _normalize_openai_strict_schema
        from apps.pipeline.schemas.llm1_v2 import Llm1ResponseV2

        normalized: Any = _normalize_openai_strict_schema(Llm1ResponseV2.model_json_schema())
        self._assert_absent(normalized, "oneOf")
        self._assert_absent(normalized, "discriminator")
        items: dict[str, Any] = normalized["properties"]["requested_procedures"]["items"]
        assert "oneOf" not in items
        assert "discriminator" not in items
        assert len(items["anyOf"]) == 2
        assert all("$ref" in variant for variant in items["anyOf"])

    def _assert_absent(self, node: Any, key: str) -> None:
        """Assert ``key`` is absent at every level of the schema tree."""
        if isinstance(node, dict):
            assert key not in node, f"found {key!r} in schema node: {node}"
            for value in node.values():
                self._assert_absent(value, key)
        elif isinstance(node, list):
            for value in node:
                self._assert_absent(value, key)

    def test_preserves_original_schema(self) -> None:
        """Normalize returns a copy; original is not mutated."""
        from apps.pipeline.llm import _normalize_openai_strict_schema

        schema: Any = {
            "type": "object",
            "properties": {"x": {"type": "string"}},
        }
        normalized = _normalize_openai_strict_schema(schema)
        assert "additionalProperties" not in schema
        assert normalized["additionalProperties"] is False

    def test_v2_schemas_normalize_for_strict_mode(self) -> None:
        """Normalized V2 schemas satisfy OpenAI strict mode requirements.

        Every object node must declare ``additionalProperties: false`` and
        list all of its properties in ``required``.
        """
        from apps.pipeline.llm import _normalize_openai_strict_schema
        from apps.pipeline.schemas.llm1_v2 import Llm1ResponseV2
        from apps.pipeline.schemas.llm2_v2 import Llm2ResponseV2

        for model in (Llm1ResponseV2, Llm2ResponseV2):
            normalized = _normalize_openai_strict_schema(model.model_json_schema())
            self._assert_object_nodes_strict(normalized)

    def _assert_object_nodes_strict(self, node: Any) -> None:
        """Assert every object node in the (normalized) schema is strict-ready."""
        if isinstance(node, dict):
            if node.get("type") == "object" and isinstance(node.get("properties"), dict):
                assert node.get("additionalProperties") is False
                assert set(node["required"]) == set(node["properties"].keys())
            for value in node.values():
                self._assert_object_nodes_strict(value)
        elif isinstance(node, list):
            for value in node:
                self._assert_object_nodes_strict(value)
