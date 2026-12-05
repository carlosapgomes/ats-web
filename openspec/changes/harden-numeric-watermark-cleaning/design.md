# Design: harden-numeric-watermark-cleaning

## Context

`strip_watermark_and_extract_record(text) -> tuple[str, str]` extrai o
registro do texto bruto, remove suas ocorrências, apaga tokens 3+ repetidos
11+ vezes e normaliza espaços. `_do_extraction` persiste esse texto, extrai
identidade/dias em tela, aplica as transições existentes e entrega ao
pipeline. Apagar o ano aqui já corrompe a fonte antes do LLM.

Reprodução sintética, sem alteração de arquivos:

| Entrada | ATS-web atual | HMD atual |
| --- | --- | --- |
| 10 vezes `Exame em 15/09/2026` | 10 datas intactas | 10 intactas |
| 11 vezes `Exame em 15/09/2026` | 11 vezes `Exame em 15/09/` | 11 intactas |
| 11 vezes `Glicemia 321 mg/dL` | perde `321` | preserva |
| Linhas `321` e `321 321` | não remove (menos de 11 tokens) | não remove (exige 5–6 dígitos) |

Ampliar apenas o regex do HMD para 3+ corrige os casos inline e remove a
marca de três dígitos, mas passa a apagar `2026` em duas linhas isoladas.
Por isso a portabilidade precisa incluir proteções explícitas, não só a
mudança do quantificador.

## Goals / Non-Goals

**Goals:** preservar datas/valores inline independentemente de frequência;
manter marcas 3+; reconhecer banda, diagonal e linhas soltas com evidência
estrutural repetida; proteger anos e valores após rótulos; manter o fluxo
atual; definir comportamento reproduzível também no HMD.

**Non-goals:** modificar HMD, criar pacote compartilhado/dependência entre
repos, geometria/OCR, detector semântico de tabelas, telemetria nova,
reprocessamento/backfill, mudança da extração de registro, anonimização,
gate, FSM, prompts, decisões clínicas ou anexos.

## Decisions

### D1 — Evidência por linha, ASCII 3+, sem frequência livre

Analisar `text.splitlines()` do **texto bruto**, depois de extrair o registro,
mas antes de removê-lo. Uma linha candidata contém exclusivamente 1..N
repetições do mesmo token ASCII de 3+ dígitos, separadas por espaços/tabs.
Usar correspondência de linha inteira, por exemplo:
`^[ \t]*([0-9]{3,})(?:[ \t]+\1)*[ \t]*$`.
Não usar `\s` para atravessar fronteiras entre linhas. Não aceitar números
misturados, datas com separadores, unidades, pontuação ou letras.

Nomear o token quando houver **pelo menos duas linhas elegíveis** com ele,
independentemente da quantidade de repetições em cada uma. Uma banda única,
mesmo com 11 repetições, não nomeia; onze frases com o mesmo número tampouco.
Não manter caminho alternativo baseado em frequência global.

### D2 — Proteção conservadora de linhas unitárias

Antes de contar ou remover uma linha candidata, verificar proteções.
Uma linha é **unitária** se contém uma única ocorrência do token. Protegê-la:

1. Se o token tem exatamente quatro dígitos, independentemente de faixa
   plausível de ano e de o token aparecer em bandas em outros pontos.
   Assim `15/09/\n2026`, `2026\n-09-15` e anos isolados permanecem intactos.
   Não há blacklist global de anos: bandas como `2026 2026` ainda podem
   ser marca; apenas as linhas unitárias são protegidas.
2. Se a linha anterior não vazia do **texto bruto** termina em `:` após
   remover espaços à direita. Vale para qualquer rótulo, sem catálogo de
   exames/unidades ou novo classificador clínico. Exemplo: `Glicemia:\n321`.

Linhas protegidas não participam da contagem de D1 nem são descartadas,
mesmo se o token for nomeado em outros locais. Proteção tem precedência
sobre nomeação. Linhas vazias são ignoradas para localizar o rótulo anterior.
Duas linhas numéricas consecutivas não herdam o rótulo da primeira: cada
linha consulta sua própria predecessora não vazia.

