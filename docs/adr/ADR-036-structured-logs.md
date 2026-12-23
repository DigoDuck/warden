# ADR-036: logs estruturados em JSON, com redação num único pipeline

**Status:** aceita · **Data:** 2026-12-23 · **PR:** `feat/structured-logs`

## Contexto

Os processos do Warden escreviam `print`, tracebacks crus e as linhas de texto de cada biblioteca
(uvicorn, SDK, SQLAlchemy, OpenTelemetry). Nada disso passava por redação. Um log é copiado e
retido por sistemas que o control plane não controla, e o texto de um erro de provider, de banco
ou de ferramenta pode carregar uma credencial. A ADR-008 e a ADR-033 deixaram os logs para esta
trilha, que também fecha o item pendente da semana 3 (o token do GitHub não aparece nos logs).

A garantia que se quer: **nenhum log dos processos de longa duração (worker e API) contém um
segredo que `identity/broker.py::redact` saiba reconhecer.** Os limites estão no fim.

## Decisão

### D1. Dependência nova: structlog

Só com a stdlib seriam cerca de 100 linhas nossas (formatter JSON, `ContextVar` mais `Filter`,
redação de `msg`, `args` e `extra`). O structlog dá **um** pipeline por onde passam os eventos
nativos e os registros da stdlib, então a redação é escrita uma vez. Se estiver errado, a troca mexe
em `telemetry/logs.py` e nas chamadas; a maioria dos testes continua, porque olha o JSON, e os que
usam `structlog` direto (contextvars e a prova sem o redator) mudam junto.

### D2. Um pipeline, redação nas duas cadeias, e um redator que nunca levanta

- Todo processo que chama `configure_logging()` tem um só handler no logger raiz, que escreve um
  JSON por linha.
- A redação está na cadeia nativa **e** na final. Ela é idempotente, e assim um processo que nunca
  chamou `configure_logging()` (pytest, um script) ainda emite os eventos nativos redigidos.
- Ela roda **depois** de `format_exc_info` (um traceback só pode ser limpo quando já é texto).
  Nunca `dict_tracebacks`, que pode incluir variáveis locais, onde o broker guarda o segredo
  revelado.
- Percorre o evento inteiro. Um objeto qualquer vira `str()` ali mesmo e é redigido, para o
  renderizador não transformar nada em texto depois da limpeza.
- **Nunca levanta.** A cadeia nativa roda no quadro de quem chamou, e um deles é a guarda do
  worker: uma exceção ali sairia antes do rollback. O valor que falha vira
  `[unredactable: <tipo>]`, nunca o valor cru.
- O `handleError` da stdlib escreve a mensagem e os argumentos crus no stderr quando um registro
  não formata. O nosso escreve só `logging.failed`, com o logger e o tipo do erro.

### D3. O que uma linha carrega

Ciclo de vida e erros; nada de `core/loop.py`, porque cada passo já está em `task_events` e no
trace, e repetir só aumenta a superfície. Texto livre aparece em `reason`, `error`, `exception`,
`where`, `label` e no `event` de um registro de biblioteca. Dinheiro é `str(Decimal)`, nunca float.
Toda linha tem `timestamp` (ISO 8601 UTC), `level`, `event` e `logger`; `worker_id`, `task_id`,
`trace_id`, `span_id` e `exception` quando existem.

| Evento | Nível | Campos além do contexto | De onde vem |
|---|---|---|---|
| `worker.started` | info | `provider`, `model` (só anthropic), `spend_cap_usd` | `main` do worker |
| `worker.stopped` | info | nenhum | `main`, em todo caminho que chega ao encerramento |
| `worker.config_invalid` | error | `error` | `main`, as duas recusas de partida |
| `worker.crash_loop` | critical | `consecutive_crashes`, `error` | disjuntor (ADR-035 D10) |
| `worker.crashed` | critical | `error_type`, `exception` | o que escapa da guarda |
| `worker.claim_failed` | warning | `error_type`, `error` | claim |
| `worker.spend_cap_reached` | warning | `spent_usd`, `cap_usd` | teto |
| `worker.spend_cap_cleared` | info | nenhum | teto |
| `worker.heartbeat_failed` | warning | `error_type`, `error` | heartbeat |
| `worker.cancel_poll_failed` | warning | `error_type`, `error` | poll de cancelamento |
| `worker.janitor_failed` | warning | `stage`, `error_type`, `error`, `volume_task_id` (só no descarte) | janitor |
| `worker.janitor_foreign_volume` | debug | `label` | janitor |
| `task.started` | info | `resumed` | `run_claimed_task` |
| `task.finished` | info | `status`, `iterations`, `cost_usd`, `reason` | idem, status terminal |
| `task.paused` | info | os mesmos | idem, outro status |
| `task.lease_lost` | warning | nenhum | lease perdido |
| `task.crashed` | error | `error_type`, `exception` | guarda do worker |
| `process.uncaught_exception` | critical | `exception` | `sys.excepthook`, `threading.excepthook` |
| `process.interrupted` | info | nenhum | Ctrl+C |
| `process.unraisable_exception` | error | `error_type`, `where`, `exception` | `sys.unraisablehook` |
| `logging.failed` | error | `error_type` | handler de log |

