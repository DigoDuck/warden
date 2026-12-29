# ADR-035: erro do provider termina a tarefa como FAILED, e a resposta sem preço é cobrada pelo modelo pedido

**Status:** aceita · **Data:** 2026-12-20 · **PR:** `fix/provider-errors`

## Contexto

A ADR-034 deixou registrado, em Consequências, que um erro do provider derruba o processo do worker
e que uma resposta com modelo sem preço faz o teto contar a menos. Esta ADR fecha os dois pontos
antes da primeira chamada real ao modelo (item 0.5 do plano de finalização). O defeito foi achado
por revisão, não por uma chamada que falhou.

**O defeito, na cadeia do código.** Em `core/loop.py::run_task`, a chamada
`provider.generate(...)` do agente está dentro de um `try` cujo único handler era o de
`_RunStopped` (cancelamento, prazo, aprovação). O planner (`_plan`, `planner.plan`) e o reviewer
(`_verify_and_finish`, `reviewer.review`) rodam dentro do mesmo `try`. `run_claimed_task` não
tinha handler; `Worker.run_once` só capturava `queue.LeaseLost` em volta da execução e
`_TRANSIENT_DB_ERRORS` no claim; `run_forever` e `main` não capturavam mais nada, além de
`KeyboardInterrupt`. Qualquer outra exceção terminava o processo.

A tarefa continuava reivindicável: o `_checkpoint` já tinha commitado `iteration.started` antes da
chamada; `queue.py` reivindica linhas `RUNNING` ou `VERIFYING` cujo lease expirou
(`DEFAULT_LEASE_SECONDS = 60`); e `core/replay.py` mantém a mesma iteração quando nenhum
`model.called` segue o `iteration.started`, então a retomada fazia a mesma chamada de novo. Com mais
de um worker o limite era pior do que a ADR-034 escreveu: cada worker vivo reivindicaria o lease
vencido, repetiria a chamada paga e morreria, um depois do outro.

**Três caminhos de chamada paga e não registrada**, todos depois de o provider cobrar e antes de
existir qualquer linha em `model_calls`:

1. O modelo da resposta sem preço: `UnknownModelError` em `events.add_model_call`, que roda depois
   de `generate` voltar.
2. Uma resposta sem `stop_reason`: `ValueError` em `providers/anthropic.py::from_anthropic_message`.
3. Uma resposta com `stop_reason` fora do `Literal` `StopReason` (por exemplo, um valor que uma
   versão nova da API acrescente): o `ValidationError` do pydantic, que é subclasse de
   `ValueError`.

**Observado** (host de desenvolvimento Windows, saída do worker redirecionada a um arquivo): um
processo de worker cuja execução levanta uma exceção não tratada sai com código 1 em cerca de 5
segundos (4,6 s com `ScriptExhausted`, no commit `c7c45fa`; 6,4 s com o SDK real sobre o stub, no
commit RED `2653012`). Contado depois da queda: zero containers de sandbox da tarefa (o `finally`
de `run_once` o destrói), o volume do workspace ainda lá, a tarefa ainda `RUNNING`, o lease sem
renovação e vencendo cerca de 60 segundos depois do claim. **Não observado no Compose**; na imagem
Linux só se checou o mecanismo do pipe descrito abaixo.

**Uma armadilha achada no caminho**, que parecia um worker zumbi: um teste que dá `stdout=PIPE` ao
worker e nunca lê o pipe faz o processo bloquear para sempre enquanto imprime o traceback final,
porque um pipe do Windows guarda 4096 bytes e o traceback encadeado tem cerca de 4,6 KB (um pipe do
Linux guarda 65536). No Compose o driver de log lê a saída sem parar (comportamento documentado do
Docker, não observado aqui). O teste desta trilha grava a saída do worker em arquivo.

**As decisões do dono, de 2026-12-20, que esta ADR implementa:**

1. Um erro do provider vira estado terminal da tarefa, com motivo gravado, e o processo do worker
   continua vivo e reivindicando.
2. A regra é `FAILED` na hora, sem re-enfileirar e sem retry do control plane: o SDK já tentou, e
   uma re-fila sem contador poderia repetir chamadas pagas.
3. Uma resposta que traz um nome de modelo sem preço é cobrada pelo preço do modelo PEDIDO, para a
   linha de custo nunca se perder.

## Decisão

### D1. Um `ProviderError` neutro, levantado por `providers/` e capturado por `core/`

