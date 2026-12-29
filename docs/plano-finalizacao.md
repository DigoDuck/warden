# Plano de finalização do Warden

> Aprovado em 19/12/2026. Substitui a **ordem** das semanas 7 a 12 de
> `plano-12-semanas.md`; as checklists "Pronto quando" de lá continuam sendo o critério de
> cada entrega. Os itens `[EVO]` do briefing que aparecem aqui estão autorizados por este plano.

## Contexto

O Diogo pediu o planejamento de tudo o que falta para finalizar o Warden, em fases, de modo que
ao fim da última o sistema esteja completo, utilizável por quem não o construiu, visualmente
organizado e apresentável no currículo.

**Estado em 19/12/2026 (verificado):**
- `main` em `2910e24` (#36). MVP sem chave fechado: loop durável, policy, sandbox, identidade,
  aprovação, audit, verificação + verdict, publicação após verdict, planner, evals comportamentais
  (10/12), runner do `coding_v1`, stack no Compose, cobertura com gate.
- #38 (Tracing) e #39 (Métricas) abertos, CI verde, sem conflito. #32 (journal) em rascunho.
- Semanas 8 a 11 do plano original: nenhum código na `main` (11 tabelas, cerca de 20 endpoints e
  6 telas a criar). Só `tools/gateway.py` serve de base.
- Nenhuma rodada com modelo real aconteceu. O worker está fixo no `FakeProvider`
  (`core/worker.py:499-506`): mesmo com chave, tarefa da UI não chama o Claude.
- Uso exige terminal: o token é gerado por `make user-token` e colado em Configurações. Não há
  login, logout nem gestão de usuários.
- Repo público, sem tags, sem issues, sem `PRODUCT.md`. CI sem Semgrep, pip-audit, gitleaks, CodeQL.
- Linha do currículo (briefing §52): 3 afirmações ainda falsas: "MCP gateway", "mediu
  estratégias de roteamento" e os números de custo e escaped defects.

**Definição de "finalizado":** uma pessoa sem o repo abre uma URL pública, entra, dispara cenários
e entende o sistema; quem clona roda tudo com `docker compose up` seguindo só o README; todas as
afirmações do currículo são verdadeiras e têm número medido com data, dataset e versão.

## Premissas

| Tema | Premissa | Origem |
|---|---|---|
| Modelo real | Claude, com a chave do Diogo; tetos de gasto por rodada | resposta dele |
| Escopo | Núcleo inteiro até v0.3 (semanas 8 a 11). `[ADV]` fora (segundo runtime, multi-agent, K8s) | minha recomendação |
| Demo | VPS em modo demo guiado (cenários roteirizados, FakeProvider, teto global) + vídeo com modelo real | minha recomendação |
| Visual | Manter a identidade, densificar e padronizar cedo; telas novas já nascem no padrão | minha recomendação |
| Idioma da UI | Inglês. Trocado durante a reforma das telas; os docs seguem em português (`PRODUCT.md`) | decisão dele, 27/12/2026 |

## Desvios do briefing já decididos

O briefing e o plano de 12 semanas descrevem o desenho original. Estas decisões já tomadas o
mudaram; cada passagem afetada tem uma nota "Atualização" logo abaixo, e esta tabela é o resumo.

| Decisão | ADR | O que o briefing ou o plano dizia | O que vale hoje |
|---|---|---|---|
| Quem publica o PR | ADR-028 | O agente tem a tool `github.open_pr` e a chama no loop (briefing §46 casos 3 e 12; plano, semana 5); §22 e §23 já punham o PR depois do verdict, sem dizer quem o chama | O agente não tem a tool. Depois de um verdict que aprova, o control plane propõe o PR com o diff verificado e pede aprovação humana |
| Rejeitar a publicação | ADR-022, ADR-028 | Rejeitar injeta erro e o loop continua, ou cancela "conforme configuração da regra" (briefing §24 item 4; plano, semana 3) | Rejeitar chamada do agente injeta erro (sem configuração por regra). Rejeitar a publicação encerra a tarefa CANCELLED, com a nota no `task.finished` |
| Timeout de aprovação | ADR-022 | Aprovação expira (por exemplo em 24 h) e cancela a tarefa (briefing §24 item 5) | Não há timeout: a aprovação só sai de `pending` por decisão ou por cancelamento |
| Independência do reviewer | ADR-010 | "Modelo diferente ou prompt diferente" (briefing §22 item 8) | Independência de contexto: o reviewer não recebe o relato do coder e usa o mesmo provider. O router pode dar outro modelo ao reviewer (ADR-010), sem trilha agendada para isso |
| Selos de proveniência | ADR-010 | Evidência "verified", resumos gerados "generated"; o plano põe o verdict ao lado do "verified" (briefing §28; plano, semana 5) | Resumo do coder e verdict são "Gerado"; só a evidência calculada pelo control plane é "Verificado" |
| Papel na policy | ADR-030 | `agent.role: worker` na regra `write-source` (briefing §17, §26) | `user.role`, o papel de quem submeteu a tarefa. `agent.role` não existe na engine; a Fase 5 decide o modelo de papéis (trilha 5.2) |
| Papel de aprovador | ADR-030, ADR-020 | Papel `approver` e `separation_of_duties` (briefing §21 e §24 item 6) | Quem decide é quem tem o escopo `approvals:decide`; não há papel `approver` nem separação de funções no código |
| Planner | ADR-031 | Planner → Worker → Verifier → PR, sem dizer se o plano é gate (briefing §5 item 1, §23) | O plano é conselho: malformado não derruba a tarefa, entra no contexto do coder como sugestão não verificada |

## Como as fases rodam

- **Um plano curto por fase** (plan mode), com spec por trilha. Itens CORE (dinheiro, auth,
  permissão) têm a abordagem descrita para o Diogo prever a implementação antes do código.
- **Ondas de PRs paralelos** quando não há arquivo em comum; no máximo uma migração Alembic por
  onda; só uma trilha por vez roda testes `sandbox`. Agentes sonnet implementam com TDD (esqueleto,
  RED rodado, GREEN); eu reviso o diff, rodo a suíte completa com o Docker livre e abro o PR. O
  Diogo faz o merge.
- **Antes de cada onda:** `git fetch` e `gh pr list`, para não colidir com outra sessão (já
  aconteceu com o #25 e o #37). Enquanto uma onda roda, nenhuma outra sessão mexe no repo.
- **Toda fase termina apresentável:** CI da `main` verde, tag, README e `docs/metrics.md`
  atualizados, linha no journal, ADRs das decisões não óbvias.

## O que só o Diogo faz

1. **Agora:** manter a chave da API só no `.env` da raiz (nunca em chat, issue ou commit).
   Ligar o Docker Desktop. Mergear #38 e #39.
   Reescrever o "Aprendi" das semanas 1 e 3 (#32). Confirmar se apago a branch remota
   `feat/reviewer-verdict` (sobra do #37).
2. **Fase 0:** criar o PAT fine-grained (contents + pull requests, só no repo alvo). Autorizar a
   criação do repo alvo no GitHub (eu crio com `gh`, se autorizado). Definir o teto de gasto.
3. **Fase 1:** responder as perguntas de produto do `PRODUCT.md` e escolher o idioma da UI.
4. **Fase 6:** domínio ou subdomínio, acesso à VPS, segredos no GitHub, confirmação de cada deploy.
5. **Fase 7:** gravar o vídeo e ensaiar o pitch.
6. **Sempre:** revisar e mergear os PRs.

## Fases

### Fase 0: destravar, validar com modelo real e fechar o MVP (tag `v0.1.0`)

Objetivo: primeira execução real e MVP do briefing §42 inteiro verde. É a fase de maior risco
técnico: o FakeProvider aceita qualquer sequência, e a revisão do #35 já pegou um 400 que só a API
real daria.

| Trilha | Conteúdo | Tipo | Depende de |
|---|---|---|---|
| 0.1 `docs/roadmap` | Este plano em `docs/plano-finalizacao.md`; `CLAUDE.md` aponta para ele e deixa de proibir `[EVO]`; reconciliar briefing e plano com as ADRs 010, 022, 028 e 030; ADR-001 (loop próprio, pergunta certa de entrevista) e ADR-008 retroativas; README com 2 pendentes (não 3) | PLUMBING | nada |
| 0.2 `chore/security-ci` | gitleaks, pip-audit, npm audit, Semgrep, CodeQL semanal, dependabot, actions fixadas por SHA; triagem até zero achado high | PLUMBING | nada |
| 0.3 `feat/structured-logs` | structlog JSON com `trace_id`, `span_id`, `task_id`; processador de redação reusando `identity/broker.py::redact`; troca dos `print`; log nos erros engolidos de `core/worker.py`; teste que planta um token e varre o stdout de um worker real (fecha o item pendente da semana 3 e a semana 7) | PLUMBING | #38 mergeado |
| 0.4 `feat/provider-selection` | `Settings.provider` e `build_provider(settings)` único para worker, demo e evals (`demo.py:47`, `evals/coding.py:399`); Compose repassa `ANTHROPIC_API_KEY` e `GITHUB_*`; grava `model_calls.latency_ms`; **teto global diário de gasto** (recusa claim quando a soma do dia passa do teto), porque a partir daqui toda tarefa da UI gasta dinheiro | **CORE** | nada |
| 0.5 rodadas reais | chamada mínima (valida a chave); `make demo`; `evals-coding --only issue-09`; corrigir o que quebrar com RED/GREEN; rodada completa do `coding_v1` em `docs/metrics.md` | CORE | chave, 0.4 |
| 0.6 PR real | `examples/target-repo` vira repo próprio com CI; uma issue vira PR aberto pelo control plane, com relatório, e o CI do repo alvo passa | PLUMBING | PAT, repo, 0.5 |

Pronto quando: checklist do MVP (§42) toda marcada com prova; `docs/metrics.md` com sucesso, custo
por tarefa e categorias de falha reais; CI de segurança verde; nenhum log de processo com segredo;
tag `v0.1.0` com notas de release.

### Fase 1: produto utilizável e identidade visual final (tag `v0.1.1`)

Objetivo: qualquer pessoa usa o sistema sem terminal, e toda tela segue um padrão único.

Abertura: `PRODUCT.md` (skill impeccable, com respostas do Diogo) e `DESIGN.md` v2. O incômodo do
espaço em branco é conteúdo ralo, então as regras que mudam são: hierarquia de conteúdo (cards e
blocos de resumo), largura fluida para telas de tabela, Detalhe em duas colunas, linha de navegação
de 40 a 44 px, padding de célula, título de seção em 18 px, transição curta, paleta de gráfico,
regras para diálogo, abas e cards.

| Trilha | Conteúdo | Tipo |
|---|---|---|
| 1.1 primitivos + shell | `components/ui/*` (Button, Table, Card, PageHeader, Skeleton, ErrorState, EmptyState, DescriptionList, CodeBlock/JsonView, ConfirmDialog, StatTile, FormField, Toast), `lib/format.ts`; sidebar nova; ErrorBoundary, rota 404, estado 403, política de retry do QueryClient, título por rota, favicon | PLUMBING |
| 1.2 auth backend | senha com `hashlib.scrypt` (stdlib, sem dependência nova); `POST /auth/login`, `POST /auth/logout` (revoga `jti`), `GET /me`; mapa papel para escopos; limite de tentativas; gestão de usuários e papéis só para admin, com audit (regra da ADR-030); primeiro admin por comando do Compose; ADR | **CORE** |
| 1.3 login na UI | tela de login, chip do usuário, logout, mensagem no 401, tela Usuários (admin) | PLUMBING |
| 1.4 Tarefas + Nova tarefa | colunas de custo e trace, busca e filtros, blocos de resumo; orçamento no formulário | PLUMBING |
| 1.5 Detalhe + Timeline | título pela spec, coluna lateral de metadados, timeline com horário, agrupada por iteração e com renderizador para `verify.*`, `publish.*`, `plan.*`; aba Custo completa (tokens, por propósito); aba Diff; `tabindex` no painel | PLUMBING |
| 1.6 Aprovações | argumentos legíveis (corpo do PR como texto), prévia do diff, custo até ali, escopos e TTL liberados, ConfirmDialog no lugar do `window.confirm`, histórico de decididas | PLUMBING |
| 1.7 Audit + Policies | `GET /audit` com filtros e botão "Verificar cadeia"; `GET /policies` e `POST /policies/simulate` com tela somente leitura + Simular (fecha a lacuna do E4 `[MVP]`; a função `Policy.evaluate` já é pura) | PLUMBING |
| 1.8 e2e | Playwright: login, submeter, ver deny, aprovar, concluir; checagem axe; job no CI | PLUMBING |

Pronto quando: `docker compose up`, criar o admin, e daí em diante tudo pelo navegador; os achados
2, 3, 4, 6 e 7 da auditoria fechados; e2e verde no CI; nenhuma tela com JSON cru ou "Carregando..."
sem esqueleto.

**Conferência da checklist (29/12/2026, na branch do #72, que reúne os nove PRs da fase):**

| Item | Resultado | Prova |
|---|---|---|
| Criar o admin e fazer o resto pelo navegador | ok, fora do Compose | job `e2e` do CI: entrar, submeter, ver o deny, aprovar, concluir; o admin por comando foi testado contra uma API local |
| O mesmo com `docker compose up` | **não conferido** | o e2e sobe os processos direto, sem o Compose |
| Achados 2, 3, 4, 6 e 7 da auditoria | ok | 2, 4 e 7 no #66; 3 e 6 no #67 |
| e2e verde no CI | ok | job `e2e` do #72 |
| Nenhuma tela com JSON cru | ok | busca por `JSON.stringify` e `JsonView` em `frontend/src`: só atrás de "Raw". Um objeto aninhado em argumento ou regra ainda cairia em JSON; nenhuma tool ou regra atual produz um |
| Nenhuma tela com "Carregando..." sem esqueleto | ok | todo estado de carga usa `Skeleton`, `TableSkeleton` ou `PanelLoading` |

Falta para fechar a fase: CI verde da `main` depois dos merges, a linha do journal (o arquivo ainda
está no #32) e a tag `v0.1.1`. A `v0.1.0` da Fase 0 também não foi criada.

### Fase 2: roteamento medido e resiliência (tag `v0.2.0`)

Objetivo: tornar verdadeiras as afirmações "mediu estratégias de roteamento" e "verificação
independente medida". É a fase de maior valor de entrevista.

| Trilha | Conteúdo | Tipo |
|---|---|---|
| 2.1 `providers/openai_compat.py` | mapeamento de chat-completions para `Completion`, `capabilities`, preços; teste com JSON gravado e, opcional, ida e volta real com Ollama local | PLUMBING |
| 2.2 `ResilientProvider` | timeout, retry em erro transitório, circuit breaker, fallback; grava `retries` e `fallback_from`; **ADR-011**: fallback decidido por tarefa, porque `raw_content` é específico do provider (ADR-016) | CORE |
| 2.3 router | `TaskProfile` heurístico; `FrontierAlways`, `CapabilityBased`, `CheapFirstEscalate`; `POST /tasks` aceita `routing_strategy` e `experiment_id` (`core/queue.py::enqueue`); worker escolhe o modelo por tarefa | CORE |
| 2.4 experimentos | tabelas `eval_runs` e `eval_results`; runner roda o dataset por estratégia; agrupamento por estratégia em `metrics/summary.py`; braço `coder_self` (CHECK de `verdicts.verifier`, mesma migração); spans na API | PLUMBING |
| 2.5 UI | tela Evals (rodadas e gráfico de custo por sucesso; Recharts, citada no briefing), filtro de estratégia em Métricas, campos no formulário | PLUMBING |
| 2.6 rodadas reais | A/B/C sobre `coding_v1`; self-review contra independente (escaped defects); tabelas datadas no README e em `docs/metrics.md`, com a ressalva de variância (10 tarefas) | CORE |

Pronto quando: checklist da semana 8 e critérios v0.2 do §42, com prova.

### Fase 3: gateway MCP e cadeia de suprimentos (tag `v0.2.1`)

Objetivo: tornar verdadeira a afirmação "MCP gateway with authn/authz/audit".

| Trilha | Conteúdo | Tipo |
|---|---|---|
| 3.1 gateway | SDK `mcp`; authn pelo JWT do run, authz pela policy por chamada, validação de schema, rate limit por agente (token bucket), allowlist de servers, audit e evento no trace; parte de `tools/gateway.py::execute` | **CORE** |
| 3.2 registro | tabelas `mcp_servers` e `skills`, `warden.lock`, recusa por hash diferente, sinalização de descrição envenenada, aprovação | CORE |
| 3.3 servers | `warden-repo` (listar, ler, `find_symbol` ainda stub), `warden-github` (`open_pr` migra, reusando `tests/fake_github.py`), `warden-security` (Semgrep, evidência `sast`) | PLUMBING |
| 3.4 UI | tela MCP Servers e Skills, com "hash mismatch" | PLUMBING |

Pronto quando: checklist da semana 9 (3 rejeições auditadas, rate limit com N+1 chamadas, hash
diferente não carrega, descrição envenenada sinalizada).

### Fase 4: contexto e guard (tag `v0.2.2`)

| Trilha | Conteúdo | Tipo |
|---|---|---|
| 4.1 guard | `guard/pipeline.py`: normalização (NFKC, zero-width, bidi), heurísticas, nível de confiança, delimitadores para conteúdo não confiável; entra entre `gateway.execute` e o `ToolResult` em `core/loop.py`, e o resultado vira evento para o replay não divergir; **ADR-014** (guard detecta, policy impõe) | **CORE** |
| 4.2 `injection_v1` | 10 casos; policy bloqueia 10/10; taxa de detecção do guard publicada como sair | PLUMBING |
| 4.3 contexto | `context/indexer.py` com `ast` da stdlib; `find_symbol`, `get_dependencies`, `find_callers`, `get_architecture_context` no `warden-repo`; **ADR-013** | PLUMBING |
| 4.4 experimento + UI | `context_v1` com e sem contexto (modelo real); abas Contexto e Segurança no Detalhe | PLUMBING |

Pronto quando: checklist da semana 10.

### Fase 5: governança de agentes e incidentes (tag `v0.3.0`)

| Trilha | Conteúdo | Tipo |
|---|---|---|
| 5.1 registry base | tabelas `agents` e `agent_versions`, FK em `tasks.agent_version_id`; `registry/manifest.py`; `registry/risk.py` (função pura, `risk_model: v1`, tabela de casos) | CORE |
| 5.2 fit + policy | `agent.*` e `risk` em `PolicyContext` e `policy/matchers.py::KNOWN_FIELDS`; manifest como deny implícito (regras DENY derivadas, sem mudar o motor); teto de escopo na emissão do token; `queue.claim` recusa agente revogado; ADR do modelo de papéis (`user.role`, `agent.role`, aprovador) | **CORE** |
| 5.3 lifecycle | `draft` até `revoked`, pipeline de admissão, aprovação por pessoa diferente do dono em risco alto, audit | **CORE** |
| 5.4 incidentes | tabela `incidents`; 6 detectores; contenção (cancelar, revogar `jti`, preservar o volume com marcador que o janitor respeita); postmortem; stub em `evals/datasets/from_incidents.yaml` | CORE |
| 5.5 UI | Agent Registry (linha de resumo, diff entre versões, detalhe do risco), Incidentes (timeline, postmortem), selo de risco nas Aprovações, coluna e filtro de agente em Tarefas | PLUMBING |

Pronto quando: checklist da semana 11 (menos o runtime opcional do Claude Agent SDK, que fica
fora), evals comportamentais em 12/12 e critérios v0.3 do §42.

### Fase 6: endurecer e publicar (tag `v0.3.1`)

| Trilha | Conteúdo | Tipo |
|---|---|---|
| 6.1 Compose de produção | api e worker sem root; conexão pelo papel `warden_app` (o append-only do audit passa a valer de verdade); segredos fora de volume de dev; healthchecks e restart; só o Caddy exposto, com TLS; proxy do socket do Docker para o worker (mitigação da ADR-012); backup do banco | **CORE** |
| 6.2 modo demo | `demo_mode`: usuário de demonstração, catálogo de cenários roteirizados (deny de `.env`, aprovação, rejeição, incidente, orçamento estourado), teto global, rate limit, reset periódico, dados semeados | **CORE** |
| 6.3 CD | workflow de deploy com ambiente protegido; cada deploy confirmado pelo Diogo; nota de rollback | PLUMBING |

Pronto quando: URL pública com TLS; o roteiro do visitante funciona do início ao fim; reiniciar a
VPS não perde dados; CI de segurança verde.

### Fase 7: portfólio (tag `v1.0.0`)

- Passada final de polimento (impeccable), responsivo, acessibilidade, estados vazios com dados reais.
- README final em inglês: pitch, diagrama, garantias, quickstart, métricas reais com data, dataset
  e versão do agente, screenshots, resumo do threat model, índice de ADRs, roadmap, "what I'd do
  differently". `docs/threat-model.md`. Journal consolidado.
- 10 screenshots do §49, GIF de 60 s, roteiro do vídeo.
- Issues de próximos passos com labels. Release `v1.0.0` com changelog.
- Linha do currículo reescrita com os **números medidos** (os "60%" e "3 para 1" do briefing são
  ilustrativos e saem). Pitch de 60 s.
- Teste de pasta limpa: clonar, `docker compose up`, seguir só o README.

## Tamanho, pontos de corte e riscos

| Fase | PRs estimados | Precisa de modelo real | Migração |
|---|---|---|---|
| 0 | 5 a 7 | sim | não |
| 1 | 8 a 10 | não | talvez 1 (usuários) |
| 2 | 6 a 7 | sim | 1 |
| 3 | 4 a 5 | não | 1 ou 2 |
| 4 | 4 | sim (só 4.4) | não |
| 5 | 6 a 7 | não | 2 |
| 6 | 3 a 4 | não | não |
| 7 | 3 a 4 | sim (vídeo) | não |

Total: cerca de 40 a 48 PRs. Ritmo observado nas ondas de outubro: 11 PRs em dois dias de sessão.

**Pontos de corte.** As fases 6 e 7 não dependem das fases 3, 4 e 5. Se o fôlego acabar depois da
Fase 2, pula-se direto para 6 e 7 e o projeto fica apresentável, com o resto listado como roadmap
(a linha do currículo perde só "MCP gateway"). Depois da Fase 3, a linha inteira é verdadeira.

**Riscos.**
1. A primeira rodada real deve revelar defeitos que o FakeProvider esconde. A Fase 0 reserva
   espaço para isso.
2. Custo dos experimentos é desconhecido até a primeira medição. O briefing usa US$ 0,15 a 0,42
   por tarefa como ilustração, não como dado. São cerca de 80 a 100 execuções de tarefa no total.
   As travas já existem (US$ 1 por tarefa, US$ 5 por rodada) e o teto global entra na trilha 0.4.
3. Dataset de 10 tarefas tem variância alta. Publicar com essa ressalva.
4. Socket do Docker em máquina pública equivale a root. Por isso o modo demo só roda cenários
   roteirizados.
5. Cerca de 45 PRs para revisar. Cada PR traz o conceito e o trade-off em um parágrafo, e os
   trechos CORE podem virar sessão de estudo guiado.

## Ordem de arranque

Sem depender de nada do Diogo: trilhas 0.1 (docs) e 0.2 (CI de segurança), em paralelo. Com #38
mergeado e o Docker ligado: 0.3 e 0.4. Com a chave no `.env`: 0.5.

## Verificação

- **Por PR:** `make lint`, suíte completa com o Docker livre, `make evals-behavioral`, checagens do
  frontend, RED antes do GREEN no histórico, tabela de evidência no corpo do PR.
- **Por fase:** a checklist "Pronto quando" da fase conferida item a item com comando ou clique
  (como na auditoria das semanas 1 a 5), CI da `main` combinada verde, verificação manual no
  navegador das telas novas.
- **Final:** teste de pasta limpa, roteiro do visitante na URL pública, cada afirmação do
  currículo apontando para um teste, uma tabela ou uma tela.
