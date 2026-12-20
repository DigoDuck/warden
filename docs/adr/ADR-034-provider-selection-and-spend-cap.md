# ADR-034: seleção de provider e teto de gasto global

**Status:** aceita · **Data:** 2026-12-19 · **PR:** `feat/provider-selection`

## Contexto

Até aqui o worker só sabia rodar com o `FakeProvider`: a `make demo` e os evals de código
escolhiam o provider cada um do seu jeito, e nada no sistema limitava quanto dinheiro uma fila
cheia de tarefas poderia gastar contra o modelo real. Para enviar uma tarefa pela UI e deixá-la
rodar de verdade com segurança, faltavam quatro coisas:

1. **Um só lugar que decide se um processo pode gastar.** Worker, demo e evals de código leem a
   mesma configuração e falham da mesma forma quando ela está errada.
2. **Segredos reais chegando ao worker do Compose sem entrar numa imagem.**
3. **Uma noção de "quando" para o gasto.** `model_calls` não tinha timestamp, então um teto sobre
   uma janela de tempo era impossível. A coluna `latency_ms` existia, mas ninguém a gravava.
4. **Um teto global que pare a fila antes de a conta crescer**, e que avise o usuário em vez de
   deixá-lo olhando uma tarefa que nunca começa.

Quatro fatos do código pesaram: `Worker.__init__` já recebia `provider_factory` (uma função sem
argumentos), o `FakeProvider` é stateful (cursor no roteiro, ADR-010), `queue.claim` é o único
ponto por onde todo worker passa, e o preço de um modelo vem de `providers/pricing.py::PRICES`,
cuja ausência só era descoberta depois de a chamada já ter sido paga (`UnknownModelError`,
ADR-032).

## Decisão

### D1. Nomes, tipos e defaults

| Variável | Campo de `Settings` | Tipo e default |
|---|---|---|
| `WARDEN_PROVIDER` | `warden_provider` | `Literal["fake", "anthropic"]`, `"fake"` |
| `WARDEN_MODEL` | `warden_model` | `str`, `"claude-opus-5-5"` (o `DEFAULT_MODEL` da ADR-032) |
| `WARDEN_DAILY_SPEND_CAP_USD` | `warden_daily_spend_cap_usd` | `Decimal`, `2.00`, `ge=0`, finito |
| `ANTHROPIC_API_KEY` | `anthropic_api_key` | `SecretStr`, vazio |

Os campos têm prefixo `warden_` em vez de um alias do pydantic ou do nome curto `provider`:
`PROVIDER` já é variável do Makefile (`make evals-coding PROVIDER=fake`), e um `PROVIDER`
exportado no shell viraria o worker sem ninguém perceber. Um alias exigiria `populate_by_name` e
brigaria com o mypy, que aqui roda sem o plugin do pydantic. O default é `fake`: o worker (e um
`python -m warden.demo` sem `--provider`) não gasta sem alguém escrever
`WARDEN_PROVIDER=anthropic`. **Isso não vale para os alvos do Make, que escolhem o provider
sozinhos:** `make demo` sempre passa `--provider anthropic` e gasta sempre que há uma chave
configurada; `make evals-coding` passa `--provider $(PROVIDER)` com `PROVIDER ?= anthropic` e
gasta, salvo com `PROVIDER=fake`; `make demo-fake` não gasta. A chave vira `SecretStr`, como o
token do GitHub, e entra nos segredos configurados do broker, então `redact()` a apaga por valor
dos eventos e dos atributos de span. Linhas de `print` e de log só estão protegidas pelo repr do
`SecretStr`; a redação dos logs estruturados é a trilha 0.3. Tudo é lido uma vez por processo
(`get_settings()` é cacheado): mudar o teto exige recriar `api` e `worker` com `docker compose up
-d` (um `docker compose restart` não relê o `.env`, e quem baixa o teto com `restart` continuaria
com o teto antigo, mais alto).

