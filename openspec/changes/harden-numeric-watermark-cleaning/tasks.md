# Tasks: harden-numeric-watermark-cleaning

## Estado

S1 implementado e aceito via `/slice-loop` em 2026-12-05, com uma rodada de
revisão independente (`Merge verdict: OK`, nenhum achado). Worker:
`opencode-go/deepseek-v4.1-flash:max`; reviewer:
`openai-codex/gpt-6.1-terra:high`. Nenhuma alteração no HMD ou reparação histórica.

## Implementação vertical

- [x] **S1 — Limpeza estrutural 3+ preservando datas até a persistência.**
  Contract: `slices/slice-001-structural-cleaning.md`.
  Autorizado pelo usuário via `/slice-loop`; RED → GREEN → REFACTOR concluído,
  incluindo colisões/proteções, fronteira de páginas e task com limpeza real.
  Blast radius previsto: `pdf_utils.py`, `test_pdf_utils.py` e
  `test_pdf_extraction_task.py`. Sem mudança do HMD.

## Aceitação e entrega pelo coordenador

- [x] Revisar evidências R1–R7 e relatório; limpeza/gate/parser reais no teste de persistência.
- [x] Conferir gates do AGENTS e `openspec validate ... --strict`.
- [x] Registrar ausência do exemplar real de três dígitos; fixtures/PDFs exclusivamente sintéticos.
- [x] Atualizar status dos artefatos e gerar relatório de entrega.
- [x] Entrega Git pelo coordenador conforme AGENTS; hash/resultado de commit e push registrados no relatório externo.
- [x] Encerrar S1 sem iniciar outro slice, alterar HMD ou reparar histórico.

## Handoff

O worker executa somente S1 e entrega evidências; o coordenador aceita,
atualiza este arquivo e realiza os passos Git/entrega. O design D1–D7 contém
todas as decisões necessárias e a matriz portável, sem depender de conversa
anterior. Se evidência real contradizer o contrato, retornar
`BLOCKED_NEEDS_DECISION` antes de ampliar a regra.

## Validação do planejamento

- `openspec validate harden-numeric-watermark-cleaning --strict --no-interactive`: passou.
- Na preparação, artefatos proposal/spec/design/tasks completos; S1 ainda pendente naquela etapa.
- Baseline sem alterações de código: ruff check/format e mypy passaram;
  `uv run pytest`: **4813 passed**, 1993 warnings preexistentes, 126,96 s.
  Isso não demonstra o comportamento novo, que ainda requer RED/GREEN.
- Relatório de planejamento: `/tmp/ats-web-harden-numeric-watermark-cleaning-planning-report.md`.

## Evidências da implementação e aceitação

- RED real: 27 falhas unitárias + 1 falha de persistência; SHA de produção
  igual ao baseline no RED e diff inicial somente de testes preservados.
- GREEN focado: 59 testes PDF + 52 testes task/identidade; nova execução do
  coordenador: **111 passed**, sobre os mesmos hashes da implementação.
- Gate global: ruff check/format, mypy e OpenSpec estrito passaram;
  `uv run pytest`: **4855 passed**, 1993 warnings, 120,26 s (+42 testes).
- Revisão 1: `Merge verdict: OK`, sem P0/P1/P2; comparação de fingerprints
  pré/pós-revisão confirmou zero mutação de arquivos, HEAD ou índice.
- Evidências/estado do controller:
  `/tmp/ats-web-watermark-slice-loop-b3bz5h8h/controller-state.json`.
- Relatório de entrega:
  `/tmp/ats-web-watermark-slice-loop-b3bz5h8h/slice-001-delivery-report.md`.
- Implementação/review:
  `/tmp/ats-web-watermark-slice-loop-b3bz5h8h/slices/slice-001/implementation-1.md`
  e `review-1.md` nesse mesmo diretório.
- Bookkeeping pós-aceite também atualiza status da proposal e do contrato de
  S1; expansão apenas documental, sem mudança do conteúdo de código testado.

## Fora deste change

- Portar a regra para HMD (trabalho posterior, com revisão do wrapper/telemetria local).
- Reextrair PDFs históricos ou recalcular análises clínicas existentes.
- Classificação geométrica/OCR, biblioteca compartilhada ou telemetria nova.
