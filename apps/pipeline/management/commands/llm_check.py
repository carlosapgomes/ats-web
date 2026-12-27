"""Operational smoke CLI for LLM provider configuration and stage connectivity.

Usage:
    uv run python manage.py llm_check --config-only
    uv run python manage.py llm_check
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from apps.pipeline import llm as pipeline_llm
from apps.pipeline.llm import LlmClient, LlmError, resolve_llm_provider, resolve_stage_model

_VALID_GEMINI_SERVICE_TIERS = frozenset({"", "standard", "flex"})
_VALID_GEMINI_THINKING_LEVELS = frozenset({"", "minimal", "low", "medium", "high"})
_STAGES: tuple[Literal["llm1", "llm2"], ...] = ("llm1", "llm2")

_PROBE_SYSTEM_PROMPT = "Responda apenas com um objeto JSON valido."
_PROBE_USER_PROMPT = "Smoke check operacional."


@dataclass(frozen=True)
class _LlmCheckConfig:
    provider: str
    models: dict[Literal["llm1", "llm2"], str]
    service_tier: str
    thinking_level: str


def _validate_config() -> _LlmCheckConfig:
    try:
        provider = resolve_llm_provider()
    except ValueError as exc:
        raise CommandError(str(exc)) from exc

    models: dict[Literal["llm1", "llm2"], str] = {}
    for stage in _STAGES:
        try:
            resolved = resolve_stage_model(stage, provider=provider)
        except ValueError as exc:
            raise CommandError(str(exc)) from exc
        if not resolved:
            raise CommandError(f"Modelo efetivo ausente para estágio {stage} (provider={provider}).")
        models[stage] = resolved

    if provider == "gemini":
        api_key = str(getattr(settings, "GEMINI_API_KEY", "") or getattr(settings, "GOOGLE_API_KEY", "") or "").strip()
        if not api_key:
            raise CommandError(
                "API key do provedor 'gemini' ausente (configure GEMINI_API_KEY_FILE, GEMINI_API_KEY ou GOOGLE_API_KEY)."
            )
        service_tier = str(getattr(settings, "GEMINI_SERVICE_TIER", "") or "").strip().lower()
        if service_tier not in _VALID_GEMINI_SERVICE_TIERS:
            raise CommandError(
                f"GEMINI_SERVICE_TIER inválido: {service_tier!r}. Valores aceitos: {sorted(_VALID_GEMINI_SERVICE_TIERS)}."
            )
        thinking_level = str(getattr(settings, "GEMINI_THINKING_LEVEL", "") or "").strip().lower()
        if thinking_level not in _VALID_GEMINI_THINKING_LEVELS:
            raise CommandError(
                "GEMINI_THINKING_LEVEL inválido: "
                f"{thinking_level!r}. Valores aceitos: {sorted(_VALID_GEMINI_THINKING_LEVELS)}."
            )
        timeout = getattr(settings, "GEMINI_STANDARD_TIMEOUT_SECONDS", 120)
        if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout <= 0:
            raise CommandError("GEMINI_STANDARD_TIMEOUT_SECONDS deve ser um inteiro positivo (> 0).")
        if service_tier == "flex":
            flex_timeout = getattr(settings, "GEMINI_FLEX_TIMEOUT_SECONDS", 420)
            if isinstance(flex_timeout, bool) or not isinstance(flex_timeout, int) or flex_timeout <= 0:
                raise CommandError("GEMINI_FLEX_TIMEOUT_SECONDS deve ser um inteiro positivo (> 0).")
        return _LlmCheckConfig(
            provider=provider,
            models=models,
            service_tier=service_tier,
            thinking_level=thinking_level,
        )

    openai_key = str(getattr(settings, "OPENAI_API_KEY", "") or "").strip()
    if not openai_key:
        raise CommandError("API key do provedor 'openai' ausente (configure OPENAI_API_KEY_FILE ou OPENAI_API_KEY).")

    return _LlmCheckConfig(
        provider=provider,
        models=models,
        service_tier="",
        thinking_level="",
    )


def _default_stage_client_factory(stage: Literal["llm1", "llm2"]) -> LlmClient:
    if stage == "llm1":
        return pipeline_llm.create_llm1_v4_client()
    return pipeline_llm.create_llm2_v4_client()


def _str_attr(obj: object, attr: str, fallback: str) -> str:
    value = getattr(obj, attr, None)
    if isinstance(value, str) and value.strip():
        return value.strip()
    return fallback


class Command(BaseCommand):
    help = "Valida configuração e conectividade dos estágios LLM (llm1/llm2) sem expor segredos."

    def __init__(
        self,
        *args: Any,
        client_factory: Callable[[Literal["llm1", "llm2"]], LlmClient] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self._client_factory = client_factory

    def add_arguments(self, parser: Any) -> None:
        parser.add_argument(
            "--config-only",
            action="store_true",
            help="Valida apenas provedor, modelos e presença de chave, sem chamadas HTTP.",
        )

    def handle(self, *args: Any, **options: Any) -> None:
        config = _validate_config()
        config_only = bool(options.get("config_only", False))

        if config_only:
            for stage in _STAGES:
                self.stdout.write(
                    f"{stage}: status=config_ok provider={config.provider} "
                    f"model={config.models[stage]} "
                    f"service_tier={config.service_tier or 'none'} "
                    f"thinking_level={config.thinking_level or 'none'}"
                )
            return

        factory = self._client_factory or _default_stage_client_factory
        for stage in _STAGES:
            stage_model = config.models[stage]
            try:
                client = factory(stage)
            except Exception as exc:
                raise CommandError(
                    f"Falha ao instanciar cliente para {stage} "
                    f"(provider={config.provider}, model={stage_model}, error={type(exc).__name__})."
                ) from exc

            reported_provider = _str_attr(client, "provider", config.provider)
            reported_model = _str_attr(client, "model", stage_model)
            reported_tier = _str_attr(client, "service_tier", config.service_tier)
            reported_thinking = _str_attr(client, "_thinking_level", config.thinking_level)

            started = time.perf_counter()
            try:
                response = client.complete(
                    system_prompt=_PROBE_SYSTEM_PROMPT,
                    user_prompt=_PROBE_USER_PROMPT,
                )
            except LlmError as exc:
                raise CommandError(
                    f"Probe {stage} falhou (provider={reported_provider}, model={reported_model}): {exc}"
                ) from exc
            except Exception as exc:
                raise CommandError(
                    f"Probe {stage} falhou (provider={reported_provider}, "
                    f"model={reported_model}, error={type(exc).__name__})."
                ) from exc
            latency_ms = (time.perf_counter() - started) * 1000.0

            if not isinstance(response, str) or not response.strip():
                raise CommandError(
                    f"Probe {stage} falhou (provider={reported_provider}, "
                    f"model={reported_model}, error=empty_response)."
                )

            self.stdout.write(
                f"{stage}: status=ok provider={reported_provider} model={reported_model} "
                f"service_tier={reported_tier or 'none'} "
                f"thinking_level={reported_thinking or 'none'} "
                f"latency_ms={latency_ms:.1f}"
            )