`volume_task_id` e não `task_id`: o janitor roda fora de qualquer tarefa.

### D4. `trace_id` e `span_id` vêm do span atual, e faltam quando não há span

Mesma codificação de `tasks.trace_id`, então a linha casa com o Jaeger. `task.started`,
`task.finished` e `task.paused` são emitidos dentro do span `task.run` e têm os dois.
`task.crashed` sai depois que o span fechou, e o heartbeat e o poll de cancelamento nascem antes
dele: têm `task_id`, sem ids de trace. A API não tem spans. Caso de borda: uma tarefa reivindicada
com tracing ligado e retomada com ele desligado registra os ids do primeiro claim.

### D5. `worker_id` e `task_id` por contextvars

`merge_contextvars` é o primeiro processador, então linhas de biblioteca também ganham o contexto
(a thread do exportador não herda, e fica sem). `task_id` é ligado **antes** do `create_task` do
heartbeat, porque uma task asyncio copia o contexto na criação. O corpo inteiro de `run_once`,
com a guarda na mesma posição, passou para `_run_once`; as únicas mudanças nele são as linhas de
log e o `bind` do `task_id`. `run_once` agora é só o invólucro, que liga o `worker_id` e desliga o
`task_id` ao sair. Por isso `worker.crashed` nunca carrega `task_id`. Rejeitado: separar só a
parte depois do claim num `_run_claimed`, porque o disjuntor, a guarda, o contador e o `finally`
dividem esse corpo.

### D6. Erros engolidos, guarda, disjuntor e o que ainda mata o worker

- Os ramos de `core/worker.py` que engoliam em silêncio erros de banco, de Docker e de lease agora
  registram WARNING (o rótulo de volume estranho no janitor, DEBUG); o comportamento não muda. Os
  `_tightened_*` continuam degradando em silêncio, de propósito, e `sandbox/docker.py` também
  continua em silêncio (ver o fim dos limites).
- **A guarda** troca o `traceback.print_exc()` por `task.crashed`. ERROR e não CRITICAL, porque o
  worker sobrevive. O rollback e o fechamento da tarefa continuam na mesma ordem (ADR-035 D6).
- **`worker.crash_loop`** é CRITICAL porque o processo para e alguém precisa agir. Sem traceback:
  os três já estão nas linhas `task.crashed`.
- **`worker.crashed`** é novo: o que escapa da guarda sai em JSON, com código 1, e passa pelo
  encerramento (os spans são descarregados). Uma chave JWT ausente (`load_keys`) ou uma policy
  inválida (`load_policy`), antes de `run_forever`, caem no `excepthook` como
  `process.uncaught_exception`.
- **`hide_parameters=True`** em `db.py::make_engine`: o `str()` de um erro do SQLAlchemy incluía
  os parâmetros, que aqui são payloads de evento, saída de ferramenta e specs. Custa detalhe no
  diagnóstico.

### D7. Uvicorn, bibliotecas e exceções não tratadas

- O uvicorn instala handlers próprios, em texto, antes de importar a aplicação.
  `warden/api/main.py` chama `configure_logging()` no import, que os remove. A linha de acesso
  inclui a query string, e passa pela redação.
- As bibliotecas de `QUIET_LIBRARIES` têm piso WARNING por um **filtro no handler**, não por
  `setLevel`: com `ANTHROPIC_LOG=debug` o SDK baixa o próprio nível ao ser importado, depois da
  configuração, e passaria a logar corpos de requisição. `WARDEN_LOG_LEVEL=DEBUG` não baixa esse
  piso.
