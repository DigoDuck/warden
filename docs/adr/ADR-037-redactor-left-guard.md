# ADR-037: a guarda à esquerda dos padrões de segredo é filtro de falso positivo, não forma

**Status:** aceita · **Data:** 2026-12-23 · **PR:** `fix/redact-boundaries`

## Contexto

`identity/broker.py::redact` reconhece credenciais pela forma desde a ADR-033. Cinco das seis
regras exigiam algo à esquerda do prefixo: `\b` em quatro (GitHub clássico, GitHub fine-grained,
id de chave AWS, JWT) e o lookbehind `(?<![A-Za-z0-9])` na regra `sk-`. A regra de chave privada
PEM nunca teve guarda.

A revisão final da trilha 0.3 achou o furo e a ADR-036 o registrou como limite. O texto que chega
ao redator muitas vezes está escapado, e um escape termina em letra ou dígito:

- `%r` e `repr` escrevem uma quebra de linha como `\n`: dois caracteres, e o `n` encosta no token;
- uma URL codifica espaço como `%20` e `=` como `%3D`, e o uvicorn registra a query string como
  chegou;
- um código de cor ANSI termina em `m` (`ESC[0m`);
- o `_` também é caractere de palavra para o `\b`: em `TOKEN_ghp_...` a regra não casava.

Para a guarda, tudo isso é "meio de palavra". A falha é aberta: a regra não casa e o token segue
inteiro para eventos, `args_safe`, evidência, atributos de span e logs, que usam a mesma função.

Medida pelos testes deste PR, antes da correção: falhavam 54 dos 66 casos de
`test_redact_finds_a_distinctive_shape_whatever_sits_left_of_it` (os 12 que passavam eram a chave
PEM, em todos os contextos, e a chave Anthropic depois de `_`) e os 8 casos de
`test_redact_finds_a_plain_sk_key_right_after_an_escape`.

## Decisão

**A guarda à esquerda não descreve o segredo, só evita falso positivo. Ela fica apenas onde um
falso positivo real a exige.**

### D1. Prefixo distintivo: sem guarda

`gh[pousr]_`, `github_pat_`, `AKIA`/`ASIA`, o JWT (`eyJ...` duas vezes, separadas por ponto) e
`sk-ant-` não aparecem em texto comum seguidos do comprimento mínimo que cada regra pede. Sem
guarda, essas regras casam em qualquer contexto, inclusive os que ninguém listou: concatenação
direta e sintaxes de escape que não conhecemos.

`sk-ant-` ganhou regra própria por esse motivo. É o prefixo das chaves da Anthropic, o provider
real deste projeto, e dentro da regra `sk-` ele herdaria a guarda dela.

### D2. `sk-` sozinho: a guarda fica e passa a reconhecer escapes

`sk-` é o único prefixo que palavras comuns contêm. Sem guarda, `task-<uuid>`,
`disk-usage-statistics-...` e `flask-sqlalchemy-...` seriam redigidos pela metade, porque têm `sk-`
seguido de vinte caracteres do mesmo alfabeto.

A guarda continua dizendo "não estou no meio de uma palavra". O que muda é que ela aceita também
o fim de uma sequência de escape: `\` mais uma letra de `abfnrtv`, `\xHH`, `\uHHHH`, `%HH` e o `m`
de um código de cor (precedido de `[` ou de um dígito). São um lookbehind negativo, o original, e
cinco positivos, um por sintaxe, porque o `re` do Python só aceita largura fixa dentro de cada
lookbehind.

### D3. O resto não muda

A troca por valor dos segredos configurados, a regra de PEM, o `\b` à direita da regra da AWS e a
assinatura de `redact` ficam como estavam.

## Custo e medidas

- **Redige a mais.** Sem guarda, `laughs_` seguido de 30 alfanuméricos vira `lau[redacted]`.
  Aceito: redigir a mais custa um identificador ilegível, redigir a menos custa um token.
- **Falso positivo no próprio repo.** Medido uma vez, em 2026-12-23, fora da suíte: nos 309
  arquivos de texto versionados, as regras novas não casam nenhum trecho que as antigas não
  casavam.
- **Tempo.** Medido uma vez sobre 1 MB de texto do repo: 67,9 ms com as regras antigas, 64,4 ms com
  as novas. A regra `sk-` com guarda responde por 60,4 ms; as sem guarda ficam abaixo de 2 ms cada.

## Alternativas consideradas

- **Lista de escapes em todas as regras.** Mantém a guarda em tudo e ensina os escapes a cada uma.
  O que a lista não previu continuaria passando em cinco regras, não em uma.
- **Cópia do texto com os escapes apagados**, no mesmo comprimento: casar na cópia e recortar no
  original. É uniforme, mas é mais código na função mais sensível do repo e, com D1, só serviria à
  regra `sk-`.
- **Exigir entropia no corpo da chave `sk-`** no lugar da guarda. Uma chave em base64url pode ter
  `-` e `_` em qualquer posição, então a heurística erraria para os dois lados.

## Limites conhecidos

- Uma chave `sk-` que não seja `sk-ant-`, colada a uma letra ou a um dígito por concatenação
  simples (`xsk-...`) ou depois de uma sintaxe de escape fora da lista de D2 (`\U` com oito
  dígitos, octal como `\033`). A lista de D2 é uma lista de casos, e é a metade mais fraca do
  redator.
- Um token partido ao meio por um código de cor (`grep --color` realça o trecho casado) ou
  codificado em base64 ou hex: o corpo deixa de ter a forma.
- A chave secreta da AWS, que não tem prefixo. Só o id (`AKIA`/`ASIA`) é reconhecido.
- O `\b` à direita da regra da AWS: um id seguido de `_` ou de uma letra não casa.

## Consequências

- O limite da ADR-036 (token logo depois de `\n`, `\t` ou `%XX`) deixa de valer para todas as
  formas. Sobra o primeiro item da lista acima.
- Vale de uma vez para todos os chamadores de `redact`: eventos, `args_safe`, evidência, spans,
  logs e os relatórios dos evals.
- Quem acrescentar uma regra decide primeiro se o prefixo é distintivo. Se for, ela não leva
  guarda à esquerda.