`providers/base.py::ProviderError` carrega `provider`, `model`, `error_type`, `status_code`,
`detail` e, só quando uma resposta chegou, `usage` e `response_model`. Cada adapter traduz os erros
do seu próprio SDK (`raise ProviderError(...) from exc`, que mantém a exceção do SDK como
`__cause__`) e `core/` captura só `ProviderError`, sem importar `anthropic`. A ADR-016 mantém o
específico de provider atrás de `providers/`, e o adapter OpenAI-compatível (trilha 2.1) levantará
o mesmo tipo sem o loop mudar.

> **Atualização (ADR-011, dez/2026):** o erro também diz se foi queda (`transient`) e quantas
> tentativas o SDK fez (`retries`). Com um fallback configurado, uma queda na primeira chamada de
> uma conversa vai para o outro provider em vez de terminar a tarefa. A regra "sem retry do control
> plane" continua: nunca se repete a chamada no mesmo provider.

**Rejeitado:** capturar `anthropic.APIError` em `core/loop.py` (acopla o core a um SDK, e o
`FakeProvider` e o adapter futuro precisariam de cláusulas próprias); capturar `Exception` em volta
de `generate` (um bug do próprio loop, como um `KeyError` montando as mensagens, viraria um motivo
que culpa o fornecedor).

**Custo se estiver errado:** um tipo do SDK fora da base traduzida cai na D6, com o motivo interno.

### D2. Quais exceções contam como erro do provider, e as tentativas do SDK

`AnthropicProvider.generate` traduz (a) toda `anthropic.AnthropicError` levantada por
`messages.create`, depois das tentativas do próprio SDK, e (b) o `ValueError` do mapeamento de uma
resposta que chegou. O caso (b) leva o `usage` e o `model` da resposta, porque aquela chamada foi
cobrada. Não são traduzidos `CancelledError` (não é `Exception`) nem nada levantado fora de
`generate`. A fábrica passa `max_retries=ANTHROPIC_MAX_RETRIES` (2, ou seja, três tentativas)
explicitamente: a premissa da decisão 2 do dono ("o SDK já tentou") fica fixada por este
repositório, não por um default do SDK que uma atualização poderia mudar.

Fatos sobre o SDK, **lidos no código-fonte instalado** (`anthropic` 1.7.0), não executados contra a
API:

- A hierarquia: `AnthropicError` > `APIError` > `APIStatusError` (com `status_code` e
  `request_id`), `APIConnectionError` > `APITimeoutError`, `APIResponseValidationError`.
- O mapeamento de status: **529 vira `OverloadedError` e todo outro status `>= 500` vira
  `InternalServerError`**. Um 503 ou um 504 simples é, portanto, `InternalServerError`. Se as
  classes `ServiceUnavailableError` e `DeadlineExceededError` são levantadas em outro lugar: não
  verificado.
- Falhas de transporte são embrulhadas: `httpx2.TimeoutException` vira `APITimeoutError` e
  qualquer outra exceção de `send` vira `APIConnectionError`.
- Default de 2 retries (três tentativas), timeout de 600 s com `connect=5.0`, backoff de `0.5 *
  2**n` limitado a 8 s com jitter. São retentados: o header `x-should-retry: true`, os status 408,
  409, 429 e `>= 500`, erros de conexão e timeouts; `x-should-retry: false` vence;
  `retry-after-ms` e `retry-after` são respeitados quando positivos.
- `_strict_response_validation` é `False` por default, então `response.model` é qualquer string que
  a API mande.
- O `ValidationError` do pydantic é subclasse de `ValueError`.

O timeout de chamadas sem streaming, **lido no código-fonte instalado**
(`_base_client.py::_calculate_nonstreaming_timeout`, chamada de `messages.create` quando o cliente
tem o timeout default, o caso da nossa fábrica): ele nunca devolve um valor diferente de 600 s.
Com `max_tokens=16000`, o único valor que `AnthropicProvider.generate` usa, o tempo esperado
(3600 s vezes `max_tokens` sobre 128000) é 450 s, abaixo de 600, e o timeout fica em 600 s com
`connect=5.0`. Acima de cerca de 21 333 tokens o SDK levanta `ValueError` antes de qualquer
pedido (e também acima do limite de um modelo em `MODEL_NONSTREAMING_TOKENS`, os ids do Opus 4 e
4.1, com limite 8192, que os 16000 já ultrapassam; nenhum deles está em `PRICES`). Isso não é
`AnthropicError`, então escaparia de `generate` sem custo e cairia na guarda da
D6; hoje nenhum chamador pede isso.

**Não verificado:** se a API cobra uma requisição que terminou em timeout ou em 5xx.

**Rejeitado:** um conjunto menor (só `APIStatusError` e `APIConnectionError`) deixaria
`APIResponseValidationError` e as demais para a guarda genérica, com um motivo pior;
`max_retries=0` mais um retry do control plane contradiz a decisão 2.

