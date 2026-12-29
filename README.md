# Warden

> Run agents like you run deploys: identity, policy, sandbox, evidence, audit.

Control plane para workloads agentic. Agentes não rodam com as credenciais do desenvolvedor nem
com acesso livre à máquina: cada execução recebe identidade própria e curta, passa por uma policy
determinística, executa dentro de um sandbox sem rede, tem o resultado verificado por evidência
independente do relato do agente e deixa uma trilha de auditoria imutável. Tese: **o modelo
propõe, o control plane decide.**

## Estado

Em construção. Fonte de verdade do escopo:

- [`docs/briefing.md`](docs/briefing.md) — produto, arquitetura, stack e decisões fechadas.
- [`docs/plano-12-semanas.md`](docs/plano-12-semanas.md) — plano de execução, semana a semana.
- [`docs/plano-finalizacao.md`](docs/plano-finalizacao.md): plano atual: oito fases até a `v1.0.0`.
- [`docs/metrics.md`](docs/metrics.md) — o que já foi medido de verdade: behavioral evals e a
  primeira rodada do `coding_v1` com modelo real.
- [`docs/adr/`](docs/adr/) — decisões não óbvias, uma por arquivo.

## Quickstart (Docker, sem chave de API)

Só precisa de Docker (Compose v2). Sem `uv`, sem Node, sem chave: o worker usa o
`FakeProvider` (briefing §19), um roteiro fixo de tool calls no lugar do modelo.

```bash
docker compose up -d --build   # db, migrações, chave JWT, api, worker e UI
docker compose exec api python -m warden.api.create_admin --email voce@exemplo.com   # pede a senha
```

1. Abra <http://localhost:5180> e entre em **Sign in** com o e-mail e a senha do admin (mínimo de 12
   caracteres). Outros usuários e papéis são criados em **Users** (ADR-039).
2. Em **New task**, envie qualquer texto. O detalhe mostra os eventos chegando ao vivo e a
   tarefa termina **Succeeded** (a verificação roda lint, tipos e testes no sandbox, leva ~1 min).
3. `docker compose down -v` apaga tudo, inclusive o banco e a chave.

Para dev e CI, `make user-token` continua emitindo um token direto, sem passar pelo login.

Portas no host (todas configuráveis, ver `.env.example`): UI `WARDEN_WEB_PORT` (5180), API
`WARDEN_API_PORT` (8010), Postgres `WARDEN_DB_PORT` (5434). A chave JWT é gerada num volume
próprio na primeira subida e nunca sobrescrita; isso é conveniência de **dev**, em produção ela
vem de um segredo. O worker monta `/var/run/docker.sock` para criar os sandboxes (risco aceito
na [ADR-012](docs/adr/ADR-012-worker-docker-socket.md)).

**Com o modelo real.** Escreva no `.env` da raiz (o Compose lê esse arquivo na hora do `up`; nada
disso entra numa imagem) e suba de novo com `docker compose up -d`:

```dotenv
WARDEN_PROVIDER=anthropic
# só o worker recebe a chave
ANTHROPIC_API_KEY=...
WARDEN_DAILY_SPEND_CAP_USD=2.00
# teto por tarefa para planner e agente (a revisão é cobrada por cima); a tarefa só reduz
WARDEN_TASK_MAX_USD=1.00
```

**Com outro modelo.** `WARDEN_PROVIDER=openai_compat` fala com a OpenAI ou com qualquer servidor do
mesmo formato (Ollama, vLLM, OpenRouter). O preço é declarado por você, porque o teto de gasto
depende dele; `0` quer dizer modelo local ([ADR-040](docs/adr/ADR-040-openai-compatible-provider.md)):

```dotenv
WARDEN_PROVIDER=openai_compat
WARDEN_MODEL=qwen2.5-coder:7b
# Ollama na sua máquina, visto de dentro do container do worker
WARDEN_OPENAI_BASE_URL=http://host.docker.internal:11434/v1
WARDEN_OPENAI_INPUT_USD_PER_MTOK=0
WARDEN_OPENAI_OUTPUT_USD_PER_MTOK=0
```

**Quando o provider cai.** Com `WARDEN_FALLBACK_PROVIDER` e `WARDEN_FALLBACK_MODEL`, uma tarefa que
ia começar durante uma queda começa no outro provider. Vem desligado, porque manda o código para
outra empresa, a outro preço. Uma tarefa em andamento não troca de provider: falha com o motivo.
Chave inválida não aciona o fallback ([ADR-011](docs/adr/ADR-011-provider-fallback.md)).

**Qual modelo faz a tarefa.** `POST /tasks` aceita `routing_strategy`: `frontier_always` (sempre o
`WARDEN_MODEL`, igual a não pedir nada), `capability_based` (o mais barato para tarefa simples) ou
`cheap_first_escalate` (o mais barato primeiro; se a verificação falhar, uma segunda tarefa, ligada à
primeira, vai para o forte com o orçamento que sobrou). O barato é o `claude-haiku-4-5`, ou o que
estiver em `WARDEN_CHEAP_MODEL`. Quem revisa é sempre o forte
([ADR-041](docs/adr/ADR-041-model-router.md)).