O teto padrão de US$ 2,00 equivale a cerca de oito tarefas no limite do próprio worker
(`Budget().max_usd = 0.25`). É o valor seguro provisório até o dono escolher o seu no `.env`.
`0` é permitido e significa "não reivindicar nada" (um interruptor de emergência, até com o
provider fake).

### D2. Uma fábrica, e o ponto de extensão

`warden/providers/factory.py::build_provider_factory(settings, *, fake_script, resume_aware)`
devolve uma função sem argumentos, que é exatamente o que o `Worker` já aceita. Para `fake`,
cada chamada constrói um `FakeProvider` novo (é stateful, e uma tarefa retomada não pode herdar a
posição de outra). Para `anthropic`, constrói **um** `AnthropicProvider` na partida e devolve
`lambda: provider` (é sem estado: um cliente e um nome de modelo; um cliente é um pool de
conexões). O ponto de extensão é um `match` com um `case` por provider terminando em
`assert_never`: o provider OpenAI-compatível será mais um `case`, e o roteador da semana 8
escolhe o modelo por chamada via `generate(model=...)`, com `warden_model` como o default que ele
sobrescreve. Sem registro, sem mecanismo de plugin.

### D3. Provider mal configurado falha na partida, e alto

`build_provider_factory` levanta `ProviderConfigError` quando (a) o provider é `anthropic` e a
chave está vazia, (b) o `warden_model` não tem preço, ou (c) o roteiro do fake não existe. Os
pontos de entrada transformam isso em `SystemExit(mensagem)`: o worker sai com código não zero, o
container mostra `Exited (1)` e a mensagem fica em `docker compose logs worker`. Essa é a saída
por má configuração; o worker também pode sair com um traceback durante uma execução real, quando
o provider levanta um erro (ver Consequências).

Emendas feitas depois da revisão da Task 1 (decisão do coordenador):

- **Chave só com espaços conta como ausente** (`strip()`): falharia apenas na primeira chamada
  com 401 (que não é cobrado).
- **Preço zero conta como sem preço** quando o provider é `anthropic`. Hoje só o `fake-model`
  tem preço zero para entrada e saída. Uma linha assim faria toda chamada custar 0 no banco e
  ficar invisível para o teto. A lista de "modelos conhecidos" na mensagem de erro deixa esses
  modelos de fora, para a mensagem nunca sugerir um modelo que seria recusado.
- **A ordem é parte da decisão:** as recusas do worker acontecem antes de `load_keys`, do
  engine do banco e de qualquer acesso ao Docker. Um teste fixa essa ordem apontando
  `JWT_PRIVATE_KEY_PATH` para um arquivo que não existe: se a recusa viesse depois, o erro seria
  outro.

A flag `--script` do worker passou a default `None` e é recusada quando `WARDEN_PROVIDER` não é
`fake`. `test_durability.py` e o caso 7 dos evals iniciam workers reais com `--script`; com um
`.env` dizendo `anthropic`, eles começariam um worker pago dentro da suíte de testes.

### D4. O que é "diário", e de qual relógio

Janela **deslizante de 24 horas, no relógio do banco**: `created_at > now() - interval '24
hours'`. O dia de calendário permitiria gastar o teto inteiro às 23:59 e de novo às 00:01; a
janela deslizante limita qualquer intervalo de 24 horas a um teto mais o estouro da D7, não pede
fuso horário configurável e é um predicado só. `now()` e `model_calls.created_at` vêm ambos do
Postgres (mesma regra de `tasks.started_at` em `queue._CLAIM`), então o relógio de worker e de
API nunca entra na conta. A variável mantém o nome DAILY porque é como o dono e o roadmap a
chamam; a documentação diz "últimas 24 horas". O custo: não existe um horário único de reset
para mostrar, a capacidade volta aos poucos conforme chamadas antigas saem da janela.

### D5. O que o teto conta, e a migração

Toda linha de `model_calls` no banco a que o processo está ligado: chamadas do agente, do
planner e do reviewer, de qualquer provider (as do fake custam 0), de qualquer tarefa, inclusive
as que `make demo` grava no banco de dev.

