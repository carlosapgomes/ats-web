# Tasks: harden-numeric-watermark-cleaning

## Estado

Planejamento criado; nenhum código alterado e nenhum slice implementado.
Proposta, design e delta spec sujeitos à revisão antes da execução.

## Implementação vertical

- [ ] **S1 — Limpeza estrutural 3+ preservando datas até a persistência.**
  Contract: `slices/slice-001-structural-cleaning.md`.
  Implementar somente após aprovação; RED → GREEN → REFACTOR, matriz de
  colisões/proteções, fronteira de páginas e teste de task com limpeza real.
  Blast radius previsto: `pdf_utils.py`, `test_pdf_utils.py` e
  `test_pdf_extraction_task.py`. Sem mudança do HMD.

## Aceitação e entrega pelo coordenador

- [ ] Revisar evidências R1–R7 e relatório; não aceitar apenas testes com mocks da limpeza.
- [ ] Conferir gates do AGENTS e `openspec validate ... --strict`.
- [ ] Registrar amostras verificadas somente por contagens/booleans e eventual ausência do exemplar de três dígitos.
- [ ] Atualizar status dos artefatos, gerar relatório, commit rastreável e push conforme AGENTS.
- [ ] Informar `REPORT_PATH` e parar; nenhuma mudança no HMD, reparação histórica ou novo slice sem autorização explícita.

## Handoff

O worker executa somente S1 e entrega evidências; o coordenador aceita,
atualiza este arquivo e realiza os passos Git/entrega. O design D1–D7 contém
todas as decisões necessárias e a matriz portável, sem depender de conversa
anterior. Se evidência real contradizer o contrato, retornar
`BLOCKED_NEEDS_DECISION` antes de ampliar a regra.

## Validação do planejamento

- `openspec validate harden-numeric-watermark-cleaning --strict --no-interactive`: passou.
- Artefatos proposal/spec/design/tasks completos; S1 segue pendente.
- Baseline sem alterações de código: ruff check/format e mypy passaram;
  `uv run pytest`: **4813 passed**, 1993 warnings preexistentes, 126,96 s.
  Isso não demonstra o comportamento novo, que ainda requer RED/GREEN.
- Relatório de planejamento: `/tmp/ats-web-harden-numeric-watermark-cleaning-planning-report.md`.

## Fora deste change

- Portar a regra para HMD (trabalho posterior, com revisão do wrapper/telemetria local).
- Reextrair PDFs históricos ou recalcular análises clínicas existentes.
- Classificação geométrica/OCR, biblioteca compartilhada ou telemetria nova.