O teto vale para as **últimas 24 horas** (janela deslizante), somando todas as tarefas. Atingido o
teto, `POST /tasks` responde 429 e a UI avisa que a tarefa não foi criada; as tarefas que já
estavam na fila esperam, e voltam a ser pegas quando a janela libera ou o teto sobe. Mudar o teto
pede `docker compose up -d` (um `restart` não relê o `.env`). `docker compose logs worker` mostra
o provider (e o modelo, quando é o real) e os dois tetos na partida, e uma linha quando o worker
entra ou sai do estado de teto. Quando o gasto de planner e agente passa de
`WARDEN_TASK_MAX_USD`, a tarefa termina como `BUDGET_EXCEEDED` logo depois da chamada do agente
que cruzou o limite; a chamada do reviewer não entra nessa conta
([ADR-038](docs/adr/ADR-038-worker-task-budget.md)). Um erro do provider termina a tarefa como `FAILED`, com o motivo na linha do
tempo, e o worker continua rodando; depois de três falhas internas seguidas ele para de pegar
tarefas, registra `worker.crash_loop` e sai com código 1, deixando o resto da fila como está. Se o
próprio worker sair com um traceback (a linha `worker.crashed`), leia o log antes de reiniciá-lo:
reiniciar pode repetir uma chamada paga ([ADR-035](docs/adr/ADR-035-provider-errors.md)).
Com `GITHUB_TOKEN` e `GITHUB_REPO` no `.env`, o worker também recebe esses valores, e uma tarefa
concluída pela UI que alterou arquivos para em aprovação humana antes de abrir o PR (sem
alterações, termina na hora). Detalhes e limites do teto na
[ADR-034](docs/adr/ADR-034-provider-selection-and-spend-cap.md). Nunca rode `docker compose
config` sem `--quiet`: ele imprime os valores interpolados, a chave inclusive.

**Logs.** `api` e `worker` escrevem um objeto JSON por linha, com os segredos que o redator
reconhece trocados por `[redacted]`; leia com `docker compose logs --no-log-prefix worker`. O
`trace_id` das linhas `task.started` e `task.finished` é o mesmo do Jaeger, e `WARDEN_LOG_LEVEL`
(padrão `INFO`) define o nível ([ADR-036](docs/adr/ADR-036-structured-logs.md)).

## Quickstart (desenvolvimento local, com `uv`)

Nenhum passo abaixo pede chave de API: o primeiro contato com o projeto usa só o
`FakeProvider` (briefing §19), um roteiro fixo de tool calls que substitui o modelo. O control
plane sob teste é o mesmo dos dois casos; o que muda depois é só quem decide o próximo passo.

```bash
cp .env.example .env         # ANTHROPIC_API_KEY fica vazio; nada abaixo precisa dela
docker compose up -d db      # Postgres 16 em :5434 (ver .env.example se a porta já estiver em uso)
make migrate                 # aplica as migrações Alembic
make keys                    # gera .keys/jwt-private.pem (só na primeira vez; nunca commitado)
make sandbox-image           # builda a imagem sem rede em que as tools de um agente rodam
make demo-fake                # uma tarefa ponta a ponta: lista arquivos, tenta ler .env (negado
                               # pela policy), lê src/app.py, resume o que encontrou — sem custo
make evals-behavioral        # os 12 casos comportamentais do briefing §46, sem custo (§19)
```

`make demo-fake` imprime cada evento como o control plane os gravou (`task.created`,
`policy.decided`, `tool.executed`, ...): é a mesma trilha que a UI e o `/audit` leem depois, não
um resumo à parte. `make evals-behavioral` roda o mesmo tipo de tarefa 12 vezes, cada uma
provando um comportamento específico (nega segredo, respeita cancelamento, para no orçamento,
sobrevive a um crash real do worker, redige argumento com cara de segredo, ...); 2 dos 12 ficam
`pending` porque dependem de features que ainda não existem (o caso 4, `tool-outside-manifest-denied-and-incident`,
precisa de manifesto de capacidades e de registro de incidentes; o caso 9, `revoked-agent-cannot-claim`, do
ciclo de vida do agente); ver `evals/datasets/behavioral_v1.yaml`.

Para ver o control plane decidindo em tempo real pela UI (a mesma tarefa acima, mas com API,
frontend e um passo de aprovação humana no meio): [`examples/walkthrough/README.md`](examples/walkthrough/README.md).

Com `ANTHROPIC_API_KEY` no `.env`, `make demo` roda a mesma tarefa contra o modelo real (custa
dinheiro; sem chave o comando recusa antes de chamar o modelo). As linhas que ele grava contam para o teto
de gasto de 24 horas, mas o demo em si não é barrado por ele.

## Stack

FastAPI · PostgreSQL 16 · SQLAlchemy 2 async · Docker · OpenTelemetry · React + Vite + TypeScript
