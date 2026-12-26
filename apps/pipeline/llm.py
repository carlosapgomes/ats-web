"""LLM client protocol and implementations for the pipeline."""

from __future__ import annotations

import copy
from importlib import import_module
from typing import TYPE_CHECKING, Any, Literal, Protocol, cast, runtime_checkable

import httpx
import httpx2
from django.conf import settings
from google.genai import errors as genai_errors
from google.genai import types as genai_types

if TYPE_CHECKING:
    from openai import OpenAI

_SUPPORTED_PROVIDERS = ("openai", "gemini")
_DEFAULT_OPENAI_MODEL = "gpt-4o"
_DEFAULT_GEMINI_MODEL = "gemini-2.5-flash"
_GEMINI_UNSUPPORTED_SCHEMA_KEYS = frozenset({"pattern", "minLength", "maxLength", "minItems", "maxItems"})


class LlmError(RuntimeError):
    """Typed, PHI-free error raised by LLM provider clients."""

    def __init__(
        self,
        message: str,
        *,
        kind: str = "other",
        transient: bool = False,
        status_code: int | None = None,
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.transient = transient
        self.status_code = status_code
        self.error_code = f"llm_{kind}"


def _classify_http_status(status_code: int | None) -> tuple[str, bool]:
    if status_code in (401, 403):
        return ("auth", False)
    if status_code == 429:
        return ("rate_limit", True)
    if status_code is not None and 500 <= status_code <= 599:
        return ("other", True)
    return ("other", False)


def _build_provider_error(
    *,
    provider_label: str,
    kind: str,
    transient: bool,
    status_code: int | None = None,
) -> LlmError:
    if status_code is not None:
        message = f"{provider_label} request failed (kind={kind}, status={status_code})"
    else:
        message = f"{provider_label} request failed (kind={kind})"
    return LlmError(
        message,
        kind=kind,
        transient=transient,
        status_code=status_code,
    )


def map_google_genai_error(exc: Exception) -> LlmError:
    """Convert google-genai / httpx / httpx2 exceptions into a PHI-free LlmError."""
    if isinstance(exc, LlmError):
        return exc
    if isinstance(exc, genai_errors.APIError):
        status_code = exc.code if isinstance(exc.code, int) else None
        kind, transient = _classify_http_status(status_code)
        return _build_provider_error(
            provider_label="Gemini",
            kind=kind,
            transient=transient,
            status_code=status_code,
        )
    if isinstance(exc, (TimeoutError, httpx.TimeoutException, httpx2.TimeoutException)):
        return _build_provider_error(provider_label="Gemini", kind="timeout", transient=True)
    if isinstance(exc, (httpx.TransportError, httpx2.TransportError)):
        return _build_provider_error(provider_label="Gemini", kind="network", transient=True)
    return _build_provider_error(provider_label="Gemini", kind="other", transient=False)


def _map_openai_error(exc: Exception) -> LlmError:
    """Convert OpenAI SDK / transport exceptions into a PHI-free LlmError."""
    if isinstance(exc, LlmError):
        return exc

    import openai

    if isinstance(exc, (openai.APITimeoutError, TimeoutError, httpx.TimeoutException, httpx2.TimeoutException)):
        return _build_provider_error(provider_label="OpenAI", kind="timeout", transient=True)
    if isinstance(exc, (openai.APIConnectionError, httpx.TransportError, httpx2.TransportError)):
        return _build_provider_error(provider_label="OpenAI", kind="network", transient=True)
    if isinstance(exc, openai.APIStatusError):
        status_code = exc.status_code if isinstance(exc.status_code, int) else None
        kind, transient = _classify_http_status(status_code)
        return _build_provider_error(
            provider_label="OpenAI",
            kind=kind,
            transient=transient,
            status_code=status_code,
        )
    return _build_provider_error(provider_label="OpenAI", kind="other", transient=False)


def resolve_llm_provider() -> str:
    """Return active LLM provider normalized to lowercase ('openai' or 'gemini')."""
    raw = getattr(settings, "LLM_PROVIDER", None)
    if raw is None or not str(raw).strip():
        return "openai"
    provider = str(raw).strip().lower()
    if provider not in _SUPPORTED_PROVIDERS:
        raise ValueError(f"Unsupported LLM_PROVIDER: {provider!r}")
    return provider


def resolve_stage_model(stage: Literal["llm1", "llm2"], *, provider: str | None = None) -> str:
    """Resolve model name for a pipeline stage with stage-override precedence."""
    if stage not in ("llm1", "llm2"):
        raise ValueError(f"Unsupported pipeline stage: {stage!r}")
    stage_setting = "LLM1_MODEL" if stage == "llm1" else "LLM2_MODEL"
    override = str(getattr(settings, stage_setting, "") or "").strip()
    if override:
        return override

    active_provider = provider if provider is not None else resolve_llm_provider()
    if active_provider == "gemini":
        return str(getattr(settings, "GEMINI_MODEL", _DEFAULT_GEMINI_MODEL) or _DEFAULT_GEMINI_MODEL).strip()
    if active_provider == "openai":
        return str(getattr(settings, "OPENAI_MODEL", _DEFAULT_OPENAI_MODEL) or _DEFAULT_OPENAI_MODEL).strip()
    raise ValueError(f"Unsupported LLM_PROVIDER: {active_provider!r}")


@runtime_checkable
class LlmClient(Protocol):
    """Protocol for LLM chat completion."""

    def complete(self, *, system_prompt: str, user_prompt: str) -> str:
        """Return completion text for the supplied prompts."""
        ...


class StaticLlmClient:
    """Test-friendly client returning a fixed response."""

    def __init__(self, response_text: str) -> None:
        self._response_text = response_text

    def complete(self, *, system_prompt: str, user_prompt: str) -> str:
        return self._response_text


class RecordingLlmClient:
    """Test client that records calls and returns configured responses."""

    def __init__(self, responses: list[str] | None = None) -> None:
        self._responses = iter(responses or [])
        self.calls: list[dict[str, str]] = []

    def complete(self, *, system_prompt: str, user_prompt: str) -> str:
        self.calls.append({"system_prompt": system_prompt, "user_prompt": user_prompt})
        return next(self._responses, "")


def get_llm_client() -> LlmClient:
    """Factory: returns configured LLM client from settings."""
    factory_path = getattr(settings, "LLM_CLIENT_FACTORY", None)
    if factory_path is None:
        return StaticLlmClient(response_text='{"error": "no_llm_configured"}')

    module_path, func_name = factory_path.rsplit(".", 1)
    module = import_module(module_path)
    factory = getattr(module, func_name)
    return cast(LlmClient, factory())


class OpenAiLlmClient:
    """OpenAI chat completions client implementing LlmClient."""

    provider: str = "openai"

    def __init__(
        self,
        openai_client: OpenAI,
        model_name: str,
        schema_name: str | None,
        schema: dict[str, object] | None,
        *,
        service_tier: str = "",
    ) -> None:
        self._client = openai_client
        self._model = model_name
        self.model = model_name
        self.service_tier = service_tier
        self._schema_name = schema_name
        self._schema = schema

    def complete(self, *, system_prompt: str, user_prompt: str) -> str:
        if self._schema_name is None or self._schema is None:
            response_format: Any = {"type": "json_object"}
        else:
            response_format = {
                "type": "json_schema",
                "json_schema": {
                    "name": self._schema_name,
                    "schema": self._schema,
                    "strict": True,
                },
            }
        try:
            response = self._client.chat.completions.create(
                model=self._model,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                response_format=response_format,
            )
        except Exception as exc:
            raise _map_openai_error(exc) from exc

        content: str | None = response.choices[0].message.content if response.choices else None
        if content is None or not content.strip():
            raise LlmError(
                "OpenAI returned empty content",
                kind="invalid_response",
                transient=False,
            )
        return content


def _validate_positive_timeout(value: object, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{label} must be a positive integer")
    return value


class GoogleGenAIClient:
    """Google GenAI (Gemini) client implementing LlmClient."""

    provider: str = "gemini"

    def __init__(
        self,
        genai_client: Any,
        model_name: str,
        *,
        schema: dict[str, object] | None = None,
        service_tier: str = "",
        thinking_level: str = "",
        api_key: str = "",
        timeout_seconds: int | None = None,
    ) -> None:
        self._client = genai_client
        self._model = model_name
        self.model = model_name
        self.service_tier = service_tier
        self._thinking_level = thinking_level
        self._schema = schema
        resolved_api_key = api_key
        if not resolved_api_key:
            candidate = getattr(getattr(genai_client, "_api_client", None), "api_key", None)
            if isinstance(candidate, str):
                resolved_api_key = candidate
        self._api_key = resolved_api_key
        self.timeout_seconds = timeout_seconds

    def __repr__(self) -> str:
        return (
            f"GoogleGenAIClient(model={self._model!r}, "
            f"service_tier={self.service_tier!r}, "
            f"thinking_level={self._thinking_level!r}, "
            f"timeout_seconds={self.timeout_seconds!r})"
        )

    def with_overrides(
        self,
        *,
        service_tier: str | None = None,
        timeout_seconds: int | None = None,
    ) -> GoogleGenAIClient:
        """Return a new client instance with overridden service_tier and/or timeout without mutating self."""
        resolved_tier = self.service_tier if service_tier is None else service_tier.strip().lower()
        if timeout_seconds is not None:
            validated_timeout = _validate_positive_timeout(timeout_seconds, "timeout_seconds")
            from google import genai

            resolved_timeout: int | None = validated_timeout
            new_client = genai.Client(
                api_key=self._api_key,
                http_options={"timeout": validated_timeout * 1000},
            )
        else:
            resolved_timeout = self.timeout_seconds
            new_client = self._client

        return GoogleGenAIClient(
            new_client,
            self._model,
            schema=copy.deepcopy(self._schema) if self._schema is not None else None,
            service_tier=resolved_tier,
            thinking_level=self._thinking_level,
            api_key=self._api_key,
            timeout_seconds=resolved_timeout,
        )

    def complete(self, *, system_prompt: str, user_prompt: str) -> str:
        config_kwargs: dict[str, Any] = {
            "system_instruction": system_prompt,
            "response_mime_type": "application/json",
        }
        if self._schema is not None:
            config_kwargs["response_json_schema"] = self._schema
        if self.service_tier:
            config_kwargs["service_tier"] = self.service_tier
        if self._thinking_level:
            config_kwargs["thinking_config"] = genai_types.ThinkingConfig(
                thinking_level=genai_types.ThinkingLevel(self._thinking_level.upper())
            )
        config = genai_types.GenerateContentConfig(**config_kwargs)

        try:
            response = self._client.models.generate_content(
                model=self._model,
                contents=user_prompt,
                config=config,
            )
        except Exception as exc:
            raise map_google_genai_error(exc) from exc

        text: str | None = response.text
        if text is None or not text.strip():
            raise LlmError(
                "Gemini returned empty content (kind=invalid_response)",
                kind="invalid_response",
                transient=False,
            )
        return text


def create_openai_client(
    *,
    response_schema_name: str | None = None,
    response_schema: dict[str, object] | None = None,
    model: str | None = None,
) -> LlmClient:
    """Create OpenAI chat completions client from Django settings.

    Args:
        response_schema_name: Schema name for strict json_schema mode
            (e.g. "llm1_response"). Must be provided together with
            response_schema.
        response_schema: JSON Schema dict for strict json_schema mode.
            When not provided, falls back to json_object mode.
        model: Optional explicit model override.

    Returns:
        An LlmClient that uses json_schema strict mode when both
        schema arguments are supplied, or json_object mode otherwise.
    """
    if (response_schema_name is None) != (response_schema is None):
        raise ValueError("response_schema_name and response_schema must be provided together")
    if response_schema_name is not None and not response_schema_name.strip():
        raise ValueError("response_schema_name must be a non-empty string")

    from openai import OpenAI

    api_key = settings.OPENAI_API_KEY
    resolved_model = model
    if resolved_model is None:
        if response_schema_name == "llm1_response":
            resolved_model = resolve_stage_model("llm1", provider="openai")
        elif response_schema_name == "llm2_response":
            resolved_model = resolve_stage_model("llm2", provider="openai")
        else:
            resolved_model = str(getattr(settings, "OPENAI_MODEL", _DEFAULT_OPENAI_MODEL) or _DEFAULT_OPENAI_MODEL)
    base_url = getattr(settings, "OPENAI_BASE_URL", "https://api.openai.com/v1")

    client = OpenAI(api_key=api_key, base_url=base_url)

    # Pre-normalize outside the client instance to keep complete() fast
    normalized_schema: dict[str, object] | None = None
    if response_schema_name is not None and response_schema is not None:
        normalized_schema = _normalize_openai_strict_schema(response_schema)

    return OpenAiLlmClient(client, resolved_model, response_schema_name, normalized_schema)


def create_gemini_client(
    *,
    model: str,
    response_json_schema: dict[str, object] | None = None,
    timeout_seconds: int | None = None,
) -> GoogleGenAIClient:
    """Create a GoogleGenAIClient from Django settings."""
    from google import genai

    api_key = str(getattr(settings, "GEMINI_API_KEY", "") or getattr(settings, "GOOGLE_API_KEY", "") or "").strip()
    service_tier = str(getattr(settings, "GEMINI_SERVICE_TIER", "") or "").strip().lower()
    thinking_level = str(getattr(settings, "GEMINI_THINKING_LEVEL", "") or "").strip()

    if timeout_seconds is not None:
        resolved_timeout = _validate_positive_timeout(timeout_seconds, "timeout_seconds")
    elif service_tier == "flex":
        resolved_timeout = _validate_positive_timeout(
            getattr(settings, "GEMINI_FLEX_TIMEOUT_SECONDS", 420),
            "GEMINI_FLEX_TIMEOUT_SECONDS",
        )
    else:
        resolved_timeout = _validate_positive_timeout(
            getattr(settings, "GEMINI_STANDARD_TIMEOUT_SECONDS", 120),
            "GEMINI_STANDARD_TIMEOUT_SECONDS",
        )

    normalized_schema = (
        _normalize_gemini_json_schema(response_json_schema) if response_json_schema is not None else None
    )
    client = genai.Client(
        api_key=api_key,
        http_options={"timeout": resolved_timeout * 1000},
    )
    return GoogleGenAIClient(
        client,
        model,
        schema=normalized_schema,
        service_tier=service_tier,
        thinking_level=thinking_level,
        api_key=api_key,
        timeout_seconds=resolved_timeout,
    )


def create_llm1_v4_client() -> LlmClient:
    """Create the v4 LLM1 client for the active LLM_PROVIDER."""
    provider = resolve_llm_provider()
    if provider == "gemini":
        from apps.pipeline.schemas.llm1_v4 import Llm1ResponseV4

        return create_gemini_client(
            model=resolve_stage_model("llm1", provider="gemini"),
            response_json_schema=Llm1ResponseV4.model_json_schema(),
        )
    if provider == "openai":
        from apps.pipeline.llm1_service_v4 import create_openai_llm1_v4_client

        return create_openai_llm1_v4_client()
    raise ValueError(f"Unsupported LLM_PROVIDER: {provider!r}")


def create_llm2_v4_client() -> LlmClient:
    """Create the v4 LLM2 client for the active LLM_PROVIDER."""
    provider = resolve_llm_provider()
    if provider == "gemini":
        from apps.pipeline.schemas.llm2_v4 import Llm2ResponseV4

        return create_gemini_client(
            model=resolve_stage_model("llm2", provider="gemini"),
            response_json_schema=Llm2ResponseV4.model_json_schema(),
        )
    if provider == "openai":
        from apps.pipeline.llm2_service_v4 import create_openai_llm2_v4_client

        return create_openai_llm2_v4_client()
    raise ValueError(f"Unsupported LLM_PROVIDER: {provider!r}")


def create_openai_llm1_client() -> LlmClient:
    """Create OpenAI client for LLM1 with strict Llm1ResponseV3 schema (contract 3.0)."""
    from apps.pipeline.schemas.llm1_v3 import Llm1ResponseV3

    return create_openai_client(
        response_schema_name="llm1_response",
        response_schema=Llm1ResponseV3.model_json_schema(),
    )


def create_openai_llm2_client() -> LlmClient:
    """Create OpenAI client for LLM2 with strict Llm2ResponseV3 schema (contract 3.0)."""
    from apps.pipeline.schemas.llm2_v3 import Llm2ResponseV3

    return create_openai_client(
        response_schema_name="llm2_response",
        response_schema=Llm2ResponseV3.model_json_schema(),
    )


# ── Schema normalization for OpenAI strict mode & Gemini ────────────────


def _normalize_openai_strict_schema(schema: dict[str, object]) -> dict[str, object]:
    """Normalize JSON Schema so OpenAI strict mode accepts all object nodes.

    Ported from the legacy augmented-triage-system:
      src/triage_automation/infrastructure/llm/openai_client.py

    OpenAI strict mode requires every object node to have:
    - ``additionalProperties: false``
    - ``required`` listing all property names

    Unions are only supported via ``anyOf``: any ``oneOf`` node is rewritten
    to ``anyOf`` (preserving variant order and ``$ref``) and the unsupported
    ``discriminator`` key is dropped. Local Pydantic validation keeps using
    the discriminator on the models themselves; only the copy sent to the
    API is rewritten.
    """
    normalized = copy.deepcopy(schema)
    _normalize_schema_node(normalized)
    return normalized


def _normalize_gemini_json_schema(schema: dict[str, object]) -> dict[str, object]:
    """Normalize JSON Schema for Gemini structured output without altering local Pydantic validation."""
    normalized = _normalize_openai_strict_schema(schema)
    _strip_schema_keys(normalized, _GEMINI_UNSUPPORTED_SCHEMA_KEYS)
    return normalized


def _strip_schema_keys(
    node: object,
    keys_to_remove: frozenset[str],
    *,
    is_mapping_container: bool = False,
) -> None:
    if isinstance(node, dict):
        if not is_mapping_container:
            for key in keys_to_remove:
                node.pop(key, None)
        for key, value in node.items():
            _strip_schema_keys(
                value,
                keys_to_remove,
                is_mapping_container=(not is_mapping_container and key in ("properties", "$defs", "definitions")),
            )
        return
    if isinstance(node, list):
        for item in node:
            _strip_schema_keys(item, keys_to_remove)


def _normalize_schema_node(node: object) -> None:
    if isinstance(node, dict):
        # Mutations happen before recursion so dict views are stable.
        if "oneOf" in node:
            node["anyOf"] = node.pop("oneOf")
        node.pop("discriminator", None)

        node_type = node.get("type")
        properties = node.get("properties")
        if node_type == "object" and isinstance(properties, dict):
            property_names = [str(name) for name in properties.keys()]
            node["required"] = property_names
            node.setdefault("additionalProperties", False)

        for value in node.values():
            _normalize_schema_node(value)
        return

    if isinstance(node, list):
        for value in node:
            _normalize_schema_node(value)