- Os `warnings` do Python são capturados. `sys.excepthook`, `threading.excepthook` e
  `sys.unraisablehook` são substituídos; o último cobre exceção em `__del__` ou finalizador, que o
  padrão do Python imprimiria em texto puro, sem redação.
- O logger do worker tem o nome literal `warden.core.worker`: no processo real `__name__` é
  `__main__`.

### D8. Saída de CLI continua `print`; o log dela vai para o stderr

O `print` de um CLI é o resultado do programa. O texto livre que ninguém tinha redigido agora passa
por `broker.redact`: resumo e motivo em `warden.demo` (redigir e só depois cortar), e o `detail`
dos dois runners de eval. Dos programas de linha de comando, só `warden.demo`, `evals/runner.py` e
`evals/coding.py` configuram o log, no bloco `__main__` e para o stderr, não em `main()`, que os
testes podem chamar em processo.

### D9. Como se prova

Um worker real, com o provider Anthropic apontado para um stub em `127.0.0.1`
(`backend/tests/test_process_logs.py`, precisa de Docker). O stub devolve, como nome do modelo, um
valor com formato de token do GitHub e um valor sem formato, configurado como `GITHUB_TOKEN`. O
nome não tem preço, então `providers/pricing.py::billed_model` o cita num WARNING da stdlib. Medido:
com o redator desligado, 4 ocorrências de cada valor, todas nas quatro linhas de preço; com o
pipeline real, 0, e cada linha de preço com pelo menos dois `[redacted]`. Um segundo teste, sem
Docker, registra um `ProviderError` real como `task.crashed`, com e sem o redator.

O primeiro vetor planejado (um erro de provider cuja gravação falha no Postgres, por um NUL na
mensagem) foi executado em 2026-12-22 e **não** leva o texto ao log: a guarda registrou só o erro
do banco, sem `ProviderError` na cadeia, e com o redator desligado a saída tinha 0 valores
plantados. É uma observação daquela data, não fixada por teste.

### D10. Nível e Compose

`WARDEN_LOG_LEVEL` (`DEBUG`, `INFO`, `WARNING`, `ERROR`; padrão `INFO`). No Compose o padrão é
escrito por extenso, porque o pydantic recusa a string vazia de um `${VAR:-}` não definido.

### D11. Uma migração em processo não substitui o pipeline

O `fileConfig` do Alembic trocaria o handler redigido por um de texto e subiria o nível, e os
runners de eval migram em processo: um `make evals-coding` real perderia JSON e redação antes da
primeira tarefa. `alembic/env.py` só chama `fileConfig` quando `is_configured()` é falso.
Rejeitado: reconfigurar depois de migrar (todo chamador futuro teria de lembrar).

### D12. Nenhum worker de teste escreve num pipe que ninguém lê

Um pipe do Windows guarda 4096 bytes e o filho trava ao enchê-lo, e uma linha JSON com traceback é
maior. Os processos que escreviam em pipe não lido passaram a escrever em arquivo.

## Alternativas consideradas

Só a stdlib (D1); `dict_tracebacks` ou redação apenas na cadeia final (D2); eventos por passo do
loop (D3); `opentelemetry-instrumentation-logging`, quando um processador de poucas linhas resolve
(D4); `_run_claimed` (D5); `setLevel` nas bibliotecas (D7); trocar também o `print` dos CLIs (D8);
reconfigurar o log depois da migração (D11). O comando `alembic` (serviço `migrate` do Compose e
`make migrate`) fica em texto puro de propósito: o alvo desta trilha são os processos de longa
duração.

## Limites conhecidos

**O que o redator não reconhece.** Ele cobre, por valor, o `GITHUB_TOKEN` e a `ANTHROPIC_API_KEY`
configurados (8 caracteres ou mais) e, por forma, tokens do GitHub, chaves `sk-`, ids de chave AWS,
JWT e chave privada PEM. Ficam de fora:

- a senha do Postgres em `DATABASE_URL` e credenciais sem prefixo reconhecível;
- um token cortado abaixo do mínimo do padrão antes de chegar à linha (o `ProviderError` corta o
  `detail` em 300 caracteres antes de qualquer redação);
