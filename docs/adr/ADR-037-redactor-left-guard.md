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

Medida com os casos parametrizados de `tests/test_secret_patterns.py`, trocando as regras atuais
pelas antigas: falham 79 dos 96 casos de prefixo distintivo (seis formas, dezesseis vizinhos à
esquerda) e os 13 da chave `sk-` depois de um escape. Com as regras atuais, nenhum.

## Decisão

**A guarda à esquerda não descreve o segredo, só evita falso positivo. Ela fica apenas onde um
falso positivo do dia a dia a exige.**

### D1. Prefixo distintivo: sem guarda

`gh[pousr]_`, `github_pat_`, `AKIA`/`ASIA`, o JWT (`eyJ...` duas vezes, separadas por ponto) e a
forma completa da chave Anthropic são raros em texto comum quando seguidos do comprimento mínimo
de cada regra. Sem guarda, essas regras casam com qualquer vizinho à esquerda, inclusive os que
ninguém listou: concatenação direta e sintaxes de escape que não conhecemos.

Raro não é impossível, e o custo está medido mais abaixo.

A chave Anthropic ganhou regra própria, restrita à forma completa: `sk-ant-`, um tipo em
minúsculas, uma versão de dois dígitos e o corpo (`sk-ant-api03-...`). Só `sk-ant-` não é
distintivo: `task-ant-design-table-migration` é um nome de branch plausível. O que começa com
`sk-ant-` fora da forma completa cai na regra de D2.

### D2. `sk-` sozinho: a guarda fica e passa a reconhecer escapes

O alfabeto do corpo dessa regra inclui o hífen. Por isso um nome em kebab-case com uma palavra
terminada em `sk`, se for longo o bastante, é `sk-` seguido de vinte caracteres válidos:
`task-<uuid>`, `disk-usage-statistics-...`, `flask-sqlalchemy-...`. Sem guarda, seriam redigidos
pela metade.

A guarda continua dizendo "não estou no meio de uma palavra". O que muda é que ela aceita também
o fim de uma sequência de escape:

