# Tasks: Aviso de revisão manual para identidade ambígua

## 0. Preflight (uma vez por change)

- [x] 0.1 Tree limpa; branch `feature/identity-ambiguous-nir-notice` a partir de
  `BASE_REF=97f7dc829ccbebb90e5df064a532ef932dd64c3b` (`main` v0.12.0-rc.2);
  banco de teste `ats-web-test-db-1` Up healthy.
- [x] 0.2 Baseline `uv run pytest` em `BASE_REF`: **4855 passed**, exit 0 (135s).

## 1. Slices verticais (ordem executável)

- [x] Slice 001 — Identidade ambígua publica aviso de revisão manual (payload + handler + template fechado)
  Contract: `slices/slice-001-identity-ambiguous-notice.md`
  *(2026-12-05: RED 3 failed / 2 passed (guardas de caracterização) → GREEN 5 passed;
  diff restrito a 3 arquivos de código + 2 de teste; sem mudança de FSM.)*

## 2. Gate final (uma vez após o slice)

- [x] 2.1 Quality gate do `AGENTS.md`: `ruff check` ok · `ruff format --check` ok (312 files) ·
  `mypy` ok (344 files) · `pytest` **4860 passed** (= baseline 4855 + 5 novos), exit 0 (124s).
- [x] 2.2 `openspec validate identity-ambiguous-nir-notice` → valid, sem warnings;
  `openspec validate --changes` → 10 passed.
- [x] 2.3 Commit rastreável + push da branch; relatório do slice em `/tmp/slice-001-identity-ambiguous-notice-report.md`.
