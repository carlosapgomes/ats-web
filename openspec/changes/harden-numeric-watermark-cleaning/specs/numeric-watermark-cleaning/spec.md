## ADDED Requirements

### Requirement: Marca numérica exige evidência estrutural repetida

A limpeza MUST aceitar tokens ASCII de 3 ou mais dígitos, sem limite
superior, e MUST nomear um token somente quando houver pelo menos duas
linhas elegíveis compostas exclusivamente de 1..N repetições dele,
separadas por espaço ou tab. Linhas protegidas MUST ser excluídas dessa
contagem. Frequência global ou uma única banda MUST NOT autorizar remoção.

#### Scenario: Marca de três dígitos em linha solta e diagonal

- **GIVEN** texto com linhas `321` e `321 321`, sem proteção aplicável
- **WHEN** a limpeza é executada
- **THEN** ambas as linhas são descartadas, mesmo com apenas três ocorrências
- **AND** o conteúdo clínico das demais linhas permanece

#### Scenario: Marca com mais de seis dígitos

- **GIVEN** duas linhas elegíveis contendo o token `123456789`
- **WHEN** a limpeza é executada
- **THEN** ambas são descartadas sem exigir 11 ocorrências

#### Scenario: Banda única não é suficiente

- **GIVEN** uma única linha contendo onze repetições de `321`
- **WHEN** não existe outra linha elegível com esse token
- **THEN** a banda permanece no texto

#### Scenario: Números misturados ou fora do alfabeto aceito

- **GIVEN** linhas `321 654`, `321/321`, repetições de `42`, números com
  dígitos não ASCII ou tokens colados a letras
- **WHEN** a limpeza é executada
- **THEN** essas linhas não nomeiam tokens e não são descartadas pela heurística

### Requirement: A heurística não varre números inline

A heurística de marca MUST descartar somente linhas elegíveis de tokens
nomeados e MUST NOT substituir ocorrências em linhas com outro conteúdo,
independentemente da frequência e de coincidirem com o token da marca.
A operação explícita de registro permanece separada conforme seu requisito.

#### Scenario: Ano repetido em datas completas

- **GIVEN** onze ocorrências de cada formato `15/09/2026`, `15-09-2026`,
  `15.09.2026` e `2026-09-15`, sem coincidência com o registro explícito
- **WHEN** o texto é limpo
- **THEN** todas as datas conservam seus quatro dígitos de ano e separadores

#### Scenario: Valor clínico coincide com marca nomeada

- **GIVEN** linhas elegíveis `321` e `321 321`, seguidas por
  onze linhas `Glicemia 321 mg/dL`
- **WHEN** o texto é limpo
- **THEN** as duas linhas de marca são descartadas
- **AND** as onze glicemias permanecem completas

### Requirement: Anos unitários e valores após rótulos são protegidos

A limpeza MUST proteger uma linha numérica unitária quando seu token tiver
exatamente quatro dígitos OU sua predecessora não vazia no texto bruto
terminar em `:` após trim à direita. Linhas protegidas MUST NOT contar para
nomeação nem ser descartadas pela heurística, mesmo com token nomeado em
outras linhas. Linhas com várias repetições não recebem essa proteção.

#### Scenario: Ano isolado não vira marca por repetição

- **GIVEN** duas ou mais linhas unitárias `2026`, inclusive em datas
  fragmentadas como `15/09/` seguido de `2026` na próxima linha
- **WHEN** o texto é limpo
- **THEN** todas as linhas unitárias `2026` permanecem

#### Scenario: Marca de quatro dígitos não autoriza apagar ano isolado

- **GIVEN** duas bandas `2026 2026` e uma linha unitária `2026`
- **WHEN** o texto é limpo
- **THEN** as bandas são descartadas e a linha unitária permanece

#### Scenario: Resultado rotulado coincide com marca

- **GIVEN** `Glicemia:` seguido de linhas vazias e de uma linha `321`
- **AND** existem duas outras linhas elegíveis do token `321`
- **WHEN** o texto é limpo
- **THEN** o valor após o rótulo permanece e as outras linhas de marca somem

#### Scenario: Proteção não cria evidência de marca

- **GIVEN** `Glicemia:\n321\n321`, sem outras linhas desse token
- **WHEN** o texto é limpo
- **THEN** as duas linhas numéricas permanecem, pois só a segunda é elegível

### Requirement: Contrato de registro e consumidores do intake é preservado

`strip_watermark_and_extract_record` MUST continuar retornando
`tuple[str, str]`, extraindo o registro explícito do texto bruto pelos
padrões existentes, removendo suas ocorrências delimitadas independentemente
de nomeação de marca, mantendo fallback epoch millis e a normalização
atual. A limpeza MUST NOT usar frequência como anonimização nem alterar
identidade local, extração de dias em tela, gate ou transições.

#### Scenario: Registro e marca são distintos

- **GIVEN** registro explícito `Código: 98765`, marca `321` em duas linhas
  elegíveis e citação inline `Protocolo 98765`
- **WHEN** o texto é limpo
- **THEN** o registro retornado é `98765`
- **AND** as ocorrências delimitadas do registro e as linhas de marca somem

#### Scenario: Registro coincide com marca

- **GIVEN** `Código: 98765` e linhas repetidas de `98765`
- **WHEN** o texto é limpo
- **THEN** o registro é capturado antes de qualquer remoção
- **AND** sua remoção global continua funcionando sem depender da heurística

#### Scenario: Ausência de registro não promove marca a registro

- **GIVEN** texto sem padrões explícitos de registro e com marca `321`
- **WHEN** a função é executada
- **THEN** retorna o fallback epoch millis, e não `321`
- **AND** `extract_explicit_record_number` continua retornando string vazia

#### Scenario: Persistência usa limpeza real sem perder dados de entrada

- **GIVEN** caso no início da extração com relatório SESAB sintético válido,
  registro explícito, identidade sintética, onze datas com o mesmo ano,
  marca de três dígitos em duas linhas elegíveis e `Dias em tela: 12`
- **WHEN** a task executa a limpeza real e o gate real, sem chamadas LLM
- **THEN** `Case.extracted_text` mantém as onze datas e não mantém as linhas de marca
- **AND** registro, identidade e dias em tela são persistidos corretamente
- **AND** o caso alcança `LLM_STRUCT` e o pipeline é enfileirado uma única vez

### Requirement: Extração mantém fronteiras de páginas

O extrator MUST inserir um newline explícito entre os textos das páginas,
independentemente de o provedor já terminar cada página com newline, sem
mudar a ordem das páginas nem o trim final.

#### Scenario: Páginas sem newline final não fundem linhas de marca

- **GIVEN** primeira página terminando em `321 321` sem newline e segunda
  começando em `321 321` sem newline inicial
- **WHEN** os textos são concatenados e limpos
- **THEN** permanecem duas linhas elegíveis distintas para a identificação
- **AND** ambas são descartadas e o texto clínico das páginas é preservado

### Requirement: Regra portável não exige o repositório HMD

A implementação e os testes MUST executar somente com arquivos e
dependências do ATS-web. O contrato estrutural 3+ e suas proteções MUST
ser documentados para adoção independente no HMD, sem pacote compartilhado,
mudança do outro repositório ou reparação retroativa de casos nesta change.

#### Scenario: Ambiente sem checkout do HMD

- **GIVEN** somente o ATS-web e suas dependências instaladas
- **WHEN** os testes de limpeza são executados
- **THEN** não existe leitura, importação ou dependência de `/projects/dev/hmd`
