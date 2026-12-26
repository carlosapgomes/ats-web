# Tasks: Provedor `google-genai` (Gemini) em modo `standard`

## 0. Preflight (uma vez por change)

- [x] 0.1 Pré-check real contra `gemini-helium` com `google-genai==3.12.0` concluído
  (confirmou necessidade de stripping de `pattern`/`minLength`/`maxLength`/`minItems`/`maxItems`
  e ganho de latência com `thinking_level=low`: LLM1 `22.13s → 7.26s`, LLM2 `2.23s`).
- [ ] 0.2 Confirmar baseline verde no `BASE_REF=215c601c7e58a048459ffc3cdbafa1d63555ffa4`
  antes de iniciar S1 (`uv run ruff check . && uv run ruff format --check . && uv run mypy . && uv run pytest`).

## 1. Slices verticais (ordem executável)

- [x] S1 — Cliente `GoogleGenAIClient`, erros `LlmError` (`httpx`/`httpx2`), normalizador Gemini V4 e factories unificadas
  Contract: slices/slice-001-gemini-client-and-schema-normalizer.md

- [x] S2 — Segredos `*_FILE` compartilhados, settings fail-closed em produção e Docker Compose
  Contract: slices/slice-002-settings-fail-closed-and-compose.md

- [x] S3 — Metadados técnicos `Case.llm_execution_metadata`, payloads `LLM1_OK`/`LLM2_OK` e comando `manage.py llm_check`
  Contract: slices/slice-003-execution-metadata-and-llm-check.md

## 2. Gate final (uma vez após todos os slices)

- [ ] 2.1 Rodar quality gate completo (`uv run ruff check . && uv run ruff format --check . && uv run mypy . && uv run pytest`).
- [ ] 2.2 Rodar `uv run python manage.py makemigrations --check --dry-run`.
- [ ] 2.3 Rodar `openspec validate add-google-genai-standard-provider --strict`.
- [ ] 2.4 Validar em staging/produção com `manage.py llm_check --settings=config.settings.prod` antes de ativar `LLM_PROVIDER=gemini` (rollback: `LLM_PROVIDER=openai`).