O contexto bruto evita criar um falso rótulo vazio ao remover previamente
`Código: 98765`. A exceção explícita é a operação de registro em D4, que
continua podendo remover o próprio registro de uma linha protegida.

Trade-off deliberado: marca solta de quatro dígitos fica preservada; marcas
unitárias imediatamente após campo vazio, inclusive `Nome Social:`, também
podem ficar. É preferível esse ruído à destruição de conteúdo. Marcas de
quatro dígitos em duas bandas seguem removíveis; marcas unitárias de três,
cinco ou mais dígitos continuam removíveis em duas linhas elegíveis.

### D3 — Descartar linhas, nunca varrer valores clínicos

Após nomeação, descartar somente as linhas elegíveis dos tokens nomeados.
Exemplo: `321\n321 321\nGlicemia 321 mg/dL` perde as duas primeiras linhas,
mas mantém integralmente a glicemia. Número inline não precisa de exceção
por formato de data, unidade ou faixa numérica; nunca é alvo desta limpeza.

Diferente do HMD, não portar sweep condicionado de registro nem dataclasses
para telemetria: a operação de registro já existe no ATS-web e fica separada.
Sem nova interface pública ou evento nesta entrega.

### D4 — Preservar contrato de registro e normalização do ATS-web

Ordem conceitual:

1. Capturar registro explícito do texto bruto pelos padrões existentes;
   sem registro, manter fallback epoch millis, sem alterações.
2. Classificar e filtrar marcas no texto bruto segundo D1–D3.
3. Remover ocorrências delimitadas do registro como atualmente (operação
   independente; não depende de ele ser marca nomeada).
4. Normalizar whitespace com o helper existente e devolver a tupla atual.

`extract_explicit_record_number`, `_CODE_LABEL_PATTERN`,
`_REPORT_HEADER_PATTERN`, dias em tela e assinatura pública ficam inalterados.
A normalização continua ocorrendo inclusive sem marca; não importar o
contrato byte-idêntico do HMD. Números explicitamente identificados como
registro continuam removidos inline; essa é a única exceção às garantias
sobre valores da heurística, e não deve ser usada para ampliar sua remoção.

A regex de registro pode confundir outros números num cabeçalho incomum;
é um risco preexistente, não deve ser corrigido oportunisticamente aqui.
Escalar se impedir o atendimento dos cenários desta change.

### D5 — Fronteira explícita entre páginas

Concatenar páginas com `\n` explícito em `extract_pdf_text`, mantendo
`.strip()` final. O PyMuPDF normalmente já termina páginas com newline;
é endurecimento de contrato, não afirmar um bug atual demonstrado.
Teste com dublê de páginas sem `\n` final deve impedir fusão de linhas
numéricas. Não mudar engine, ordenação de texto, OCR ou política de anexos.

### D6 — Mesmo contrato nos dois projetos, sem acoplamento de repositórios

A regra comum é D1–D3 + separação de páginas. O wrapper ATS-web de D4
continua local. HMD pode adotar posteriormente essa regra e preservar seu
próprio retorno/telemetria. A matriz abaixo é o contrato portável; nenhuma
importação, teste ou build pode exigir `/projects/dev/hmd`.

