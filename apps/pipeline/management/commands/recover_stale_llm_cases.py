"""Management command to re-enqueue stale LLM_STRUCT / LLM_SUGGEST cases.

Usage:
    uv run python manage.py recover_stale_llm_cases --settings=config.settings.dev
"""

from __future__ import annotations

from typing import Any

from django.core.management.base import BaseCommand

from apps.pipeline.tasks import recover_stale_llm_cases


class Command(BaseCommand):
    help = "Re-enfileira casos presos em LLM_STRUCT ou LLM_SUGGEST sem lock ou schedule pendente."

    def handle(self, *args: Any, **options: Any) -> None:
        recovered_ids = recover_stale_llm_cases()
        self.stdout.write(f"recovered={len(recovered_ids)}")
        for case_id in recovered_ids:
            self.stdout.write(f"  requeued={case_id}")