A tabela não tinha timestamp, o que o roadmap não previa. A migração
**`0010_model_call_time`** (a única desta trilha) adiciona `created_at timestamptz NOT NULL
DEFAULT now()` com o índice `ix_model_calls_created_at`. As linhas antigas são datadas pela
tarefa (`COALESCE(tasks.started_at, tasks.created_at)`): sem isso, o histórico inteiro cairia
"hoje" no dia da migração e contaria como gasto das últimas 24 horas. Na mesma migração, a
restrição antes do código: `CHECK (cost_usd >= 0)` (um custo negativo faria o teto contar a
menos) e `CHECK (latency_ms IS NULL OR latency_ms >= 0)`.

### D6. Onde o teto é aplicado

**No claim (autoridade) e na submissão (aviso); não no loop.**

- `core/queue.py::claim` recebe `daily_spend_cap_usd: Decimal | None` e devolve `None`, sem
  travar linha nem mudar nada, quando `spent_in_window >= cap`. É o único ponto por onde todo
  worker passa, então também segura tarefas já na fila antes de o teto ser atingido, tarefas
  re-enfileiradas por uma aprovação e leases expirados esperando reclaim. A consulta é um
  comando separado dentro da transação, não uma subquery do `_CLAIM`: os dois não são atômicos,
  de propósito (ver Consequências), e o SQL da janela fica definido uma vez em `core/spend.py`.
- `POST /tasks` responde **429** para uma submissão NOVA enquanto o teto está atingido. O
  enqueue sofre rollback: nenhuma linha de tarefa e nenhuma de auditoria. Um replay de uma chave
  idempotente já existente continua respondendo 200, senão um cliente que repete a chamada
  depois de perder a resposta ouviria que a tarefa que ele já criou não existe.
- Não no loop: checar o gasto global antes de cada chamada de modelo pararia tarefas em
  andamento (a D7 manda deixá-las terminar) e adicionaria uma consulta por iteração ao caminho
  mais quente.
- `None` significa "sem teto" e existe só para os evals de código e para testes que constroem um
  `Worker` ou o app direto. `core/worker.py::main` e `api/main.py` sempre passam o valor do
  `Settings`, que nunca é `None`.
- A comparação é `spent >= cap`, definida uma vez em `core/spend.py::cap_reached` e usada pelo
  claim, pelo log do worker e pela API: gastar exatamente o teto é atingi-lo, e `cap = 0` não
  reivindica nada.
- `make demo` não é barrado (é um comando manual do dono, com seu próprio `DEMO_BUDGET` de
  US$ 0,25), mas as linhas que grava contam para o teto.

### D7. Tarefas em andamento terminam; o pior caso tem limite

Cada tarefa já é limitada pelo próprio orçamento (`merge_budget`: o teto do worker,
`Budget().max_usd = 0.25`, a menos que a tarefa o estreite). Parar no meio desperdiçaria o que
já foi pago. Em qualquer intervalo de 24 horas, o pior caso é

`teto + W * (B + a + r)`

com `W` o número de tarefas simultâneas (uma por processo worker; o Compose roda um), `B` o
`max_usd` da tarefa, `a` o custo da única chamada do agente que cruza `B` (o loop confere
`spent > budget.max_usd` depois de cobrar) e `r` a chamada do reviewer, cobrada depois que o
agente termina. Com `W = 1`, `B = 0,25` e chamadas de algumas dezenas de centavos, dá algo como
teto mais US$ 1. **Isto é uma estimativa feita a partir da tabela de preços, não uma medição:**
nenhuma chamada real foi feita nesta trilha. A trilha 0.5 mede o custo real das chamadas.

### D8. O que o usuário vê quando está no teto

- Submissão nova: 429 com o detalhe fixo `spend cap for the last 24 hours reached; the task was
  not created` (estático, para não contar a cada submissor quanto foi gasto). A tela de envio
  mostra "O teto de gasto das últimas 24 horas foi atingido. A tarefa não foi criada; tente
  novamente mais tarde."
