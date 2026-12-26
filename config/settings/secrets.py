"""Helpers for reading secrets from environment variables or *_FILE paths."""

from __future__ import annotations

import os
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured


def _environment_or_file(name: str, default: str | None = None) -> str:
    """Read *name* from the environment or, as a fallback, from ``{name}_FILE``.

    File-based secrets take precedence over environment variables and fail
    closed with ``ImproperlyConfigured`` when unreadable or empty.
    """
    file_path = os.environ.get(f"{name}_FILE")
    if file_path:
        try:
            secret = Path(file_path).read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise ImproperlyConfigured(f"Não foi possível ler o segredo em {file_path}.") from exc
        if not secret:
            raise ImproperlyConfigured(f"O arquivo indicado por {name}_FILE está vazio.")
        return secret

    value = os.environ.get(name)
    if value:
        return value

    if default is not None:
        return default

    return ""
