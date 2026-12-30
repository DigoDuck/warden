# DESIGN.md — Warden (v2)

> **v2, 27/12/2026 (abertura da Fase 1 de `docs/plano-finalizacao.md`).** Mantém a identidade da
> v1 (tema escuro, tokens, Fira Sans e Fira Code) e muda o que deixava as telas ralas: hierarquia
> de conteúdo, largura, navegação, densidade de tabela, transição curta e regras para cards,
> diálogos, abas e gráficos. A interface passa a ser em **inglês** (decisão registrada em
> `PRODUCT.md`); este documento continua em português. Quem é o usuário e o que o produto
> promete está em `PRODUCT.md`.

Fonte de verdade visual do frontend. Toda tela lê daqui; nenhum componente usa cor, fonte ou
espaçamento fora destes tokens. Gerado com a skill `ui-ux-pro-max` (estilo *Data-Dense
Dashboard*) e ajustado onde a recomendação falhava em acessibilidade (ver "Desvios da
recomendação").

## Princípios

1. **Operação, não vitrine.** Quem usa o Warden está decidindo se um agente pode agir. A tela
   prioriza estado, decisão e evidência. Nada decorativo.
2. **Denso, mas escaneável.** Tabelas e timelines com muita informação por linha, hierarquia
   por peso e cor semântica, nunca por tamanho de caixa.
3. **Cor nunca sozinha.** Todo estado (status de tarefa, efeito de policy) tem cor **e** ícone
   **e** texto. Daltonismo e leitor de tela leem a mesma coisa.
4. **Teclado primeiro.** Todo fluxo das telas principais funciona sem mouse, com foco sempre
   visível.
5. **Movimento mínimo.** Só uma transição curta de cor (ver "Movimento"). Nada entra, sai,
   desliza ou gira.
6. **Conteúdo antes de moldura.** O incômodo de "espaço em branco" da v1 era conteúdo ralo, não
   falta de enfeite. A resposta é mostrar mais informação útil por tela (resumo no topo, mais
   colunas, metadados ao lado), nunca preencher com decoração.
7. **Um componente por papel.** Botão, tabela, card, estado vazio, erro e esqueleto vêm de
   `frontend/src/components/ui/`. Tela nenhuma monta o seu com classes soltas.

## Tema

Escuro como padrão e único tema por enquanto. Um modo claro entra só se houver pedido: os tokens
são semânticos, então ele vira um segundo bloco de variáveis, sem tocar em componente.

### Superfícies e texto

| Token | Hex | Uso | Contraste |
|---|---|---|---|
| `--bg` | `#0F172A` | fundo da página | — |
| `--surface` | `#1E293B` | cards, tabela, painéis | — |
| `--surface-raised` | `#272F42` | linha em hover, cabeçalho de tabela, popover | — |
| `--fg` | `#F8FAFC` | texto principal | 17,1 no bg · 14,0 no surface |
| `--fg-muted` | `#94A3B8` | texto secundário, rótulos, timestamps | 7,0 no bg · 5,7 no surface |
| `--border-control` | `#71809A` | borda de input, select, botão secundário | 4,5 no bg · 3,7 no surface · 3,3 no raised |
| `--border-subtle` | `#334155` | divisórias decorativas entre linhas | decorativo (sem mínimo) |
| `--ring` | `#38BDF8` | anel de foco, 2px + offset 2px | 8,3 no bg |

### Ação

| Token | Hex | Uso |
|---|---|---|
| `--accent` | `#22C55E` | ação primária (New task, Approve). Texto sobre ele: `--bg` (7,8:1) |
| `--danger` | `#F87171` | texto e ícone de erro, Reject, Cancel (5,3 no surface) |
| `--danger-solid` | `#DC2626` | fundo do botão destrutivo, com texto `--fg` (4,6:1; o botão contra o surface: 3,0:1) |

Uma ação primária por tela. Ações destrutivas (Cancel task, Reject) ficam separadas da
primária e pedem confirmação.

### Semântica do domínio

Efeito de policy, o coração da tese "o modelo propõe, o control plane decide":

| Efeito | Cor | Ícone (Lucide) | Texto |
|---|---|---|---|
| allow | `--ok` `#4ADE80` | `check-circle` | Allowed |
| deny | `--danger` `#F87171` | `shield-x` | Denied |
| require_approval | `--warn` `#F59E0B` | `hand` | Needs approval |

Status de tarefa:

| Status | Cor | Ícone | Texto |
|---|---|---|---|
| QUEUED | `--fg-muted` | `clock` | Queued |
| RUNNING | `--info` `#38BDF8` | `loader` (estático) | Running |
| VERIFYING | `--info` `#38BDF8` | `list-checks` | Verifying |
| WAITING_APPROVAL | `--warn` | `hand` | Waiting for approval |
| SUCCEEDED | `--ok` | `check-circle` | Succeeded |
| FAILED | `--danger` | `x-circle` | Failed |
| CANCELLED | `--fg-muted` | `ban` | Cancelled |
| TIMED_OUT | `--caution` `#FB923C` | `timer-off` | Timed out |
| BUDGET_EXCEEDED | `--caution` | `wallet` | Budget exceeded |

Todas as cores de status passam de 4,5:1 (AA) sobre `--surface` e `--surface-raised`; a mais
justa é `--danger` no raised, com 4,8:1. O componente
`StatusBadge` é o único lugar que traduz status em cor/ícone/texto.

Proveniência (ADR-010): o que o control plane calculou leva o selo **Verified** (`--ok`,
`badge-check`); o que um modelo escreveu leva **Generated** (`--fg-muted`, `sparkles`).

### Gráficos

Séries categóricas, nesta ordem, todas acima de 3:1 sobre `--surface`:

| Token | Hex |
|---|---|
| `--chart-1` | `#38BDF8` |
| `--chart-2` | `#A78BFA` |
| `--chart-3` | `#F472B6` |
| `--chart-4` | `#FACC15` |

- As cores de status (`--ok`, `--danger`, `--warn`, `--caution`) não são cores de série: num
  gráfico elas continuam significando sucesso, falha e atenção.
- Série identificada por rótulo direto ou legenda com texto, nunca só pela cor. Mais de quatro
  séries: agrupar o resto em "Other" ou usar tabela.
- Eixos e grade em `--border-subtle`, rótulos em `--fg-muted` 13px, valores com `tabular-nums`.
- **Uma medida em poucas linhas é uma tabela com barras**, não um gráfico à parte: barra em
  `--chart-1` dentro da célula, valor escrito ao lado, uma cor só. Valor ausente fica sem barra, porque
  barra de comprimento zero se lê como "zero". É assim na tela Evals, sem biblioteca de gráficos.
- Todo gráfico tem a tabela equivalente acessível (visível ou em `<details>`).

## Tipografia

| Papel | Fonte | Tamanho / peso |
|---|---|---|
| Título de página (h1) | Fira Sans | 24px / 600 |
| Título de seção (h2) | Fira Sans | 18px / 600 |
| Título de card e de grupo (h3) | Fira Sans | 14px / 600 |
| Valor de `StatTile` | Fira Sans | 24px / 600, `tabular-nums` |
| Corpo e formulários | Fira Sans | 16px / 400, line-height 1.5 |
| Tabela e timeline | Fira Sans | 14px / 400, line-height 1.4 |
| Rótulo, legenda | Fira Sans | 13px / 500 |
| Dados técnicos: ids, paths, nomes de tool, regras, JSON, diffs | Fira Code | 13px / 400 |

- Números (custo, contagem, duração) com `font-variant-numeric: tabular-nums`.
- Nada abaixo de 12px.
- Fontes **self-hosted** via `@fontsource/fira-sans` e `@fontsource/fira-code`, sem Google
  Fonts: um control plane de segurança não faz requisição a terceiro para abrir a tela, e a CSP
  fica `font-src 'self'`.

## Espaço, forma e densidade

- Escala de 4px: 4, 8, 12, 16, 24, 32, 48.
- Raio único de 6px; badges com raio de 9999px.
- Sem sombra. Profundidade por camada de superfície (`bg` → `surface` → `surface-raised`) e
  borda.
- Célula de tabela: 8px vertical, 12px horizontal. Cabeçalho em 13px / 500, `--fg-muted`, sobre
  `--surface-raised`. Coluna numérica alinhada à direita.
- Linha de tabela com 40px de altura; controles com no mínimo 32px de altura e área de clique
  de 24×24px ou mais (WCAG 2.2, 2.5.8). É uma ferramenta de desktop, então não usamos o alvo de
  44px de app mobile.
- **Largura por tipo de tela.** Telas de tabela (Tasks, Approvals, Audit, Policies, Metrics, Evals)
  usam a largura toda da área de conteúdo: tabela estreita em monitor largo era a principal
  fonte de espaço vazio. Telas de leitura e formulário (New task) limitam a
  coluna a 720px; Sign in, que tem dois campos, a 400px. Texto corrido limitado a ~72 caracteres em qualquer tela.

## Hierarquia de conteúdo

Toda tela segue a mesma ordem, de cima para baixo:

1. **`PageHeader`**: título (h1), uma linha de descrição opcional e, à direita, as ações da
   tela. Uma ação primária no máximo.
2. **Faixa de resumo** (quando a tela tem números): `StatTile`s lado a lado, cada um com
   rótulo, valor e, se houver, uma linha de contexto. Sem ícone decorativo, sem gráfico em
   miniatura. Resumo existe para responder "como está agora" antes da tabela.
3. **Filtros**: uma linha, rótulo visível em cada controle, estado refletido na URL.
4. **Conteúdo**: tabela, ou seções em `Card`.

**Card.** Superfície `--surface`, borda `--border-subtle` de 1px em toda a volta, raio 6px,
padding 16px, título h3 opcional com ação à direita. Card agrupa um assunto; não é moldura para
cada item de uma lista. **Card dentro de card é proibido**: dentro de um card, separe com
divisória ou com título. Nenhuma caixa arredondada leva faixa colorida em um lado só.

**Detalhe em duas colunas** (≥1280px): coluna principal fluida com as abas, e coluna lateral de
320px com os metadados em `DescriptionList` (status, criada em, duração, custo, repositório,
trace). Abaixo de 1280px a lateral sobe para antes das abas.

**DescriptionList.** Pares rótulo e valor: rótulo 13px `--fg-muted`, valor 14px. Dado técnico
(id, path, hash) em Fira Code, com quebra em qualquer ponto e nunca truncado sem `title`.

**Dado estruturado nunca aparece como JSON cru na tela principal.** Eventos, argumentos e
detalhes têm renderizador próprio. O JSON bruto fica atrás de um `<details>` "Raw", em
`JsonView`, para quem quer conferir.

## Componentes de interação

**Botão.** Quatro variantes: `primary` (fundo `--accent`, texto `--bg`), `secondary` (borda
`--border-control`), `danger` (fundo `--danger-solid`, texto `--fg`) e `ghost` (sem borda,
para ação em linha de tabela). Dois tamanhos: 32px e 40px. Em progresso: desabilitado, com o
rótulo trocado ("Approving…"), nunca só um spinner.

**Diálogo.** Só para confirmar ação irreversível ou externa (aprovar, rejeitar, cancelar,
revogar). `<dialog>` nativo com `showModal()`: foco preso, Esc fecha, foco volta ao botão que
abriu. Título diz a ação ("Reject this pull request?"), o corpo diz a consequência e o que será
liberado, e os botões nomeiam a ação ("Reject", "Keep waiting"), nunca "OK" e "Cancel". O botão
seguro recebe o foco inicial. Fundo `--surface`, borda `--border-control`, largura máxima
480px, backdrop `--bg` a 70%. Nunca `window.confirm`.

**Abas.** Padrão WAI-ARIA: setas trocam, Home e End vão às pontas, a aba ativa é a única no
Tab. O painel tem `tabindex="0"`, para que um painel sem controle receba foco. Aba ativa: texto
`--fg` e sublinhado de 2px em `--accent`; inativa: `--fg-muted`. A aba ativa mora na URL.

**Toast.** Confirma uma ação que deu certo e não muda de tela ("Task cancelled"). Canto
inferior direito, `role="status"`, some em 5s, um por vez. Erro nunca vai em toast: fica ao
lado do que falhou, com `role="alert"`.

**Campo de formulário.** Rótulo sempre visível acima do controle (placeholder não é rótulo),
ajuda opcional em 13px `--fg-muted` abaixo, erro em `--danger` com ícone, ligado ao controle
por `aria-describedby` e `aria-invalid`.

## Movimento

- Uma única transição: `color`, `background-color` e `border-color` em 120ms `ease-out`, em
  links, botões, linhas de tabela e itens de navegação.
- Nada de transição de layout, tamanho, posição ou opacidade. O esqueleto de carregamento é
  estático.
- `prefers-reduced-motion: reduce` zera a transição.

## Layout e navegação

- ≥1024px: barra lateral fixa de 232px, em dois grupos com rótulo: **Operate** (Tasks,
  Approvals) e **Govern** (Policies, Audit, Metrics, Evals, Users). Settings fica no rodapé da barra, junto do
  espaço reservado ao usuário (trilha 1.3). "New task" não é destino de navegação: é o botão
  primário no topo da barra e no `PageHeader` de Tasks.
- Item de navegação com 40px de altura, ícone de 20px e texto de 14px. Item atual: fundo
  `--surface-raised`, texto `--fg` e ícone em `--accent`, com `aria-current="page"`. Os demais em
  `--fg-muted`. Sem barra lateral colorida no item.
- Cada rota define o `document.title` como "<Tela> · Warden".
- Rota desconhecida mostra a tela 404 dentro do shell. Resposta 403 mostra o estado "sem
  permissão" no lugar do conteúdo, dizendo qual escopo falta quando a API informa.
- <1024px: a barra vira um cabeçalho com menu. Nunca rolagem horizontal da página; tabela
  larga rola dentro do próprio contêiner.
- Toda tela tem URL própria (deep link). O contador de aprovações pendentes aparece como badge
  no item Aprovações.
- Link "Pular para o conteúdo" como primeiro elemento focável; troca de rota move o foco para
  o `h1`.

## Estados obrigatórios

Toda lista e todo painel de dados tem os cinco: **carregando** (`Skeleton` do tamanho final,
sem pular layout; nunca o texto "Loading…" sozinho), **vazio** (`EmptyState`: frase + ação,
ex.: "No tasks yet. New task"), **erro** (`ErrorState`: causa + "Try again"), **sem permissão**
(403) e **com dados**. Um erro de renderização cai no `ErrorBoundary` da rota, que mantém o
shell e oferece recarregar. Botões ficam desabilitados com rótulo de
progresso enquanto a requisição roda.

## Ícones

Lucide (`lucide-react`), traço de 1.5px, tamanhos 16px (inline) e 20px (navegação). Nenhum
emoji como ícone. Ícone sozinho, sem texto, só com `aria-label`.

## Desvios da recomendação da skill

| Recomendado | Adotado | Motivo |
|---|---|---|
| `--ring` `#1E293B` | `#38BDF8` | contraste 1,22:1 contra o fundo: o foco ficaria invisível |
| borda `#475569` | `#71809A` para controles | 1,93:1 sobre o card; controles exigem 3:1 (WCAG 1.4.11) |
| títulos em Fira Code | Fira Sans; Fira Code só em dado técnico | monoespaçada em título pesa e compete com o dado que ela deveria destacar |
| hover com transição suave | transição só de cor, 120ms | a v1 não tinha nenhuma; a v2 adota a mínima que dá resposta ao hover sem mover layout |
| item de navegação com barra à esquerda | fundo e ícone em destaque | faixa de um lado só em caixa arredondada é um padrão gasto; o fundo já diz onde se está |
| destrutivo `#EF4444` com texto branco | `#DC2626` | 3,6:1 no texto do botão, abaixo do AA |
| Google Fonts | `@fontsource` | sem requisição a terceiro; CSP restrita |