- Tarefa já na fila (ou re-enfileirada, ou com lease expirado): fica como está e é reivindicada
  quando a janela libera ou o teto sobe. O motivo aparece no log do worker, uma linha ao entrar
  no estado de teto e uma ao sair: `worker <id>: spend cap reached (US$ <gasto> of US$ <teto> in
  the last 24 h); not claiming` e `worker <id>: spend back under the cap; claiming again`. A
  linha de partida informa o provider e o teto, e o modelo só quando o provider é o real. Um banner
  na UI fica para a Fase 1.
- Rejeitado: falhar as tarefas da fila. O teto de dinheiro não é culpa da tarefa, e reenviar
  custa trabalho ao usuário.

### D9. Os evals ficam fora do teto, de propósito

`make evals-behavioral` roda o `FakeProvider` (custo 0) num banco descartável.
`make evals-coding` (dinheiro real) roda no seu próprio banco, `warden_evals_coding`, que o
runner apaga e recria: o teto do banco de dev não o enxerga, e um teto calculado dentro dele só
veria a própria rodada. O eval já tem limites próprios (US$ 1 por tarefa, US$ 5 por rodada), e
o `Worker` em processo dele usa `daily_spend_cap_usd=None`.

### D10. FakeProvider

O `fake-model` tem preço zero em `pricing.py`: as linhas custam 0, a soma não se mexe e o teto
nunca dispara, exceto com `cap = 0`, que para tudo de propósito. Nenhum caso especial para o fake
no código.

### D11. Segredos no Compose

Interpolação explícita, **só no worker**. O Compose interpola a partir do shell e do `.env` da
raiz na hora do `up`, então os valores existem apenas no ambiente do container em execução; o
`.dockerignore` da raiz exclui arquivos `.env` em qualquer profundidade (`**/.env`, `**/.env.*`,
com a exceção `!**/.env.example` depois), então nada chega a uma camada de imagem. Só `.env` não
bastava: ele casa apenas na raiz do contexto, e o `COPY backend/ ./` do Dockerfile levaria um
`backend/.env` para a imagem (o `Settings` lê `.env` do diretório de trabalho primeiro). Os
contextos de build são: `backend/Dockerfile` e `frontend/Dockerfile` com contexto na raiz do
repositório (este `.dockerignore`), e a imagem do sandbox com contexto em `sandbox-images/python`,
que só tem o Dockerfile e nenhum `.env`. Nunca rode `docker compose config` sem `--quiet`: ele
imprime os valores interpolados, chave inclusive. O worker recebe `WARDEN_PROVIDER`,
`WARDEN_MODEL`, `ANTHROPIC_API_KEY`, `GITHUB_TOKEN`, `GITHUB_REPO` e `GITHUB_API_URL`; a âncora
`&backend-env`, compartilhada, recebe, dos valores desta trilha, só o teto
`WARDEN_DAILY_SPEND_CAP_USD` (e `PYTHONUNBUFFERED`),
para `api` e `worker` concordarem num teto e a `api` nunca guardar segredo de modelo ou do GitHub.
Todo default interpolado é igual ao default do `Settings` (`fake`, `claude-opus-5-5`, `2.00`),
porque o Compose transforma `${VAR:-}` em string vazia e o pydantic lê um `WARDEN_PROVIDER` vazio
como valor inválido, não como "ausente". O worker e a `api` também recebem `PYTHONUNBUFFERED=1`:
um `print` num pipe é bufferizado, e as linhas de partida e de teto do worker são o que `docker
compose logs worker` precisa mostrar. Os testes de `tests/test_compose.py` fixam isso: o worker só
recebe as seis variáveis por interpolação do próprio nome (nenhum valor literal pode ser
commitado), a `api` recebe o teto e nenhum segredo, `api` e `worker` leem exatamente a mesma
string para o teto, os defaults do Compose (inclusive `GITHUB_API_URL`) batem com os do
`Settings`, a saída não é bufferizada, o `.dockerignore` exclui `.env` em qualquer profundidade, e
o worker não declara `restart:` (ver Consequências).