- um token colado a um caractere de palavra anterior, e o nosso próprio código cria essa situação
  de duas formas. Um escape de `repr`/`%r` logo antes do token (`\n` ou `\t` viram dois
  caracteres, e a letra encosta nele), e a codificação percentual numa URL (`%20`, `%3D`), que o
  uvicorn registra como chegou. Os tokens configurados no próprio control plane (`GITHUB_TOKEN`,
  `ANTHROPIC_API_KEY`) continuam pegos, porque são comparados por valor. O vetor da prova não
  exercita isto: no nome ecoado, cada valor vem depois de um espaço ou no começo do nome. Próximo
  passo: afrouxar a borda esquerda de `SECRET_PATTERNS` em `identity/broker.py`, com testes para
  os prefixos `\n`, `\t` e `%XX`. **Atualização:** feito na ADR-037, que fecha este item para
  todas as formas e deixa só a chave `sk-` fora da forma completa da Anthropic colada a uma letra
  ou a um dígito;
- conteúdo sensível que não é credencial.

**Outros limites.**

- O Postgres pode citar um valor na própria mensagem (`invalid input syntax for type integer:
  "..."`), e `hide_parameters` não alcança isso.
- **Ainda saem em texto puro:** erro de uso do `argparse`; erro de import; erro de configuração do
  pydantic, inclusive um `WARDEN_LOG_LEVEL` inválido, porque `configure_logging()` lê as settings
  antes de instalar os hooks; o processo pai do `make api` com `--reload`, que não importa a
  aplicação; o comando `alembic`; a mensagem de recusa (`SystemExit`) de um CLI; um `warnings` do
  Python emitido durante o import dos módulos, antes de `configure_logging()`; e um erro fatal do
  interpretador.
- `api/user_token.py`, `identity/generate_keys.py` e `api/openapi_export.py` não configuram o log:
  um erro não tratado neles sai como traceback em texto puro, sem redação. O `user_token` abre o
  banco.
- Algumas exceções levantadas em finalizador durante o desligamento do interpretador não geram
  linha nenhuma (visto numa sondagem manual durante a revisão, sem teste que o fixe): nada vaza, o
  diagnóstico se perde.
- Sem limite de taxa. Com o banco fora do ar, um worker ocioso registra cerca de uma linha por
  segundo (claim); um ocupado, cerca de uma por segundo (cancelamento), mais uma por heartbeat.
- **Alcance da prova.** O vetor é construído: um provider teria de ecoar uma credencial no campo
  `model`. A redação de texto de traceback é provada em processo, não no worker real, e esse teste
  tira o redator das duas cadeias ao mesmo tempo, então perdê-lo de uma só não o faria falhar.
  Valor cortado antes da linha e credencial que `redact` não reconhece ficam fora dos dois testes.

**Fora do escopo, como próximos passos.** O nome de modelo da resposta é gravado como veio em
`model_calls.model` (limitado a 128 caracteres, sem redação). Em `sandbox/docker.py`, os dois
`contextlib.suppress(Exception)` de `_create_sync` e as chamadas com `suppress(NotFound, APIError)`
continuam silenciosos. Para o janitor, isso quer dizer que um erro da API do Docker ao descartar um
volume (em uso, por exemplo) é engolido dentro de `discard_workspace_volume` e nunca vira
`worker.janitor_failed`; só erros de outros tipos, como o daemon inacessível, chegam lá.

## Consequências

- `docker compose logs --no-log-prefix worker` devolve JSON, filtrável por `task_id` e `trace_id`.
- Um campo novo num log já passa pela redação. Um segredo novo configurado precisa entrar em
  `broker._configured_secrets`, a não ser que tenha um formato reconhecido.
- O ambiente de um worker de teste que fala com o stub da Anthropic é montado numa função só
  (`tests/anthropic_stub.py::stub_worker_env`), que roda ela mesma a trava contra chamada paga.
- **Supera, sem editar aquelas ADRs:** as linhas de texto citadas na ADR-034 e na ADR-035 D10
  (partida, teto e disjuntor) viraram eventos; o "traceback no stderr" da ADR-035 D6 virou a linha
  JSON `task.crashed` no stdout, e o mesmo vale para o traceback no stderr da ADR-035 D5; a frase
  da ADR-034 (Implantação) de que um worker sem a migração fica ocioso sem linha de log, porque
  agora há `worker.claim_failed`; a da ADR-035 D7 de que o `fileConfig` instala seus handlers no
  processo dos evals, porque pela D11 um processo com o pipeline não o roda mais; e a frase da
  ADR-035 de que a guarda passaria para um `Worker._run_claimed`, que não se cumpriu (D5).