**Custo se estiver errado:** uma classe de erro que não previmos aparece como "internal error" (D6);
a tarefa termina `FAILED` do mesmo jeito e o worker sobrevive.

### D3. Uma regra nos três pontos de chamada: `FAILED` na hora

Turno do agente, planner e reviewer terminam a tarefa `FAILED` com um `ProviderError`: sem
re-fila, sem retry, sem cair para "sem plano".

- **Agente:** decisão 2 do dono.
- **Reviewer:** imposto pela ADR-010 (não pode haver caminho até `SUCCEEDED` sem passar por um
  veredito). Nenhuma linha em `verdicts` e nenhum evento `verify.verdict`: uma linha de veredito diz
  o que um reviewer concluiu, e nenhum concluiu.
- **Planner:** a ADR-031 deixa passar um plano *malformado*, porque falhar uma tarefa pelo formato
  de um conselho é um mau negócio. Um erro do provider não é sobre o conselho: a próxima chamada vai
  ao mesmo provider segundos depois, e continuar só moveria a falha para uma chamada adiante (ou
  esconderia um 400 determinístico no pedido do planner). Uma regra só é mais fácil de defender e de
  testar. **Esta foi uma decisão do coordenador, sobre a recomendação do plano** (o dono aprovou a
  abordagem e a regra de `FAILED` na hora, foi avisado dos três vereditos e pode revê-los).
- **Rejeitado:** gravar `plan.recorded` com `malformed_reason: "provider error"` e continuar
  (esconde erro determinístico no pedido do planner e quebra o "uma regra"); re-fila com contador
  (exige coluna e migração, e é um retry do control plane, que a decisão 2 proíbe).
- **Custo se estiver errado (planner):** uma falha transitória do planner derruba uma tarefa que o
  coder poderia ter terminado. O usuário reenvia; nada é pago duas vezes.

### D4. O que se grava quando uma chamada falha, e em qual transação

Em ordem, tudo commitado pelo checkpoint terminal `_finish` já existente (uma transação, tudo ou
nada):

1. Uma linha em `model_calls` (`events.add_failed_model_call`): `provider`; `model` (o da resposta
   quando ela chegou, senão o pedido); `purpose` (`agent`, `planner`, `reviewer`); tokens e custo
   vindos do `usage` do erro quando uma resposta chegou, senão 0; `latency_ms` medida em volta da
   chamada; `error` com o texto do erro, redigido. A linha existe porque a tabela é a fonte de todo
   número de custo e de latência, e uma chamada que levou 600 s ou que consumiu tokens tem que
   aparecer ali.
2. Um evento novo, **`model.failed`**, com `purpose`, `provider`, `model`, `error_type`,
   `status_code`, `detail`, `latency_ms` e `cost_usd` (texto, como em `model.called`). A linha do
   tempo é o log de eventos, e `frontend/src/components/Timeline.tsx` desenha tipos desconhecidos
   pelo ramo `default` como JSON, então a falha aparece na UI sem mudar o frontend.
3. O caminho terminal de sempre, `_finish(session, task, "FAILED", ...)`: `status`, `spent` (com o
   custo da linha que falhou), `finished_at` do relógio do banco, revogação dos tokens da tarefa,
   `task.finished`, a entrada de auditoria e o checkpoint com a cerca do lease.

O `ModelCallFailed` (exceção interna do loop) é levantado dentro dos spans `model.generate`,
`planner.plan` e `review`, sem `trace_expected`, então eles ficam `ERROR` com
`error.type = "ModelCallFailed"`, e `task.run` fica OK com `warden.status = "FAILED"`. Não há
atributo de span novo, nem migração, nem ação de auditoria nova.

O replay fica como está e seguro: a tarefa é terminal, `queue.py` nunca reivindica `FAILED`, então o
log nunca é reexecutado, e `core/replay.py` ignora tipos de evento que não conhece.

**Rejeitado:** reusar `_RunStopped("FAILED", ...)` (tem `trace_expected = True`, o que esconderia a
falha no trace, e não carrega custo); uma coluna `model_calls.failure_kind` (migração para um valor
que `error` já guarda); nenhuma linha para a chamada que falhou (perderia a latência e os tokens do
caso de mapeamento).

**Custo se estiver errado:** mais um tipo de evento para desenhar direito na Fase 1.5, que já está
agendada.

### D5. O texto do motivo, seu prefixo e seu limite

- Erro do provider: `provider error in the <purpose> call: <ErrorType> <status>: <detail>` (sem o
  status quando não há). Exemplo: `provider error in the agent call: OverloadedError 529: ...`.