### D12. Testes e evals não leem o provider do `.env` do dono

O `Settings` lê `../.env`, e todo worker em subprocesso iniciado por um teste ou eval herda
`os.environ`. Quando o dono escrever `WARDEN_PROVIDER=anthropic` e uma chave real ali, `make test`
e `make evals-behavioral` iniciariam workers pagos. `backend/tests/conftest.py` fixa
`WARDEN_PROVIDER=fake`, `ANTHROPIC_API_KEY=""` e `WARDEN_DAILY_SPEND_CAP_USD=1000000` em
`os.environ` antes da coleta (variável de ambiente vence o `.env` no pydantic-settings), e o
subprocesso do caso 7 em `evals/runner.py` fixa o provider e o mesmo teto, a mesma técnica do
`isolate_github`. O teto é alto porque testes gravam linhas com preço e o teto não é o assunto
deles; os testes do teto passam valores explícitos.

Emenda depois da revisão da Task 1: `evals/tests` é coletado a partir da raiz do repositório e
nunca carrega `backend/tests/conftest.py`, então `evals/tests/conftest.py` carrega os mesmos
três pinos (e o mesmo `get_settings.cache_clear()`). Cada suíte tem um teste-guarda que confere
os três valores de `os.environ`, para que apagar o hook falhe em qualquer máquina.

### D13. `latency_ms`

A coluna já existia e nunca era escrita. A PR #38 já mede a latência das três chamadas (agente,
planner, reviewer) com `time.monotonic()` para o atributo do span; esta trilha reaproveita
exatamente esses valores. `events.add_model_call` e `events.record_model_call` recebem
`latency_ms: int` como argumento nomeado **obrigatório**, para um chamador futuro não poder
esquecer de medir. Linhas históricas ficam `NULL`.

## Alternativas consideradas

- **`Settings.provider` (env `PROVIDER`) ou alias do pydantic:** rejeitado na D1, pela colisão
  com a variável do Makefile e pelo atrito com o mypy.
- **Dia de calendário em UTC, ou num fuso configurado:** rejeitado na D4. UTC reseta às 21:00 em
  Salvador, o fuso configurado é mais uma setting, e ambos permitem dois tetos em dois minutos.
- **Teto só no claim, só na submissão, ou dentro do loop:** o claim sozinho deixa o usuário da UI
  olhando uma tarefa que nunca começa; só a submissão não segura o que já está na fila; o loop
  pararia tarefas em andamento e adicionaria uma consulta por iteração.
- **Parar tarefas em andamento ao cruzar o teto, ou falhar as da fila:** rejeitado nas D7 e D8.
- **Claim e `UPDATE` atômicos (subquery de gasto dentro do `_CLAIM`):** rejeitado na D6, a
  atomicidade não compraria nada e o SQL da janela seria definido em dois lugares.
- **`env_file: .env` nos serviços de backend:** empurraria a `DATABASE_URL` com `localhost` e
  toda outra linha do `.env` para todos os serviços. **Docker secrets** (`/run/secrets` lido
  pelo `secrets_dir` do pydantic-settings): adiado, porque quem lê `docker inspect` aqui já tem o
  socket do Docker, que é root no host (ADR-012); rever na VPS (Fase 6).
- **Fazer o eval de código ler o gasto do banco de dev:** adiado (D9); uma trilha futura pode
  fazê-lo.

## Consequências

- O worker não gasta sem `WARDEN_PROVIDER=anthropic`. `make demo` e `make evals-coding` escolhem o
  provider sozinhos: `make demo` gasta sempre que há chave; `make evals-coding` gasta salvo com
  `PROVIDER=fake`. Um worker pago mal configurado não chega a reivindicar nada: sai com `Exited
  (1)` e a mensagem no log.