| Cenário sintético | Resultado da heurística estrutural |
| --- | --- |
| `321` + `321 321` em linhas elegíveis distintas | remover ambas |
| 11 linhas soltas `321`, `48291` ou `123456789`, sem rótulo | remover |
| Duas bandas do mesmo token de 3, 4, 5, 6 ou 9 dígitos | remover |
| Uma banda única, mesmo com 11 repetições | preservar |
| Uma linha solta sem outra evidência | preservar |
| Onze datas `15/09/2026`, `15-09-2026`, `15.09.2026`, `2026-09-15` | preservar todas |
| Onze glicemias `321 mg/dL` ou códigos `Protocolo 48291` inline | preservar |
| Token nomeado + ocorrência clínica inline do mesmo token | preservar a ocorrência inline |
| Duas linhas unitárias `2026`, inclusive com bandas do mesmo token | preservar as unitárias |
| `Glicemia:\n321` + bandas de `321` em outros locais | preservar o valor do campo |
| `Nome Social:\n321` + duas outras linhas elegíveis de `321` | preservar a linha após rótulo; remover as outras |
| `321 654` ou `321/321` | preservar |
| Dois dígitos repetidos, dígitos não ASCII, token colado a letra | preservar |
| Registro explícito igual ou diferente da marca | registro capturado; remoção de registro preservada |
| Sem registro explícito | fallback inalterado, sem tratar marca como registro |

### D7 — TDD e teste da fronteira de persistência

Uma única entrega vertical, com até três arquivos de código/teste previstos.
Primeiro adicionar regressões que falhem no baseline (datas/valores 11×,
colisão inline, marca abaixo do limiar antigo, proteção de ano unitário,
proteção de campo rotulado). Caracterizar registro, fallback e whitespace.

Adicionar teste em `test_pdf_extraction_task.py` usando a limpeza **real**:
fixture SESAB sintética válida com `Código: 98765`, datas repetidas 11×,
marca de três dígitos em linhas elegíveis, identidade sintética e
`Dias em tela: 12`. Pode substituir apenas a leitura do PDF por texto bruto
e o enqueue do pipeline para evitar rede; não mockar `strip_watermark...`,
identidade nem dias em tela. Após `execute_pdf_extraction`, consultar o caso
no banco e conferir texto, registro, identidade, dias, estado `LLM_STRUCT`
e encaminhamento único. Gate precisa passar de verdade. Um teste separado
com PDF gerado por PyMuPDF cobre a integração extrator → limpeza; dublê
cobre fronteira sem newline. Nenhum PDF real ou dado pessoal no Git/log.

## Risks / Trade-offs

- Linhas numéricas legítimas de três ou 5+ dígitos repetidas sem rótulo
  continuam ambíguas (por exemplo tabela sem unidades). A regra não oferece
  identificação semântica perfeita. Preservação inline e D2 limitam dano;
  se amostras mostrarem falso positivo, parar e revisar design, sem blacklist
  oportunista. Geometria seria outra decisão, não cabe neste slice.
- Marca somente inline, em linha única ou nas formas protegidas pode ficar.
  Aceitamos esse custo de recall; não reintroduzir frequência livre.
- O limiar de duas linhas vem do HMD. Layout comum informado pelo usuário
  favorece reutilização, mas não prova cobertura de todo PDF histórico.
- O exemplar real de três dígitos ainda não foi verificado. Ausência dele
  não impede testes determinísticos, mas deve constar como limitação de
  release; não afirmar smoke desse exemplar nem equivalência total ao corpus.
- CNS/identidade antes apagados por frequência podem passar a permanecer
  no texto local: comportamento desejado para extração/mascaramento atuais.
  Rodar a suíte de identidade; não transformar heurística em anonimização.

## Rollout / Rollback

Deploy normal, sem settings ou migration. Executar gates e smoke em amostras
SESAB locais autorizadas, quando disponíveis, reportando só contagens e
booleans; nunca publicar texto, nomes de arquivos com identidades ou tokens.
Se a amostra excepcional não estiver disponível, registrar essa lacuna.

Rollback de código por revert não restaura texto já salvo e reintroduz o
bug de datas; preferir fix-forward quando possível. A mudança só afeta
novas extrações: retry do LLM sobre `extracted_text` não recupera anos.
Recuperação histórica exige reextração do PDF e revisão dos artefatos
clínicos derivados, em trabalho separado explicitamente autorizado.

## Open Questions

Nenhuma decisão bloqueante de algoritmo. A verificação do exemplar real de
três dígitos permanece evidência pendente, não autorização para inventar
layout nem aumentar escopo. Esta proposta documenta as escolhas
conservadoras D1–D3 para revisão antes da implementação.
