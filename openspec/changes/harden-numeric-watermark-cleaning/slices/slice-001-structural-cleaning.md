# Slice 001 — Marca 3+ estrutural com preservação de datas até a persistência

## Identity / Objective

- **Change:** `harden-numeric-watermark-cleaning`.
- **Task:** S1 em `../tasks.md`.
- **Estado:** implementado e aceito em 2026-12-05 via `/slice-loop`, revisão 1 `OK` sem achados.
- **Entrega vertical:** relatório extraído → limpeza real 3+ por linhas →
  `Case.extracted_text` com datas/valores intactos → encaminhamento existente.

## Read first

- `AGENTS.md` e `PROJECT_CONTEXT.md`.
- `openspec/changes/harden-numeric-watermark-cleaning/proposal.md`.
- `openspec/changes/harden-numeric-watermark-cleaning/design.md`, D1–D7 e riscos.
- `openspec/changes/harden-numeric-watermark-cleaning/specs/numeric-watermark-cleaning/spec.md`.
- `apps/intake/pdf_utils.py`.
- `apps/intake/tasks.py`, especialmente `_do_extraction`.
- `apps/intake/tests/test_pdf_utils.py` e `test_pdf_extraction_task.py`.
- `apps/intake/tests/test_patient_identity.py` (regressão; sem alteração prevista).
- `tasks/quick-bugfix-watermark-numeric-token-heuristic.md` (histórico, não contrato novo).

O checkout HMD é referência opcional; todos os comportamentos obrigatórios
estão no design local. Follow the repository engineering policy in
`AGENTS.md` and preserve existing conventions. Prefer the smallest correct
change; avoid speculative abstraction and unrelated refactoring.

## Requirements / Planned evidence

| ID | Requisito observável | Evidência planejada |
| --- | --- | --- |
| R1 | Nomear 3+ ASCII apenas com ≥2 linhas elegíveis, cobrindo banda/solta/diagonal e 3/4/5/6/9 dígitos | Testes unitários parametrizados, incluindo negativo de banda única com 11 repetições |
| R2 | Preservar datas e números inline mesmo 11× e quando iguais à marca | Regressões das quatro formas de data de D6 e colisões com glicemia/protocolo |
| R3 | Proteger unitárias de quatro dígitos e após rótulo `:`, excluindo-as da contagem | Testes com ano fragmentado, token também em banda, rótulo com linha vazia e duas unitárias em que só uma é elegível |
| R4 | Preservar tupla, registro explícito/fallback, whitespace e consumidores | Caracterização dos padrões de registro; fallback controlado; normalização; suíte de identidade |
| R5 | Preservar fronteira explícita de páginas | Dublê sem newline final (RED) + PDF multipágina sintético gerado por PyMuPDF |
| R6 | Persistir resultado correto e seguir fluxo sem mock da limpeza | Teste da task consultando caso no banco: datas/registro/identidade/dias/estado/um enqueue |
| R7 | Sem HMD/dependência nova/migration/FSM/prompt/sweep por frequência | Inspeção do diff/imports e gates do projeto |

## Expected blast radius

Código e testes previstos (**três arquivos**):

1. `apps/intake/pdf_utils.py`: substituir heurística privada, atualizar
   docstrings e concatenar páginas com separador explícito.
2. `apps/intake/tests/test_pdf_utils.py`: regressões e caracterização.
3. `apps/intake/tests/test_pdf_extraction_task.py`: teste com limpeza real.

`tasks.py` é consumidor, não precisa mudar. Executar também a suíte de
identidade sem modificar suas regras. Expansão necessária deve ser
justificada no design/tasks antes de codar e no relatório, conforme AGENTS.

Superfícies sensíveis fora de escopo: regexes de registro, fallback,
anonimização, schemas/eventos, FSM, filas/decisão médica, settings, migrations,
OCR, geometria e o checkout HMD. Sem backfill ou reprocessamento de casos.

## Failing-before plan (TDD obrigatório)

Adicionar testes **antes** de mudar produção. Demonstrar falhas funcionais,
não erro de import/infraestrutura:

- `test_preserves_year_in_repeated_dates`: baseline remove ano após 11×.
- `test_preserves_inline_value_equal_to_watermark`: baseline remove valor clínico.
- `test_removes_three_digit_mark_from_two_eligible_lines`: baseline mantém
  marca com menos de onze ocorrências.
- `test_preserves_repeated_standalone_four_digit_year`: usar 11 unitárias;
  baseline apaga, o contrato novo preserva.
- `test_preserves_labeled_numeric_value_even_when_mark_is_named`: incluir
  11+ ocorrências totais; baseline também apaga o valor rotulado.
- `test_page_separator_without_provider_newline`: baseline funde páginas;
  assegurar duas bandas e texto clínico em dublê de documento.
- Teste da task de R6: baseline perde anos persistidos. Não substituir a
  função de limpeza para fabricar sucesso.

Nomes são sugestões; o relatório deve mapear nomes reais às falhas. Alguns
casos de caracterização já passam no baseline: não inventar RED para eles.
Em GREEN, não enfraquecer testes antigos de marcas 3+ ou >6 só para passar.
O teste antigo `test_preserves_numeric_token_repeated_exactly_ten_times`
usa linhas mistas e deve continuar verde; o limiar antigo não é mais regra.
Adicionar negativo estrutural de 11 frases, que também deve permanecer.