- O teto é uma **segunda camada**. A primeira, a externa, é o limite de gasto do próprio provedor.
- **Um erro do provider derruba o processo do worker, e a fila para.** Confirmado no código: em
  `core/loop.py::run_task`, o único `except` em volta de `provider.generate` é o de `_RunStopped`
  (cancelamento, prazo, aprovação); `core/worker.py::run_claimed_task`, `run_once` (só
  `queue.LeaseLost` e, no claim, `_TRANSIENT_DB_ERRORS`) e `run_forever` não capturam mais nada, e
  `main` só captura `KeyboardInterrupt`. Qualquer exceção do provider que sobreviva às tentativas
  do próprio SDK (o padrão do SDK não foi verificado aqui) sobe até `asyncio.run`: o worker sai
  com traceback e código não zero (o `finally` de `run_once` ainda destrói o sandbox), e a tarefa
  continua `RUNNING`. Quando o lease expira, o próximo worker a reivindica pelo `_CLAIM` e a
  retomada refaz a chamada que falhou: o planner de novo, se `plan.recorded` não chegou a ser
  commitado, o turno do agente de novo (o `iteration.started` já está commitado, mas o
  `model.called` e a linha de `model_calls` não, então o replay mantém a mesma iteração), ou o
  reviewer de novo, se não há `verify.verdict`. Isso é
  comportamento do loop anterior a esta trilha, que só ficou alcançável agora, porque o
  `FakeProvider` nunca levanta. Consequência: um único erro transitório da API para a fila inteira
  até uma pessoa reiniciar o worker.
- **Por isso o serviço `worker` não tem política de `restart:` no Compose** (hoje não tem, e um
  teste em `tests/test_compose.py` impede que apareça sem alguém decidir). Com `restart:
  unless-stopped`, o caso do modelo sem preço abaixo viraria um laço pago e sem limite que o teto
  não enxerga. Se o worker sair com traceback durante uma execução real, leia o log antes de
  reiniciar: reiniciar repete a chamada paga. O tratamento de erro do provider no loop (falhar a
  tarefa gravando uma linha, e dar preço ou recusar um modelo de resposta desconhecido sem perder
  a linha) é uma trilha futura, e precisa existir antes de qualquer política de restart ou de
  deploy público.
- **Maneiras de o teto contar a menos** (registradas aqui para quem for operar o sistema):
  1. Uma resposta que nomeia um modelo sem preço levanta `UnknownModelError`
     (`providers/pricing.py::cost_usd`, chamado dentro de `events.add_model_call`) depois de a
     chamada ter sido paga, antes de qualquer linha ser criada. Pelo mecanismo acima, a exceção
     derruba o worker, e **cada início de worker repete a chamada paga e não registrada, até
     alguém intervir**: o limite correto é uma chamada por início de worker, não uma por tarefa, e
     a tarefa não termina (sem orçamento de `max_seconds`: com um, o turno do agente repetido acaba
     em `TIMED_OUT` em `_check_stoppable`, antes da chamada; o planner não tem essa checagem antes
     dele). A D3 fecha o caso do modelo configurado; o do modelo da resposta fica
     aberto. Não foi verificado qual `model` a API devolve na resposta para o modelo configurado
     (descobrir custa uma chamada); se for o mesmo nome configurado, o caso não ocorre.
  2. A linha de `model_calls` de **qualquer** chamada (agente, planner ou reviewer) é gravada
     (flush) mas só commitada no próximo checkpoint (ADR-019; no planner e no reviewer, junto com
     o evento e o veredito). Um crash ou lease perdido nesse intervalo desfaz a linha de uma
     chamada já paga, e a retomada a paga de novo: no máximo uma chamada por crash. Isso é
     anterior a esta trilha.
  3. O backfill da migração data as linhas pré-existentes pelo **primeiro** início da tarefa
     (`queue._CLAIM` mantém `started_at` depois de definido). Chamadas de uma tarefa iniciada mais
     de 24 horas antes da migração e retomada dentro da janela ficam datadas fora dela. O erro é
     sempre para o passado, nunca para o futuro, vale só para linhas anteriores à `0010`, e não
     teve efeito nos dados de dev (85 linhas, custo total zero: contagem somente leitura no banco
     de dev em 2026-12-19, antes da migração, feita na revisão da Task 3).
  4. Uma linha de preço com só um dos dois valores (entrada ou saída) em zero seria aceita pela
     fábrica e ficaria parcialmente não cobrada. Hoje não existe linha assim.
  5. Os evals de código rodam fora do teto (D9): num dia com rodada de eval, o gasto real pode
     chegar ao teto mais os US$ 5 do limite da própria rodada.
  6. O teto é calculado com a tabela de preços deste repositório, não com a fatura do provedor. Se
     a tabela estiver errada, o teto está errado. O limite do provedor é a guarda externa.