- Erro inesperado: `internal error: <TypeName>; see the worker log`. Só o nome do tipo: a mensagem
  de uma exceção arbitrária pode citar um caminho, um comando SQL ou a saída de uma ferramenta; o
  traceback completo vai para o stderr do worker.
- `detail` é cortado em `MAX_PROVIDER_ERROR_DETAIL_CHARS = 300` quando o `ProviderError` é
  construído. O motivo passa por `broker.redact` e é cortado em `MAX_REASON_CHARS = 500`. Os dois
  porque `audit.append` não redige seus `details`, e o motivo cai ali como está. O texto de erro do
  provider é não confiável (pode ecoar conteúdo do pedido).
- Os prefixos são exportados por `core/loop.py` (`PROVIDER_ERROR_REASON_PREFIX`,
  `INTERNAL_ERROR_REASON_PREFIX`) para quem os consome (`evals/coding.py`), como
  `evals/coding_checks.py` já casava `reached max_iterations`. Um teste fixa o formato.
- **Custo se estiver errado:** mudar o formato do texto depois quebra o casamento dos evals, e por
  isso o teste.

### D6. Uma guarda de último recurso no worker, com regra de re-raise

`Worker.run_once` ganhou um `except Exception` depois do `except queue.LeaseLost` em volta da
execução. Ele imprime o traceback no stderr, faz rollback da sessão da execução e fecha a tarefa
numa sessão nova (`Worker._fail_after_crash`, que chama `loop.fail_after_internal_error`), pelo
mesmo `_finish` e com a mesma cerca de lease, com o motivo interno da D5, com o que a tarefa
gastou e com o número da última iteração que ela começou (o maior `n` dos eventos
`iteration.started`). Depois disso `run_once` devolve esse resultado e o worker segue
reivindicando.

**A regra de re-raise:** o worker só sobrevive a uma exceção se registrou a tarefa como terminal.
Se fechar a tarefa levantar qualquer coisa que não seja `LeaseLost`, a exceção sobe e o worker
morre como antes. `LeaseLost` quer dizer que outro worker é dono da tarefa: devolve `None` e deixa o
workspace em paz. Uma tarefa que já não está `RUNNING` nem `VERIFYING` (já terminal, ou parada em
`WAITING_APPROVAL`) não é tocada (`None`).

**Por que:** "um worker morto deixa uma tarefa `RUNNING` que paga de novo na retomada" vale para
todo bug que dispara depois de uma chamada paga (`ScriptExhausted`, `UnknownModelError` quando nem o
modelo pedido tem preço, um `KeyError` no loop), não só para erro de provider. "Um `except` largo
esconde bugs" é respondido tornando o bug alto e permanente: traceback no stderr, o tipo da exceção
no motivo da tarefa, a entrada de auditoria, uma tarefa `FAILED` nas métricas e um span `ERROR`.
Nunca um retry silencioso. A regra de re-raise impede o defeito oposto: um worker vivo que não
conseguiu fechar uma tarefa a reivindicaria depois do lease e entraria num laço de chamada paga,
que é exatamente o que a política de restart proibida faria.

**Erros de banco no meio da execução entram na guarda.** Antes eles derrubavam o worker e a tarefa
retomava depois de um restart humano; agora a tarefa termina `FAILED` se o banco já voltou quando a
guarda escreve, e o worker morre como antes se não voltou. **Decisão do coordenador, sobre a
recomendação do plano**, que o dono pode rever.

**Rejeitado:** guardar só erros de provider (deixa todo outro bug pós-pagamento como fila morta e
chamada paga repetida); uma guarda que registra e continua sem fechar a tarefa (laço de reclaim);
commitar as linhas pendentes da execução antes de falhar (é o resíduo 2 da ADR-034, fora do
escopo; a guarda faz rollback delas).

**Custo se estiver errado:** um erro transitório falha uma tarefa que uma retomada talvez
terminasse. É visível, reenviar é grátis e nada é pago duas vezes. E um erro determinístico falha
toda tarefa que o worker pegar, uma chamada paga por tarefa quando ele dispara depois da chamada;
o disjuntor da D10 limita isso a até três execuções que caem por processo de worker (risco
residual 6).

### D7. Uma resposta com modelo sem preço é cobrada pelo preço do modelo pedido

`providers/pricing.py::billed_model(response_model, requested_model)` devolve o modelo da resposta
quando ele tem preço; senão o pedido, quando esse tem; senão levanta `UnknownModelError` como antes.
Uma função só, usada por `events.add_model_call` (nos três pontos de chamada) e por
`events.add_failed_model_call`.

- O modelo pedido chega à linha pela `Completion`: campo novo `Completion.requested_model:
  str | None = None`, preenchido pelo `AnthropicProvider` e pelo `FakeProvider`. `None` (uma
  `Completion` montada à mão num teste antigo) mantém o comportamento de antes.