- `\` mais uma letra de `bfnrt`. São os escapes de uma letra que `repr` (`\n`, `\r`, `\t`) e JSON
  (os mesmos, mais `\b` e `\f`) escrevem. `\a` e `\v` ficam de fora: nem `repr` nem JSON os
  escrevem, e `C:\repos\ask-...` é um caminho comum no Windows;
- `\xHH`, `\uHHHH` e `%HH`;
- o `m` que fecha um código de cor ANSI, precedido de `[` ou de um dígito;
- o `ESC[K` que o `grep --color` do GNU escreve depois de cada troca de cor. O `K` só vale
  depois de `[`: o grep nunca põe um dígito ali, e `4K` é um tamanho de tela.

São um lookbehind negativo, o original, e seis positivos, um por sintaxe, porque o `re` do Python
só aceita largura fixa dentro de cada lookbehind.

### D3. A regra do JWT tem teto e não volta atrás

O `\b` da regra do JWT escondia um segundo defeito. Ela é a única em que o prefixo pode se repetir
dentro da própria sequência enquanto algo ainda é exigido depois dela (o ponto). Em texto sem
ponto, cada `eyJ` recomeça a varredura até o fim da sequência, e o tempo cresce com o quadrado do
tamanho. Com `\b` isso já acontecia em `eyJ-` repetido; sem `\b`, passou a acontecer também em
`eyJ` repetido. Medido em 300 000 caracteres, antes do teto: 21,3 s para `eyJ` e 15,9 s para
`eyJ-`.

O texto é do agente (o conteúdo de um arquivo que ele escreve passa por `redact`), e `redact` roda
no laço de eventos do worker: enquanto ela não volta, o heartbeat não bate.

A correção tem duas partes. O cabeçalho tem teto de 8192 caracteres, o que limita cada tentativa.
E as duas sequências são possessivas: o ponto não pertence à classe de caracteres, então recuar
dentro da sequência nunca o encontraria. Medido depois: 0,80 s e 0,60 s nos mesmos 300 000
caracteres, 2,52 s e 1,96 s em 1 MB, e 4,92 s no pior caso que construímos (um cabeçalho cheio,
um ponto e 1 MB sem o segundo ponto). O tempo agora cresce em linha reta com o tamanho, e a
inclinação é o teto.

O teto é uma troca. A primeira versão usava 4096, e um cabeçalho com um certificado embutido
(`x5c`) pode passar disso. Com 8192 cabe um certificado, não uma cadeia longa. Dobrar o teto dobra
o pior tempo.

### D4. O resto não muda

A troca por valor dos segredos configurados, a regra de PEM, o `\b` à direita da regra da AWS e a
assinatura de `redact` ficam como estavam.

## Custo e medidas

- **Redige a mais.** Aceito: redigir a mais custa um identificador ilegível, redigir a menos custa
  um token. Casos conhecidos, todos novos:
  - `laughs_` seguido de 30 alfanuméricos vira `lau[redacted]`, e `EURASIA0123456789ABCDEF` vira
    `EUR[redacted]`;
  - `50%desk-booking-...` vira `50%de[redacted]`, porque `%de` parece codificação percentual;
  - `25msk-region-...` vira `25m[redacted]`, porque `5m` parece o fim de um código de cor;
  - `task-ant-v10-upgrade-of-every-dashboard-table` vira `ta[redacted]`, porque `v10-` parece
    tipo e versão de uma chave Anthropic.
- **Falso positivo no próprio repo.** Medido uma vez, em 2026-12-23, fora da suíte: nos arquivos
  de texto versionados (309, sem contar `.env.example`), o único trecho que as regras novas casam
  fora do que as antigas já casavam é o exemplo `EURASIA...` desta própria ADR.
- **Tempo em texto comum.** Medido uma vez sobre 1 MB de texto do repo: 67,3 ms com as regras
  antigas, 77,4 ms com as novas. Quase todo o tempo é da regra `sk-`, a única com guarda.
- **Testes.** Medido uma vez, fora da suíte: de 22 mutações de uma regra por vez (tirar uma
  alternativa da guarda, baixar um mínimo, baixar o teto, devolver um `\b`), 21 quebram pelo
  menos um caso de `tests/test_secret_patterns.py`. A que passa é devolver `\v` à lista de D2.

## Alternativas consideradas

- **Lista de escapes em todas as regras.** Mantém a guarda em tudo e ensina os escapes a cada uma.
  O que a lista não previu continuaria passando em cinco regras, não em uma.
- **Cópia do texto com os escapes apagados**, no mesmo comprimento: casar na cópia e recortar no
  original. É uniforme, mas é mais código na função mais sensível do repo e, com D1, só serviria à
  regra `sk-`.
- **Exigir entropia no corpo da chave `sk-`** no lugar da guarda. Uma chave em base64url pode ter
  `-` e `_` em qualquer posição, então a heurística erraria para os dois lados.
- **`sk-ant-` sem guarda e sem exigir tipo e versão.** Foi a primeira versão deste PR. A revisão
  mostrou que redigia `task-ant-design-...`.

## Limites conhecidos

- Uma chave `sk-` fora da forma completa da Anthropic, colada a uma letra ou a um dígito por
  concatenação simples (`xsk-...`) ou depois de uma sintaxe fora da lista de D2: `\U` com oito
  dígitos, octal como `\033`, codificação percentual dupla (`%2520`), outras sequências ANSI
  (`ESC[2J`), e `\a` ou `\v`, que o `printf %q` do bash escreve. A lista de D2 é uma lista de
  casos, e é a metade mais fraca do redator.
- Um JWT com cabeçalho acima de 8192 caracteres, por exemplo com uma cadeia longa de certificados
  embutida. É uma regressão: a regra antiga, sem teto, reconhecia esse token quando havia uma
  fronteira de palavra à esquerda dele.
- Um token partido ao meio por um código de cor (o `grep --color` realça o trecho casado) ou
  codificado em base64 ou hex: o corpo deixa de ter a forma.
- A chave secreta da AWS, que não tem prefixo. Só o id (`AKIA`/`ASIA`) é reconhecido.
- O `\b` à direita da regra da AWS: um id seguido de `_` ou de uma letra não casa.

## Consequências

- O limite da ADR-036 (token logo depois de `\n`, `\t` ou `%XX`) deixa de valer para todas as
  formas. Sobra o primeiro item da lista acima.
- Vale de uma vez para todos os chamadores de `redact`: eventos, `args_safe`, evidência, spans,
  logs e os relatórios dos evals.
- Quem acrescentar uma regra decide primeiro se o prefixo é distintivo. Se for, ela não leva
  guarda à esquerda. Se a regra exigir algo depois de uma sequência longa, ela leva teto.