- **Comportamentos que valem uma linha cada:**
  - A checagem em `queue.claim` e o `UPDATE` não são atômicos, de propósito; o pior caso é o
    limite da D7 (uma tarefa a mais por worker).
  - A tela de envio mostra a mensagem do teto para **qualquer** 429 de `POST /tasks`. Se um rate
    limiter de reverse proxy responder 429 no futuro, a UI precisará distinguir os dois.
  - Quando um claim não devolve nada e há teto configurado, o worker lê o total gasto uma segunda
    vez, só para escolher a linha de log (fila vazia ou teto atingido).
  - Inferido pela leitura de `core/loop.py`, não executado: o prazo de `max_seconds` conta a
    partir do primeiro `started_at` e só desconta o tempo de espera por aprovação
    (`paused_seconds`). Uma tarefa retomada (re-enfileirada por uma aprovação, ou com lease
    expirado) que o teto segura continua acumulando tempo de relógio; se tiver orçamento de
    `max_seconds`, pode terminar `TIMED_OUT` na primeira iteração depois de reivindicada. Em geral
    nenhum gasto acontece nesse caso; a exceção é um lease que expirou durante o planejamento (sem
    `plan.recorded`): a retomada chama o planner antes do primeiro `_check_stoppable`, uma chamada
    paga e registrada, que o teto enxerga.
  - O Compose passa `GITHUB_TOKEN`, `GITHUB_REPO` e `GITHUB_API_URL` ao worker, o que antes não
    acontecia. Com token e repositório no `.env` da raiz, `build_publish_registry` devolve o
    registro de publicação (ADR-028), e uma tarefa concluída pela UI entra na fase de publicação e
    para em `WAITING_APPROVAL` (regra `open-pr-needs-human` da policy) em vez de terminar na hora,
    mas só quando o diff verificado tem arquivos: sem alterações, `_publish` devolve `SUCCEEDED` de
    imediato (`core/loop.py`), que é o caso do roteiro fake padrão do worker, que só lista e lê
    arquivos. Inferido da leitura do código e da policy, não executado.
- **Implantação.** Mudar o teto exige recriar `api` e `worker` (`docker compose up -d`; um
  `restart` não relê o `.env`). Provider e modelo só o worker lê. A migração `0010` precisa rodar
  antes dos processos novos: no Compose o serviço `migrate` roda primeiro, mas um `make worker`
  local depois de um `git pull` precisa de `make migrate` antes. Um worker novo contra um banco
  sem a migração falha na consulta de gasto com `ProgrammingError`, que é um `SQLAlchemyError` e
  portanto cai em `_TRANSIENT_DB_ERRORS`: o worker fica ocioso sem nenhuma linha de log, e a API
  responde 500 em `POST /tasks` (inferido pela leitura, não executado). Versões misturadas durante
  um deploy: um worker antigo contra um banco já migrado funciona, mas ignora o teto até ser
  recriado; uma API nova com um worker antigo responde 429 enquanto o worker antigo continua
  reivindicando.
- Um 429 de teto pede ação do operador (subir o teto ou esperar a janela), não retry imediato do
  cliente.
