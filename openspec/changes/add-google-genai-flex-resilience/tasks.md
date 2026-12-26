# Tasks: Resiliência `flex` para `google-genai` (Gemini)

## 0. Preflight (uma vez por change)

- [ ] 0.1 Confirmar baseline verde no `BASE_REF=ce1f75e24adfb8f72b2c2746d98dffe4bd13afc9`
  antes de iniciar S1 (passar flags de intake como `false` no `pytest` se o
  `.env` local as habilitar).

## 1. Slices verticais (ordem executável)

- [x] S1 — Lease dedicada `worker_llm`, settings Flex fail-closed em produção e Docker Compose
  Contract: slices/slice-001-worker-llm-lease-and-flex-settings.md

- [x] S2 — Módulo puro `flex_retry.py` e `GoogleGenAIClient.with_overrides` com timeout por tier
  Contract: slices/slice-002-flex-retry-math-and-client-overrides.md

- [ ] S3 — Orquestrador Flex resiliente, checkpoint `LLM_SUGGEST`, `Schedule.ONCE` e eventos na trilha
  Contract: slices/slice-003-orchestrator-flex-resilience-and-checkpoint.md

- [ ] S4 — Recuperação de casos presos (`recover_stale_llm_cases` + management command)
  Contract: slices/slice-004-recover-stale-llm-cases.md

## 2. Gate final (uma vez após todos os slices)

- [ ] 2.1 Rodar quality gate completo (`uv run ruff check . && uv run ruff format --check . && uv run mypy . && uv run pytest`).
- [ ] 2.2 Rodar `uv run python manage.py makemigrations --check --dry-run` (zero migrations novas).
- [ ] 2.3 Rodar `openspec validate add-google-genai-flex-resilience --strict`.
- [ ] 2.4 Validar em staging/produção com `GEMINI_SERVICE_TIER=flex` e `manage.py llm_check --settings=config.settings.prod` (rollback: `GEMINI_SERVICE_TIER=standard`).
