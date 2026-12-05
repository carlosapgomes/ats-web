# Slice 001 — Identidade ambígua publica aviso de revisão manual

**Change:** `identity-ambiguous-nir-notice` · **Vertical:** sim (pipeline → presenter → template → NIR) · **Arquivos de código:** 3 (+2 de teste)

## Handoff para implementador LLM com contexto zero

Monolito Django 5.2 SSR (sem REST/SPA), django-fsm, django-q2, Bootstrap 5.3.
Leia antes de editar: `AGENTS.md`, `PROJECT_CONTEXT.md`,
`openspec/changes/identity-ambiguous-nir-notice/proposal.md` (decisões D1–D6) e
`openspec/changes/mask-patient-identity-before-llm/design.md` (D6/PI-09/D8).

### Estado técnico atual

1. `apps/intake/patient_identity.py` — `require_maskable(identity)` levanta
   `PatientIdentityError("Identidade do paciente não mascarável (status=…); envio ao LLM bloqueado.")`
   quando `identity.status in ("ambiguous", "failed")`. A classe é `RuntimeError` puro.
2. `apps/pipeline/orchestrator.py::_record_pipeline_failure` (transação com
   `select_for_update`) grava `PIPELINE_FAILED {error, error_code, stage}` e
   transiciona `LLM_STRUCT → FAILED` via `llm1_complete(success=False)`.
   **Não grava `suggested_action`.**
3. Presenters (`apps/intake/views.py` ~L934 e ~L2018; `apps/dashboard/views.py`
   ~L438 e ~L1175) checam `suggested_action.decision == "manual_review_required"`
   **antes** do status → já renderizam "⚠ Revisão Manual Obrigatória" + `reason_text`.
4. `templates/intake/case_detail.html` tem a branch `manual_review_required`;
   `templates/intake/closed_case_detail.html` **não tem** (card vazio após fechamento admin).
5. Correção de tipo (`apps/intake/services.py` ~L397) exige `status ==
   WAIT_R1_CLEANUP_THUMBS` + reason_code ∈ `EXAM_TYPE_CORRECTION_ELIGIBLE_REASON_CODES`.

### Correção esperada

**A. `apps/intake/patient_identity.py`**
- `PatientIdentityError`: adicionar atributos de classe `identity_status: str | None = None`,
  `identity_name_resolved: bool = False`, `identity_cns_resolved: bool = False`.
- `require_maskable`: criar a exceção, atribuir `error.identity_status = identity.status`,
  `error.identity_name_resolved = identity.name is not None`,
  `error.identity_cns_resolved = identity.cns is not None`, então `raise error`.
  Mensagem inalterada (compat grep). **Só booleanos/status na exceção — nunca valores**
  (PI-10/D8). Os booleanos vêm do `PatientIdentity` em memória porque, no
  fixture e em casos legados, os campos `patient_identity_*` ainda não estão
  persistidos quando a falha ocorre (a derivação em `_resolve_patient_identity`
  só é salva pelos saves seguintes do pipeline, que não acontecem).
- Novo constante `PATIENT_IDENTITY_AMBIGUOUS_REASON_CODE = "patient_identity_ambiguous"`.
- Novo helper puro `build_patient_identity_review_payload(*, name_resolved: bool, cns_resolved: bool) -> dict[str, object]`
  devolvendo:
  ```python
  {
      "schema_version": "1.1",
      "language": "pt-BR",
      "decision": "manual_review_required",
      "suggestion": "manual_review_required",
      "reason_code": "patient_identity_ambiguous",
      "reason_text": <ver abaixo>,
      "evidence": {
          "identity_status": "ambiguous",
          "identity_name_resolved": name_resolved,
          "identity_cns_resolved": cns_resolved,
      },
  }
  ```
  `reason_text` (pt-BR, sem valores): prefixo comum "Identidade do paciente não
  determinada com segurança no documento. Por privacidade, a análise automática
  não foi executada." + detalhe por campo: se `not name_resolved` → "O nome do
  paciente aparece de formas diferentes ou não foi reconhecido no cabeçalho.";
  elif `not cns_resolved` → "O CNS do paciente está inválido ou divergente no
  cabeçalho (deve ter 15 dígitos)."; fecho comum "Corrija o documento de origem
  e envie novamente; este caso pode ser encerrado."

