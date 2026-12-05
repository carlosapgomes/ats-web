# Proposal: Falha por identidade ambígua informa o NIR com motivo acionável

**Change ID:** `identity-ambiguous-nir-notice`

**Tipo:** mini fix (1 slice vertical, 5 arquivos de código + testes)

**BASE_REF:** `97f7dc829ccbebb90e5df064a532ef932dd64c3b` (`main`, v0.12.0-rc.2, tree limpa em 2026-12-05)

## Why

Investigação de produção (`eon`, 2026-12-05, caso `d4c3eb31…`, registro 5146359):
o NIR enviou o mesmo documento **4 vezes** (3 dias, 4 usuários no total para 2
documentos) e o sistema só exibiu "✗ Falha no Processamento — Ocorreu uma falha
durante o processamento deste caso." A causa real era o guardão de privacidade
PI-09 (`PatientIdentityError`, sobrenome grafado "GAZAR" ×3 vs "GASPAR" ×1 no
cabeçalho), que roda **antes** do LLM1 — o caso nunca chega à reconciliação de
procedimento e, portanto, nunca vira revisão NIR (`EDA_SCOPE_GATED_MANUAL_REVIEW`).

No banco: **9/9** casos com `PIPELINE_FAILED/PatientIdentityError` (2 documentos:
5146359 nome divergente; 5145485 CNS com 14 dígitos) terminaram em `FAILED` com
`suggested_action={}` e foram fechados pelo admin com `reason_text="erro"`.
Reextração dos legados mostra **0,6%** dos documentos (22/3684) seriam `ambiguous`
sob as regras atuais — é um fluxo recorrente, não um caso isolado.

`_record_pipeline_failure` (`apps/pipeline/orchestrator.py`) grava
`PIPELINE_FAILED {error, error_code, stage}` e transiciona para `FAILED`, mas
**não popula `suggested_action`** — os presenters do intake/dashboard só exibem
motivo quando `suggested_action.decision == "manual_review_required"`.

## What Changes

**Slice único — aviso de revisão manual para identidade ambígua, sem mudança de FSM:**

* `apps/intake/patient_identity.py`: `PatientIdentityError` ganha atributo
  `identity_status` (default `None`), preenchido por `require_maskable`; novo
  helper puro `build_patient_identity_review_payload(*, name_resolved, cns_resolved)`
  que devolve o payload `manual_review_required` com `reason_code =
  patient_identity_ambiguous`, `reason_text` acionável (varia conforme o campo
  não resolvido) e `evidence` só com status/booleanos — **nunca valores** (PI-10/D8).
* `apps/pipeline/orchestrator.py::_record_pipeline_failure`: quando o erro carrega
  `identity_status == "ambiguous"` e o estado persistido é `LLM_STRUCT`/`LLM_SUGGEST`/`FAILED`,
  grava `fresh.suggested_action = <payload>` antes do `PIPELINE_FAILED` existente.
  Evento, `error_code`, transição `llm1_complete(success=False)` → `FAILED` e
  ausência de chamadas LLM permanecem **inalterados** (spec/D6 do change
  `mask-patient-identity-before-llm` preservada).
* `templates/intake/closed_case_detail.html`: ganha a branch
  `result_info.type == "manual_review_required"` (espelha `case_detail.html`) —
  hoje o card "Resultado Final" fica **vazio** após o fechamento administrativo,
  que é o desfecho de 100% dos casos observados.
* Presenters (`intake/views.py` detalhe e lista, `dashboard/views.py`),
  `case_detail.html`, elegibilidade de correção de tipo, FSM, migrations,
  prompts: **inalterados** — os presenters já antepõem `manual_review_required`
  ao status, e a correção de tipo exige `WAIT_R1_CLEANUP_THUMBS` + reason_code
  elegível, então um caso `FAILED` com `patient_identity_ambiguous` nunca
  recebe o card de correção.

## Decisões de design (sem `design.md` separado — mini fix)

* **D1 — Estado permanece `FAILED`.** A spec vigente diz "o caso vai para `FAILED`
  com evento `PIPELINE_FAILED` auditável" (D6 do change original). O NIR não
  consegue resolver identidade no aplicativo (não existe ação "confirmar
  identidade"); a correção é no documento de origem + reenvio. `FAILED` é
  verdadeiro e evita tocar a FSM. A alternativa (`scope_gate_bypass` →
  `WAIT_R1_CLEANUP_THUMBS`, como o gate de regulação) tem outra semântica
  ("bypass do LLM2 + NIR confirma recebimento") e exigiria ramificar o handler
  genérico de falha por tipo de erro — descartada.
* **D2 — Reuso do contrato `decision: manual_review_required` + reason_code novo.**
  `patient_identity_ambiguous` entra no mesmo formato do gate de regulação
  (`schema_version 1.1`, `language`, `decision`, `suggestion`, `reason_code`,
  `reason_text`, `evidence`). Toda a renderização existente (badge "⚠ Revisão
  Manual Obrigatória" + `reason_text`) passa a funcionar sem alteração. O
  reason_code **não** entra em `EXAM_TYPE_CORRECTION_ELIGIBLE_REASON_CODES`:
  trocar o tipo de exame não resolve identidade.
* **D3 — Escopo: apenas `ambiguous`.** É o único status observado (9/9) e o único
  em que o documento de origem é o problema. `failed` (exceção do parser) e
  `PatientIdentityLeakError` (guarda final encontrou identificador no prompt)
  são defeitos do sistema e permanecem falha genérica — sem aviso "corrija o
  documento" que seria enganoso.
* **D4 — `reason_text` acionável por campo.** Nome não resolvido → "grafias
  divergentes ou não reconhecidas no cabeçalho"; nome ok e CNS não resolvido →
  "CNS inválido ou divergente (deve ter 15 dígitos)". Cobre os dois padrões de
  produção sem alterar o parser (`PatientIdentity` já expõe `name`/`cns`).
* **D5 — Sem PHI em qualquer artefato.** Payload carrega só `identity_status`,
  `identity_name_resolved`, `identity_cns_resolved` (booleanos). Mensagem do
  evento e log não mudam (já são só status). Teste de guarda asserta que
  nome/CNS sintéticos não aparecem no JSON de `suggested_action`.
* **D6 — `closed_case_detail.html` recebe a branch.** Lacuna pré-existente
  (também afeta `invalid_regulation_report` fechado); entra no slice porque,
  sem ela, o motivo some exatamente no desfecho comum (fechamento admin).

## Non-goals

* Relaxar o fail-closed de identidade (CNS consistente com 14 dígitos,
* desempate por CNS): é decisão de privacidade (PI-09), requer ADR própria.
* Ação administrativa/NIR de "confirmar identidade" ou reprocessar sem reenvio.
* Mudar o rótulo do status `FAILED` ("Falha no processamento") nas filas.

## Impacto

* `apps/intake/patient_identity.py`, `apps/pipeline/orchestrator.py`,
  `templates/intake/closed_case_detail.html`
* Testes: `apps/pipeline/tests/test_patient_identity_boundary.py`,
  `apps/intake/tests/test_case_detail.py`
* Specs: delta em `procedure-neutral-analysis` (requisito novo)
* Produção: a partir do deploy, novos casos `ambiguous` mostram motivo no
  detalhe (NIR) e no dashboard (admin). Casos históricos não são retroativos
  (9 casos já `CLEANED`; backfill fora de escopo).