- **O que fica gravado:** `model_calls.model` guarda o nome que a API devolveu (o registro de quem
  respondeu, semântica inalterada); `cost_usd` usa o preço do modelo cobrado. Um `SELECT DISTINCT
  model FROM model_calls` mostra o nome devolvido ao lado dos que têm preço. O nome devolvido é
  cortado em 128 caracteres, a largura da coluna: é texto não confiável, e um nome maior faria a
  linha de uma chamada paga falhar ao gravar.
- **Visibilidade:** cada fallback registra um WARNING no logger `warden.providers.pricing` ("model
  %r has no price; billed at the price of the requested model %r"). Sem logging configurado, o
  handler de último recurso do Python escreve no stderr, então `docker compose logs worker` o
  mostraria (inferido do comportamento da stdlib, não observado no Compose). O evento
  `model.called` já carrega o `model` da resposta, então a primeira chamada real mostra na linha do
  tempo que nome a API devolve; a correção depois disso é uma linha em `PRICES`.
- **Mudança em `backend/alembic/env.py`:** `fileConfig(..., disable_existing_loggers=False)`. Uma
  migração em processo (o runner de evals, os testes) desabilitava todo logger que já existisse, o
  que teria escondido esse WARNING em `make evals-coding`, o caminho das primeiras chamadas reais.
  O `fileConfig` ainda instala os handlers do `alembic.ini` no logger raiz daquele processo (a
  trilha 0.3 trata disso). Um teste em `tests/test_migration_0010.py` fixa o comportamento.
- **Com os dois modelos sem preço, ainda levanta.** Não é alcançável pelos pontos de entrada
  configurados: o worker, `warden.demo` e `evals/coding.py` constroem o provider com
  `build_provider_factory`, que recusa na partida um `WARDEN_MODEL` sem preço ou de preço zero
  (ADR-034 D3), e o `fake-model` tem preço. É alcançável só por um chamador futuro de
  `generate(model=...)` com um nome sem preço (o roteador da semana 8). Então a D6 termina a tarefa
  `FAILED` depois de uma chamada paga e não registrada, que nunca se repete. Há um teste da guarda
  para esse caso: a tarefa termina `FAILED` com `internal error: UnknownModelError; see the worker
  log`, nenhuma linha de `model_calls` existe para ela, e ela não roda de novo.
- **Rejeitado:** o fallback copiado nos três pontos de chamada (três cópias); guardar o nome pedido
  em `model` (perde a evidência do que a API devolveu); cobrar o modelo desconhecido pela linha mais
  cara (inventa um número); uma coluna `priced_as` (migração para um fato derivável de `PRICES`).

### D8. Efeitos fora do loop

- `evals/coding.py::run_item`: antes, um erro do provider escapava de `worker.run_once` e o item
  virava `state="error"` ("o harness ou o provider quebrou; não é resultado do modelo, nunca é
  publicado"). Agora a tarefa termina `FAILED`, e sem mudança o item seria pontuado como
  `tests_fail` e publicado como falha do modelo. Então `run_item`, depois de `read_back`, devolve
  `state="error"` com o motivo como `detail` quando o status é `FAILED` e o motivo começa com um dos
  dois prefixos da D5. O item carrega custo, tokens, latência, iterações e chamadas de ferramenta,
  para o teto da rodada continuar contando o que ele gastou. O teste escondido não roda.
- `evals/runner.py` (behavioral): sem mudança. Só roda o `FakeProvider`, e `run_case` já transforma
  qualquer exceção em caso falho.
- `warden.demo`: sem mudança. Chama `run_task` direto, então um erro do provider agora imprime
  `status FAILED` e o motivo e sai com 1, em vez de um traceback.
- `metrics/summary.py`: sem mudança. `by_status` já conta `FAILED`, e a linha que falhou soma o
  custo real (0 se a resposta não chegou).
- **UI: sem mudança nesta trilha** (D4: `model.failed` aparece pelo ramo JSON da linha do tempo).
  **Decisão do coordenador, sobre a recomendação do plano**, que o dono pode rever; renderizar o
  evento direito já está agendado para a Fase 1.5.

### D9. Como a falha é causada nos testes

- **Em processo:** `tests/anthropic_stub.py` monta um `AsyncAnthropic` real sobre
  `httpx2.MockTransport`, com uma fila de respostas HTTP roteirizadas. O código real do SDK (pedido,
  retry, status para exceção) roda; só a rede é trocada.
- **Entre processos:** o mesmo stub servido por `http.server.ThreadingHTTPServer` em `127.0.0.1`,
  com o worker iniciado em subprocesso real com `WARDEN_PROVIDER=anthropic`, `ANTHROPIC_BASE_URL`
  apontando para o stub, uma chave falsa e `NO_PROXY=127.0.0.1,localhost`. O teste confere, em
  processo e antes de iniciar o worker, que um cliente montado sob o mesmo ambiente tem essa URL
  base, para nenhum pedido poder sair da máquina. Nenhuma chamada real à API em lugar nenhum.
- **Verificação do Compose sem custo:** o `FakeProvider` ganhou um passo `error:` roteirizado que
  levanta `ProviderError`, e `examples/provider-error-script.yaml` o usa.
- **Rejeitado:** uma classe de provider escrita à mão que levanta `ProviderError` (pula o SDK e o
  adapter, o código que decide a classe da exceção); monkeypatch em `messages.create` (o mesmo
  problema).

### D10. Disjuntor: três falhas internas seguidas param o worker

Decisão do dono: "o worker para de pegar tarefas depois de 3 falhas internas seguidas". Sem isso, a
D6 deixa um furo: um bug determinístico que dispara depois de uma chamada paga custa uma chamada
paga por tarefa da fila (risco residual 6).

- **O contador mora no objeto `Worker`** (`_consecutive_crashes`), em memória e por processo, de
  propósito. O limite que o dono pediu é "por worker"; o reinício por um humano é o reset; uma tabela
  seria uma migração por causa de um contador. O limite é a constante `MAX_CONSECUTIVE_CRASHES = 3`
  em `core/worker.py`.
- **O que conta:** +1 cada vez que o `except Exception` de `run_once` termina de tratar uma queda,
  tenha `_fail_after_crash` devolvido um resultado ou `None` (uma queda é uma queda, de quem quer que
  seja a tarefa agora). Se o próprio fechamento levantar, a regra de re-raise da D6 já mata o worker.
- **O que zera:** só o caminho normal de `run_once`, logo depois do `session.commit()`. Toda execução
  que volta normalmente zera, qualquer que seja o status final (`SUCCEEDED`, `TIMED_OUT`, um `FAILED`
  por erro de provider, uma tarefa parada em `WAITING_APPROVAL`): ela chegou ao próprio fim sem
  exceção não tratada. Fila vazia, claim barrado pelo teto, erro transitório de banco no claim e
  `LeaseLost` não mexem no contador (lido em `core/worker.py::run_once`, não executado).
- **Por que três:** é um julgamento. Uma queda pode ser a entrada ruim de uma tarefa, duas podem ser
  coincidência, três seguidas sem nenhuma execução terminando normalmente entre elas é o mesmo bug
  toda vez.
- **Fail-closed, em `run_once`:** no topo, antes do claim, se o contador chegou ao limite ele levanta
  `CrashLoop` (um `RuntimeError`, com a mensagem montada num lugar só: quantas execuções seguidas
  caíram, que o worker não pega mais tarefas, que as da fila continuam na fila e que os tracebacks
  estão acima no log). A recusa fica em `run_once`, não em `run_forever`, para que nenhum chamador que
  repita `run_once` a contorne. A terceira tarefa que caiu já foi tratada por inteiro (o `finally`
  rodou na chamada anterior); a quarta nunca é reivindicada e fica `QUEUED` com `claimed_by` nulo. O
  contador não zera depois do disparo: só um processo novo começa do zero.
- **`main()` sai com 1 e ainda limpa:** captura `CrashLoop` ao lado de `KeyboardInterrupt`, imprime
  `worker <id>: <mensagem>` no stderr, roda o mesmo encerramento de antes (fecha o engine,
  descarrega o tracing) e devolve 1 em vez de 0. Testado: o processo real sai com 1 e o log tem a
  linha tratada `worker <id>: ...`, `worker stopped` e exatamente três tracebacks. O descarregamento
  do tracing nesse caminho **não foi verificado** (os testes rodam sem coletor).
- **Rejeitado:** o contador no banco (uma migração, e compartilhá-lo entre workers é outra decisão);
  uma configuração ou variável de ambiente para o limite (superfície nova para um número que ninguém
  ainda precisou mudar); parar só em `run_forever` (um chamador de `run_once` o contornaria); contar
  erros de provider (uma indisponibilidade não é um bug do código; é da trilha 2.2).
- **Custo se estiver errado:** três é pouco demais se um dia três tarefas ruins seguidas forem
  normais: o worker para e o operador o religa depois de ler o log, o que é visível e grátis. É
  demais se cada queda custa caro: até três execuções que caem por processo (cada uma com as
  chamadas pagas que fez antes de cair, limitadas pelo orçamento da tarefa).

## Alternativas consideradas

Cada alternativa rejeitada está na decisão a que pertence: capturar `anthropic.APIError` em
`core/loop.py` ou capturar `Exception` em volta de `generate` (D1); um conjunto menor de exceções ou
`max_retries=0` com retry próprio (D2); cair para "sem plano" ou re-enfileirar com contador (D3);
reusar `_RunStopped`, uma coluna `failure_kind` ou nenhuma linha (D4); guardar só erros de provider,
guardar sem fechar a tarefa ou commitar as linhas pendentes (D6); fallback em três cópias, nome
pedido em `model`, linha mais cara ou uma coluna `priced_as` (D7); uma classe de provider à mão ou
monkeypatch (D9); o contador no banco, uma configuração para o limite, parar só em `run_forever` ou
contar erros de provider (D10). Proibidos nesta trilha: a política de `restart:` do worker e
qualquer retry, backoff ou re-fila pelo control plane. Fora do escopo e agendados: o adapter
OpenAI-compatível (trilha 2.1) e o `ResilientProvider` (trilha 2.2).

## Consequências

- **O comportamento agora.** Um erro do provider que sobrevive às tentativas do SDK termina a tarefa
  `FAILED`, com a linha em `model_calls`, o evento `model.failed`, a entrada de auditoria, os tokens
  revogados e o motivo na linha do tempo. O worker continua reivindicando. Qualquer outra exceção
  que escape do loop passa pela guarda da D6 e também termina a tarefa `FAILED`, com o tipo no
  motivo e o traceback no log. Nada no control plane repete uma chamada que falhou. Isto supera o
  que a ADR-034 dizia sobre o worker cair.
- **Os seis riscos residuais:**
  1. Uma chamada cuja resposta nunca chegou (timeout, conexão derrubada) pode ainda ter sido cobrada
     pelo provider, e fica com uma linha de `cost_usd = 0`. **Não verificado** de nenhum dos dois
     jeitos. O SDK também pode ter pago uma tentativa que deu timeout antes do seu retry.
  2. Os dois modelos sem preço (D7): uma chamada paga e não registrada, tarefa `FAILED`, nunca
     repetida. Testado na guarda.
  3. O resíduo 2 da ADR-034 (a linha de `model_calls` gravada, ainda não commitada) continua como
     está, e a guarda agora faz rollback dessa linha em vez de o processo morrer com ela.
  4. Uma chamada que trava é limitada só pelo timeout do SDK vezes três tentativas, cerca de 30
     minutos (3 x 600 s, mais um backoff de segundos; os números da D2, lidos no SDK, e o timeout
     fica em 600 s com o único `max_tokens` usado). O lease se mantém vivo pelo heartbeat, e um
     cancelamento só faz efeito depois que a chamada volta. Se a chamada então falha (por exemplo um
     `APITimeoutError`), a tarefa termina `FAILED` com o motivo do provider, não `CANCELLED`, embora
     o cancelamento tenha sido pedido.
  5. A política de `restart:` continua proibida (abaixo).
  6. Um erro determinístico que dispara depois de uma chamada paga se repete até três vezes por
     processo de worker: a guarda fecha a tarefa `FAILED`, o worker pega a próxima, que paga a mesma
     chamada e falha do mesmo jeito, e na terceira queda seguida o disjuntor da D10 o faz parar e
     sair com 1, deixando o resto da fila `QUEUED`. O limite é de até três execuções que caem por
     processo, cada uma com as chamadas pagas que fez antes de cair, limitadas pelo orçamento da
     tarefa (o disjuntor conta execuções, não chamadas). Antes da guarda o worker morria na
     primeira. O limite não cobre: vários workers (cada um tem o seu contador, então o custo se
     multiplica pelo número deles); um reinício, que zera a contagem; quedas intercaladas com
     execuções normais, que nunca disparam o disjuntor; e `make evals-coding` e os evals
     comportamentais, que montam um `Worker` por item, então ali o limite continua sendo o tamanho
     do dataset. Uma indisponibilidade do provider continua esvaziando a fila (inalterado, trilha
     2.2). Se o erro cai entre o flush da linha de `model_calls` e o checkpoint seguinte (o resíduo
     2 da ADR-034), a guarda desfaz a linha e o teto de 24 h não vê essas chamadas: o limite são as
     três execuções que caem por processo do worker (o tamanho do dataset, em `make evals-coding`),
     não o teto. Se cai depois do checkpoint, cada linha está gravada e o teto segura. Um erro
     determinístico antes de qualquer chamada, dentro da execução guardada, falha três tarefas sem
     custo e então para o worker; fora dela (`Sandbox.create`, `self._provider_factory()`) o worker
     morre na primeira tarefa, como antes (lido em `core/worker.py::run_once`, não executado). O
     sinal para o operador é o worker sair com 1 e uma sequência de tarefas `FAILED` com o mesmo
     `internal error: <tipo>`; ler o log antes de religá-lo é a resposta.
- **Uma indisponibilidade do provider esvazia a fila.** Enquanto o provider estiver fora do ar o
  worker continua reivindicando, e cada tarefa da fila termina `FAILED` na sua primeira chamada de
  modelo, depois das tentativas do próprio SDK. Nenhuma espera entre tarefas e nenhum disjuntor para
  erros de provider existem hoje (o da D10 conta só quedas internas, não erros de provider): são da
  trilha 2.2 (`ResilientProvider`). Quem enviou as tarefas precisa reenviá-las. É o preço da regra
  do dono (falhar na hora, sem retry do control plane), aceito porque a alternativa sem contador
  poderia repetir chamadas pagas.
- **Limites conhecidos da guarda:**
  1. Ela não olha um cancelamento pendente. Se um cancelamento do usuário mata o sandbox e uma
     chamada seguinte ao sandbox levanta algo que o loop não trata, a tarefa é gravada `FAILED` com
     `internal error: <tipo>` em vez de `CANCELLED`. Antes desta trilha esse caso derrubava o
     worker.
  2. Ela faz rollback da sessão da execução, então uma linha de `model_calls` gravada mas ainda não
     commitada se perde com ela (resíduo 2 da ADR-034, inalterado).
  3. O worker sobrevive sem fechar a tarefa só quando não há nada a fechar: o lease passou para
     outro worker, a tarefa já é terminal, está parada em `WAITING_APPROVAL` (ou voltou para
     `QUEUED` depois de uma aprovação), ou a linha sumiu.
  4. A regra de re-raise é testada no nível da função (um banco fora do ar faz o fechamento
     levantar), não matando um processo de worker.
- **O que continua fora da guarda.** A guarda cobre a chamada de `run_claimed_task`, incluindo a
  construção dos seus argumentos (`build_registry`, `Verifier`, `ProviderReviewer`,
  `ProviderPlanner`, `build_publish_registry`), e nada mais. Ainda podem derrubar o processo: um
  erro não transitório no claim, `Sandbox.create` depois do claim, o `session.get` e o
  `merge_budget` que precedem a execução, `provider = self._provider_factory()` (relê o roteiro
  YAML do `FakeProvider` a cada claim; pode levantar, sem chamada paga), o `session.commit()` depois
  do resultado, o `finally` de `run_once` (`sandbox.destroy`, `discard_workspace_volume`) e a
  varredura do janitor em `run_forever`. Nenhum deles, ao falhar, repete uma chamada paga. O claim,
  `Sandbox.create`, o `session.get`, o `merge_budget` e a fábrica do provider rodam antes de esta
  execução chamar o modelo: se um deles levanta, não há chamada desta execução para repetir, e a
  tarefa, se já estava reivindicada, fica `RUNNING` até o lease expirar e é reivindicada de novo. O
  `session.commit()` depois do resultado só roda quando a execução voltou com um resultado, com a
  tarefa já terminal ou parada, e o janitor roda entre tarefas. O `finally` roda em qualquer saída
  do `try`, inclusive depois de uma falha do `session.get`, do `merge_budget` ou da fábrica, com a
  tarefa ainda `RUNNING`: um erro nele derruba o worker sem acrescentar chamada alguma. Lido em
  `core/worker.py::run_once` e `run_forever`, não executado.
- **A política de `restart:` do worker continua proibida**, e o teste em `tests/test_compose.py`
  continua. O motivo que resta: uma exceção que escapa do loop ainda pode derrubar o worker quando
  ele não consegue registrar a falha (banco fora do ar, ou um bug no próprio `_finish`). Uma
  política de restart o religaria (e zeraria o contador do disjuntor da D10, que só vale porque nada
  reinicia o worker), ele reivindicaria a tarefa depois do lease e repetiria a chamada
  paga, que é o laço que esta ADR tirou do caminho comum. Se o worker sair com traceback, leia o log
  antes de reiniciar.
- **O que a trilha 0.3 (logs estruturados, ADR-036) herda.** O `traceback.print_exc()` da guarda é o
  ponto onde ela põe a linha `task.crashed`, e a guarda passa para o `Worker._run_claimed` dela sem
  mudar. O logger `warden.providers.pricing` e os novos ramos de `except` entram no inventário dela.
  A frase "crash semantics unchanged" do plano dela deixou de ser verdade: uma exceção que escapa do
  loop só mata o worker quando a tarefa não pôde ser registrada (o que escapa da guarda: acima).