**B. `apps/pipeline/orchestrator.py::_record_pipeline_failure`**
- Após `fresh = Case.objects.select_for_update().get(...)`, se
  `getattr(error, "identity_status", None) == "ambiguous"` **e**
  `persisted_status in (LLM_STRUCT, LLM_SUGGEST, FAILED)`, atribuir
  `fresh.suggested_action = build_patient_identity_review_payload(
  name_resolved=bool(getattr(error, "identity_name_resolved", False)),
  cns_resolved=bool(getattr(error, "identity_cns_resolved", False)))`.
- Nada mais muda: evento, `error_code`, transição e `raise error` final ficam iguais.

**C. `templates/intake/closed_case_detail.html`** — inserir antes da branch `failed`:
```django
  {% elif result_info.type == "manual_review_required" %}
    <div class="d-flex align-items-center gap-3 mb-3">
      <span class="badge bg-warning text-dark fs-6 px-3 py-2">⚠ Revisão Manual Obrigatória</span>
    </div>
    <p class="mb-0">{{ result_info.reason_text }}</p>
```

### TDD — testes RED antes do código

**D. `apps/pipeline/tests/test_patient_identity_boundary.py`** (padrão do
`test_ambiguous_identity_blocks_without_llm_call` existente; nomes/CNS sintéticos):
1. `test_ambiguous_identity_publishes_manual_review_notice_for_nir` — texto com
   nome divergente (padrão do teste existente); após `run_pipeline`:
   `status == FAILED`, `client.calls == []`, `suggested_action["decision"] == "manual_review_required"`,
   `reason_code == "patient_identity_ambiguous"`, `"nome" in reason_text.lower()`,
   `"corrija" in reason_text.lower()`, `NAME not in json.dumps(suggested_action)`,
   `"Outra Pessoa Teste" not in json.dumps(...)`, `CNS not in json.dumps(...)`,
   evento `PIPELINE_FAILED` presente com `error_code == "PatientIdentityError"`.
2. `test_ambiguous_cns_notice_points_to_cns_field` — `HEADER_TEXT` com CNS de 14
   dígitos; `reason_text` contém "CNS" e "15"; `evidence.identity_name_resolved is True`,
   `evidence.identity_cns_resolved is False`.
3. `test_generic_failure_does_not_publish_identity_notice` — cliente LLM1 devolve
   `"not json"`; `status == FAILED` e `suggested_action` vazio/`None`.

**E. `apps/intake/tests/test_case_detail.py`** (padrão de `test_scope_gated_unknown_shows_manual_review_badge`):
4. `test_failed_identity_ambiguous_shows_manual_review_notice` — `Case.objects.create(status=FAILED, suggested_action=<payload D>)`;
   GET `intake:case_detail` → 200, contém "Revisão Manual Obrigatória" e o `reason_text`;
   **não** contém "Corrigir tipo"/botão de correção (assertar ausência do texto do botão usado em `test_scope_gated_has_confirm_button` — verificar o seletor real antes).
5. `test_closed_identity_ambiguous_keeps_manual_review_notice` — mesmo payload,
   `status=CLEANED`; GET `intake:closed_case_detail` → contém "Revisão Manual Obrigatória" e o `reason_text` (RED hoje: branch inexistente).

### Critérios de sucesso

- 5 testes novos passam; nenhum teste existente quebra.
- `git diff --stat` restrito a: `patient_identity.py`, `orchestrator.py`, `closed_case_detail.html`, 2 arquivos de teste (+ artefatos `openspec/`).
- Nenhum valor de nome/CNS em `suggested_action`, evento ou log (teste de guarda).
- `EXAM_TYPE_CORRECTION_ELIGIBLE_REASON_CODES` inalterado.

### Gates de autoavaliação

```bash
uv run pytest apps/pipeline/tests/test_patient_identity_boundary.py apps/intake/tests/test_case_detail.py -q
uv run ruff check . && uv run ruff format --check . && uv run mypy .
uv run pytest            # total ≥ baseline
openspec validate identity-ambiguous-nir-notice
git status --short
```
