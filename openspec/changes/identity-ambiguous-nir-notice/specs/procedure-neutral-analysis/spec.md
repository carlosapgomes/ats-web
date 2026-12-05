# procedure-neutral-analysis Delta

## Purpose

Fechar a lacuna de UX do fail-closed de identidade (change
`mask-patient-identity-before-llm`, D6/PI-09): o pipeline bloqueia corretamente
o envio ao LLM quando a identidade é ambígua, mas o NIR só via "Falha no
Processamento" genérica — sem motivo, sem orientação — e reenviava o mesmo
documento (9/9 casos de produção, 2 documentos, 4 usuários). Este delta exige
que a falha por identidade ambígua publique um aviso de revisão manual com
motivo acionável, sem alterar o desfecho `FAILED` nem tocar a FSM.

## ADDED Requirements

### Requirement: Identidade ambígua publica aviso de revisão manual com motivo acionável

Quando o pipeline falha por identidade ambígua (`PatientIdentityError`), o sistema
MUST gravar em `Case.suggested_action` um aviso `manual_review_required` com
`reason_code = patient_identity_ambiguous` e `reason_text` orientando o NIR a corrigir
o documento e reenviar, sem nome, nome social ou CNS no payload. O caso MUST permanecer
em `FAILED` com `PIPELINE_FAILED` auditável e sem chamada LLM, e o motivo MUST
permanecer visível no detalhe, inclusive após encerramento administrativo.

#### Scenario: Nome divergente no cabeçalho publica aviso orientando o NIR

- **GIVEN** cabeçalho com o nome do paciente grafado de formas diferentes
- **WHEN** o pipeline inicia e `require_maskable` levanta `PatientIdentityError`
- **THEN** nenhuma chamada LLM é feita
- **AND** o caso vai para `FAILED` com evento `PIPELINE_FAILED` (`error_code = PatientIdentityError`)
- **AND** `suggested_action.decision == "manual_review_required"`
- **AND** `suggested_action.reason_code == "patient_identity_ambiguous"`
- **AND** `suggested_action.reason_text` menciona o nome do paciente e orienta corrigir o documento e reenviar
- **AND** nenhum valor de nome/CNS aparece no payload.

#### Scenario: CNS inválido publica aviso apontando o campo CNS

- **GIVEN** cabeçalho com nome consistente e CNS com quantidade de dígitos diferente de 15
- **WHEN** o pipeline falha por identidade ambígua
- **THEN** `suggested_action.reason_text` menciona o CNS e a exigência de 15 dígitos
- **AND** `evidence.identity_name_resolved` é verdadeiro e `evidence.identity_cns_resolved` é falso.

#### Scenario: Falha genérica não publica aviso de identidade

- **GIVEN** falha de pipeline por outra causa (ex.: resposta do LLM1 inválida)
- **WHEN** `_record_pipeline_failure` executa
- **THEN** `suggested_action` permanece vazio/inalterado
- **AND** nenhum `reason_code` de identidade é publicado.

#### Scenario: Aviso não habilita correção de tipo de exame

- **GIVEN** caso `FAILED` com `reason_code = patient_identity_ambiguous`
- **WHEN** o NIR abre o detalhe
- **THEN** o motivo é exibido como Revisão Manual Obrigatória
- **AND** nenhuma ação de correção de tipo de exame é oferecida.

#### Scenario: Motivo sobrevive ao encerramento administrativo

- **GIVEN** caso `FAILED` com aviso de identidade ambígua encerrado administrativamente (`CLEANED`)
- **WHEN** o NIR abre o detalhe do caso encerrado
- **THEN** o card Resultado Final exibe "Revisão Manual Obrigatória" e o `reason_text`
  (card não fica vazio).