## Implementation constraints

- Implementar D1–D4 como funções coesas no módulo atual; não criar engine,
  pacote compartilhado ou catálogo clínico.
- Analisar proteção no **bruto**, antes da remoção do registro; nomear e
  remover com a mesma classificação de elegibilidade.
- Nunca usar regex global do token da marca para apagar conteúdo inline.
  A remoção de registro explícito existente permanece operação distinta.
- Quatro dígitos unitários são sempre protegidos, mas bandas de quatro
  dígitos continuam aceitas; não excluir globalmente qualquer token-ano.
- Não adicionar logs de texto/tokens/identidades nem copiar PDFs reais.
- Não trocar a normalização do ATS-web pelo early-return byte-idêntico do HMD.
- Não adicionar telemetria/dataclasses/eventos nesta entrega.

## Validation

### Focused validation

```bash
uv run pytest apps/intake/tests/test_pdf_utils.py
uv run pytest apps/intake/tests/test_pdf_extraction_task.py apps/intake/tests/test_patient_identity.py
```

Registrar RED → GREEN → REFACTOR. O teste de persistência deve deixar reais
limpeza, parser de identidade, dias em tela e gate; substituir enqueue
apenas para impedir execução externa. Usar banco de teste isolado e registrar
porta/settings efetivos se necessários, sem credenciais.

### Project-required gates

Executar todos os gates da seção 2 do `AGENTS.md`, além de:

```bash
openspec validate harden-numeric-watermark-cleaning --strict --no-interactive
```

### Runtime / verification evidence

- Fixture PDF gerada: extrator real → limpeza real, datas e marca 3+.
- Task real: persistência conferida no banco, nenhum LLM/rede.
- Amostras reais autorizadas, se disponíveis: somente verificação local,
  reportando booleans/contagens. Ausência da amostra de três dígitos deve
  ser declarada; não é permitido afirmar validação real desse exemplar.
- Se uma amostra contradiz D1–D3, não ajustar a heurística oportunisticamente:
  escalar com descrição anonimizada da estrutura, sem PHI.

## Acceptance criteria

- [x] R1: marcas estruturais 3+ removidas; frequência/banda única insuficientes.
- [x] R2: datas das quatro formas e números inline intactos mesmo 11×.
- [x] R3: proteções independem de nomeação; linhas protegidas não contam.
- [x] R4: assinatura/registro/fallback/whitespace e identidade sem regressão.
- [x] R5: PDF gerado passa; dublê garante separação sem newline do provedor.
- [x] R6: texto, registro, identidade, dias, estado e enqueue conferidos após persistência real.
- [x] R7: diff restrito ao contrato, sem dependência do HMD ou mudanças sensíveis.
- [x] RED funcional e GREEN documentados; focused/global gates executados.
- [x] Limitações de recall, amostras e recuperação histórica explicitadas.

Aceitação: 4855 testes no gate global; 111 no rerun focado do coordenador.
Revisão independente somente-leitura, uma rodada, zero mutação no snapshot.
Evidências: `/tmp/ats-web-watermark-slice-loop-b3bz5h8h/slice-001-delivery-report.md`.

## Escalation conditions

Parar com `BLOCKED_NEEDS_DECISION` se houver contradição de spec/design,
nova decisão de produto/arquitetura/privacidade, alteração de persistência,
FSM, regex de registro ou contrato público não prevista, expansão material
do escopo, falso positivo em amostra legítima ou necessidade de geometria.
Não prometer robustez para tabelas sem contexto ou recuperar anos apenas
reexecutando o LLM. Infraestrutura indisponível não equivale a GREEN.

## Evidence report

`REPORT_PATH=/tmp/sirhosp-slice-001-report.md`

Incluir status `READY_FOR_REVIEW` ou `BLOCKED_NEEDS_DECISION`, change ID,
requirements → evidence, arquivos, RED e GREEN, comandos/exit status,
evidência de PDF/task, expansão de blast radius, riscos/limitações e decisões
pendentes. Incluir snippets antes/depois sintéticos conforme `AGENTS.md`,
sem dados reais. Não sobrescrever relatório preexistente de outro change:
se o caminho estiver ocupado, usar sufixo `-harden-numeric-watermark-cleaning`
e informar o caminho efetivo.

## Worker handoff / Prompt de reentrada

```text
Implement ONLY slice 001 of harden-numeric-watermark-cleaning after approval.
Read AGENTS.md, PROJECT_CONTEXT.md and the Read first references above.
Treat the local proposal/design/spec/slice as the implementation contract;
do not depend on prior conversation or the HMD checkout.
Follow the repository engineering policy, produce functional RED evidence,
implement the smallest correct change, run focused and project gates,
and produce the evidence report with synthetic before/after snippets.
If a new decision is needed, stop with BLOCKED_NEEDS_DECISION and evidence.
Otherwise finish with READY_FOR_REVIEW and REPORT_PATH=<actual path>.
Do not update tasks.md, commit, push, merge, archive or start another slice;
the coordinating session owns acceptance and delivery steps required by AGENTS.md.
```
