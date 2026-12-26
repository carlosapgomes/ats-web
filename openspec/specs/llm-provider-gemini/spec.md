# llm-provider-gemini Specification

## Purpose
Permitir que o pipeline v4 do `ats-web` utilize o SDK oficial `google-genai`
(Gemini) em modo `standard` como segundo provedor de inferência, mantendo
retrocompatibilidade total com `openai` (incluindo `OPENAI_BASE_URL`/OpenRouter),
validação fail-closed em produção, classificação tipada de erros sem vazamento
de PHI e smoke operacional via CLI.

## Requirements

### Requirement: Seleção de provedor e precedência de modelos por estágio

O sistema MUST selecionar o provedor LLM ativo a partir de `LLM_PROVIDER`
(`"openai"` ou `"gemini"`), com `"openai"` como padrão retrocompatível, e
resolver o modelo efetivo de cada estágio (`llm1`/`llm2`) em um único ponto
centralizado (`resolve_llm_provider` e `resolve_stage_model`), dando
precedência a `LLM1_MODEL`/`LLM2_MODEL` sobre `GEMINI_MODEL`/`OPENAI_MODEL`.

#### Scenario: Padrão retrocompatível permanece OpenAI

- **GIVEN** `LLM_PROVIDER` não está definido (ou vale `"openai"`)
- **WHEN** `orchestrator.run_pipeline` cria clientes sem injeção
- **THEN** as factories `create_llm1_v4_client` e `create_llm2_v4_client` criam clientes OpenAI
- **AND** `resolve_stage_model("llm1")` retorna `LLM1_MODEL` quando preenchido, ou `OPENAI_MODEL` caso contrário.

#### Scenario: Provedor Gemini respeita precedência por estágio

- **GIVEN** `LLM_PROVIDER="gemini"`, `GEMINI_MODEL="gemini-helium"` e `LLM1_MODEL="gemini-pro-stage"`
- **WHEN** `resolve_stage_model` é chamado para `"llm1"` e `"llm2"`
- **THEN** `"llm1"` resolve para `"gemini-pro-stage"`
- **AND** `"llm2"` resolve para `"gemini-helium"`.

### Requirement: Cliente `GoogleGenAIClient` com Structured Output V4 normalizado

O sistema MUST implementar `GoogleGenAIClient` sobre `google-genai==3.12.0`
usando `response_mime_type="application/json"` e `response_json_schema`
normalizado para Gemini, timeout em milissegundos e `thinking_config` opcional,
preservando a validação estrita local em Pydantic v4.

#### Scenario: Schema v4 enviado ao Gemini remove apenas constraints que explodem estados

- **GIVEN** `Llm1ResponseV4.model_json_schema()` ou `Llm2ResponseV4.model_json_schema()`
- **WHEN** o cliente Gemini constrói `GenerateContentConfig`
- **THEN** `response_json_schema` não contém `pattern`, `minLength`, `maxLength`, `minItems`, `maxItems`, `oneOf` ou `discriminator`
- **AND** `response_schema` (objeto Pydantic direto) não é utilizado
- **AND** `additionalProperties`, `minimum` e `maximum` são preservados.

#### Scenario: Timeout em milissegundos e `thinking_level` opcional

- **GIVEN** `LLM_PROVIDER="gemini"`, `GEMINI_STANDARD_TIMEOUT_SECONDS=120` e `GEMINI_THINKING_LEVEL="low"`
- **WHEN** o cliente é instanciado e `complete()` é chamado
- **THEN** `genai.Client` recebe `http_options={"timeout": 120000}`
- **AND** `GenerateContentConfig` inclui `thinking_config` com `ThinkingLevel.LOW`
- **AND** quando `GEMINI_THINKING_LEVEL=""`, `thinking_config` é omitido.

### Requirement: Classificação tipada de erros (`LlmError`) sem vazamento de PHI

O sistema MUST classificar erros de transporte e API dos provedores em
`LlmError(kind, transient, status_code, error_code)` com mensagens estritamente
técnicas (sem corpo HTTP bruto nem texto clínico), capturando tanto `httpx`
quanto `httpx2` e `google.genai.errors.APIError` no provedor Gemini, e
alinhando `OpenAiLlmClient` aos mesmos contratos de erro.

#### Scenario: Matriz de erros Gemini e exceções `httpx`/`httpx2`

