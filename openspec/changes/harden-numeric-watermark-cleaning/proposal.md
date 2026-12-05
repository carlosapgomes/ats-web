# Proposal: Limpeza estrutural de marca d'água numérica sem perda de datas

## Why

O ATS-web remove globalmente qualquer token numérico ASCII de 3+ dígitos com
11+ ocorrências (`apps/intake/pdf_utils.py`). Fronteiras `\b` também delimitam
o ano em `15/09/2026`: onze datas com o mesmo ano fazem todas perderem o ano.
O mesmo problema atinge valores clínicos repetidos, como `Glicemia 321 mg/dL`.
A reprodução foi feita com entradas sintéticas e as funções reais, sem LLM.

O suporte a 3+ dígitos é uma necessidade real informada pelo usuário: houve
um relatório com marca de três dígitos. Não deve ser revertido para 5–6.
CHD/ATS-web e HMD recebem o mesmo layout SESAB. O HMD já reconhece linhas
inteiramente numéricas repetidas e evita varrer números clínicos inline;
aqui aproveitamos esse princípio, sem importar sua restrição de 5–6 dígitos.

## What Changes

- **BREAKING (heurística interna):** frequência global deixa de autorizar
  remoção. Um token de **3+ dígitos, sem teto**, é nomeado por pelo menos
  duas linhas elegíveis contendo somente repetições dele (1..N por linha).
- Descartar apenas linhas elegíveis dos tokens nomeados; nunca varrer suas
  ocorrências inline. A remoção explícita do número de ocorrência continua
  sendo uma operação separada, com o contrato atual do ATS-web.
- Proteger linhas numéricas unitárias de quatro dígitos (possível ano),
  inclusive se o token tiver sido nomeado em outras linhas. Proteger também
  valor unitário imediatamente após rótulo terminado em `:`. Essas linhas
  não contam como evidência nem são removidas pela heurística.
- Preservar assinatura/retorno, registro explícito/fallback, normalização,
  identidade local e extração de dias em tela. Tornar explícita a separação
  de páginas para não fundir linhas de marca.
- Acrescentar testes unitários e um teste do caminho real de extração até
  `Case.extracted_text`, sem mock da limpeza e sem chamadas LLM.
- Documentar o contrato portável e a matriz de casos para posterior adoção
  no HMD; **não alterar o outro repositório nesta change**.

## Capabilities

### New Capabilities

- `numeric-watermark-cleaning`: identificação estrutural conservadora de
  marcas 3+, preservação de datas/valores clínicos e compatibilidade da
  entrada do pipeline no ATS-web.

### Modified Capabilities

Nenhuma spec canônica existente descreve esta heurística. A nova capability
complementa o intake, sem alterar contratos de procedimentos ou LLM.

## Impact

- Superfície de execução prevista: `apps/intake/pdf_utils.py`.
- Testes previstos: `apps/intake/tests/test_pdf_utils.py` e
  `apps/intake/tests/test_pdf_extraction_task.py`.
- Consumidores preservados: `apps/intake/tasks.py`, parser de identidade,
  gate de regulação e pipeline. Sem dependência nova, migration, alteração
  de FSM, prompt, evento ou schema LLM.
- Um único slice vertical: texto/PDF → limpeza real → persistência e
  encaminhamento existentes. Plano em `tasks.md` e `slices/slice-001-structural-cleaning.md`.

## Risk Assessment

**PROFISSIONAL / FEATURE, risco moderado; design obrigatório.** Análise manual
ESAA: texto persistido é afetado (1), contexto de dados sensíveis (1) e
integridade de entrada de sistema de saúde (1). Sem mudança de arquitetura,
controle de acesso ou modelo de dados. A mudança não deve ser tratada como
QUICK: a correção anterior foi estreita e deixou uma classe de corrupção
clínica sem guarda.

Precisão prevalece sobre recall: marca ambígua pode permanecer, mas não se
amplia a remoção para resolver isso sem evidência e revisão do contrato.
Casos já extraídos não são reparados automaticamente. Deploy/rollback e
limitações estão no design.

## References

- Origem: commit `d71e059` e `tasks/quick-bugfix-watermark-numeric-token-heuristic.md`.
- Baseline desta proposta: `bf0b65074c16b3c5f9cb46d691c12210161e3d5b`.
- Referência somente-leitura: `/projects/dev/hmd/apps/intake/pdf_utils.py`
  e `openspec/changes/archive/2026-11-17-watermark-strip-hardening/` nesse
  repositório. Não são dependências necessárias para implementar: o
  contrato completo está nos artefatos locais desta change.

## Status

S1 implementado e aceito em 2026-12-05 via `/slice-loop`, com uma revisão
independente (`Merge verdict: OK`, sem achados), gate global de 4855 testes
e rerun focado do coordenador de 111 testes. Worker
`opencode-go/deepseek-v4.1-flash:max`; reviewer
`openai-codex/gpt-6.1-terra:high`. Detalhes e evidências em `tasks.md`.

O relatório excepcional de três dígitos não foi inspecionado; sua
necessidade é coberta por fixtures sintéticas, sem afirmar validação real
desse exemplar. Sem mudança no HMD, reparação histórica, archive ou deploy.