- **GIVEN** chamadas ao `GoogleGenAIClient` falhando com diferentes exceções
- **WHEN** `map_google_genai_error` converte o erro
- **THEN** `APIError(401/403)` vira `kind="auth"`, `transient=False`
- **AND** `APIError(429)` vira `kind="rate_limit"`, `transient=True`
- **AND** `APIError(500/502/503/504)` vira `kind="other"`, `transient=True`
- **AND** `APIError(400)` vira `kind="other"`, `transient=False`
- **AND** `TimeoutError`, `httpx.TimeoutException` e `httpx2.TimeoutException` viram `kind="timeout"`, `transient=True`
- **AND** `httpx.TransportError` e `httpx2.TransportError` viram `kind="network"`, `transient=True`
- **AND** resposta vazia vira `kind="invalid_response"`, `transient=False`
- **AND** a mensagem do `LlmError` nunca contém o texto bruto da exceção original.

### Requirement: Segredos `*_FILE` e validação fail-closed em produção

O sistema MUST resolver a credencial Gemini com precedência
`GEMINI_API_KEY_FILE` > `GEMINI_API_KEY` > `GOOGLE_API_KEY`, falhar fechado em
`config/settings/prod.py` com `ImproperlyConfigured` para configurações
inválidas de LLM ou `Q_CLUSTER` e permitir `LLM_PROVIDER=gemini` no Docker
Compose sem exigir `OPENAI_API_KEY`.

#### Scenario: Boot de produção rejeita configurações inválidas

- **GIVEN** `config.settings.prod` carregado com `LLM_PROVIDER` inválido, `GEMINI_SERVICE_TIER="flex"`, `GEMINI_THINKING_LEVEL` inválido, `GEMINI_STANDARD_TIMEOUT_SECONDS <= 0` ou `retry <= timeout` em `Q_CLUSTER`/`ALT_CLUSTERS`
- **WHEN** o módulo de settings é inicializado
- **THEN** `ImproperlyConfigured` é levantado indicando o parâmetro inválido.

#### Scenario: `GEMINI_API_KEY_FILE` tem precedência e falha fechado se vazio

- **GIVEN** `GEMINI_API_KEY_FILE` apontando para arquivo legível com valor não vazio
- **WHEN** a chave é resolvida
- **THEN** o conteúdo do arquivo (com `strip()`) é usado mesmo que `GEMINI_API_KEY` esteja definida
- **AND** se o arquivo não existir ou estiver vazio, `ImproperlyConfigured` é levantado.

### Requirement: Persistência técnica de execução sem PHI

O sistema MUST persistir metadados estritamente técnicos da execução LLM em
`Case.llm_execution_metadata` (`provider`, `llm1: {model, service_tier}`,
`llm2: {model, service_tier}`) e incluir `provider`/`model` nos payloads dos
eventos `LLM1_OK` e `LLM2_OK`, preservando esses metadados após transição para
`CLEANED` e sem gravar qualquer dado clínico ou identificador de paciente.

#### Scenario: Execução registra provedor e modelos por estágio sem PHI

- **GIVEN** um caso processado com sucesso pelo pipeline v4 usando clientes com metadados de provedor/modelo
- **WHEN** `run_pipeline` conclui `LLM1` e `LLM2`
- **THEN** `case.llm_execution_metadata` contém `provider`, `llm1.model`, `llm1.service_tier`, `llm2.model` e `llm2.service_tier`
- **AND** `LLM1_OK` e `LLM2_OK` registram `provider` e `model`
- **AND** após `cleanup_completed()`, `case.llm_execution_metadata` permanece preservado.

### Requirement: Smoke operacional `llm_check` e isolamento de imports

O sistema MUST disponibilizar `manage.py llm_check` para validar configuração e
conectividade por estágio (`llm1`/`llm2`) reportando `provider`, modelo efetivo
e latência sem vazar segredos, e MUST impedir via teste automatizado que
módulos fora de `apps/pipeline/` importem `google.genai`.

#### Scenario: `llm_check` reporta status por estágio e nunca exibe segredos

- **GIVEN** configuração de provedor ativa e cliente injetado/mockado
- **WHEN** `manage.py llm_check` é executado
- **THEN** a saída lista `provider`, modelo efetivo e latência de `llm1` e `llm2`
- **AND** nenhuma API key aparece no stdout/stderr.

#### Scenario: Import de `google.genai` fora de `apps/pipeline` falha no teste de guarda

- **GIVEN** a árvore de código Python em `apps/` e `config/`
- **WHEN** o teste AST de isolamento é executado
- **THEN** nenhum arquivo fora de `apps/pipeline/` importa `google.genai`.
