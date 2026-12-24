# ADR-038: o teto de gasto por tarefa do worker vem do ambiente

**Status:** aceita · **Data:** 2026-12-24 · **PR:** `fix/worker-task-budget`

## Contexto

Cada tarefa roda sob um `Budget` (`core/loop.py`): iterações, dólares e prazo. O worker tem o seu
teto e o orçamento que a tarefa traz da API só pode estreitá-lo (`core/worker.py::merge_budget`,
regra de segurança: o valor da API foi escolhido por quem chamou).

O worker iniciado por `python -m warden.core.worker`, que é o do Compose, era construído sem
`budget`. Valia então o padrão do loop: 10 iterações e **US$ 0,25**. Não havia variável nem flag
para mudar isso. A ADR-034 deu variável ao teto diário e tratou os US$ 0,25 por tarefa como dado
(o `B` da fórmula do pior caso, D7), avisando que os custos ali eram estimativa e que a trilha 0.5
os mediria.

A primeira rodada real do `coding_v1` (2026-12-24, `claude-opus-5-5`) não mostrou o problema
porque o runner passa o próprio teto ao worker que ele constrói: US$ 1,00, 30 iterações e 900 s
(`evals/coding.py`). Lida de volta do banco daquela rodada, a fase que o teto governa (planner
mais chamadas do agente) custou:

| Medida | Valor |
|---|---|
| Menor tarefa | US$ 0,1972 |
| Maior tarefa | US$ 0,4508 |
| Tarefas acima de US$ 0,25 | 4 de 10 |
| Folga das outras 6 até US$ 0,25 | de 3% a 21% |
| Maior chamada única do agente | US$ 0,0942 |
| Maior chamada do reviewer | US$ 0,0425 |
| Mais chamadas do agente numa tarefa | 7 |

Ou seja: uma tarefa de código submetida pela UI terminaria `BUDGET_EXCEEDED` numa boa parte das
vezes, e os 80% publicados em `docs/metrics.md` não descreviam a stack que o `docker compose up`
entrega. O defeito foi achado lendo o código antes da primeira tarefa real pela stack (trilha 0.6),
não por um teste vermelho.

## Decisão

**O teto em dólares por tarefa do worker é a configuração `WARDEN_TASK_MAX_USD`, com padrão
US$ 1,00.**

1. **Onde mora.** `Settings.warden_task_max_usd`, `Decimal`, com `gt=0` e `allow_inf_nan=False`.
   Zero e negativo são recusados porque qualquer chamada paga já estaria acima do teto; o
   interruptor de emergência continua sendo o teto diário em `0`. `NaN` e `Infinity` são recusados
   pelo mesmo motivo da ADR-034: `spent > teto` seria sempre falso, isto é, teto nenhum.
2. **Onde é lido.** Uma vez, no ponto de entrada do worker (`core/worker.py::main`), que passa
   `Budget(max_usd=...)` ao `Worker`. É o mesmo lugar e o mesmo jeito do teto diário. O `Worker` e
   o `run_task` não leem configuração: continuam recebendo o orçamento por argumento, o que mantém
   os testes e o runner de evals donos dos seus próprios tetos.
3. **Por que US$ 1,00.** É o teto sob o qual a métrica publicada foi medida. Um padrão menor que o
   custo das tarefas medidas publicaria uma taxa de sucesso que o próprio produto não alcança.
4. **O que não muda.** A tarefa só estreita o teto. O padrão do dataclass `Budget` (US$ 0,25)
   continua valendo para quem chama `run_task` sem orçamento. O `make demo` segue com o
   `DEMO_BUDGET` dele.
5. **Só o worker recebe.** No Compose a variável vai apenas para o `worker`. A `api` guarda o
   orçamento pedido e não decide nada com o teto.
6. **O worker diz com que teto subiu.** A linha `worker.started` ganhou `task_max_usd`, ao lado de
   `spend_cap_usd`. Como o valor é lido uma vez por processo, é assim que se confere se uma
   mudança no `.env` pegou (`docker compose up -d`; um `restart` não relê o arquivo).

## O que muda na ADR-034

- **D1.** O teto diário padrão de US$ 2,00 deixava "cerca de oito tarefas no limite do próprio
  worker". Com o teto por tarefa em US$ 1,00 são duas tarefas no limite, ou cerca de seis no custo
  médio medido (US$ 0,30). O padrão do teto diário não foi alterado neste PR.
- **D7.** O pior caso em 24 horas continua `teto + W * (B + a + r)`. Com `W = 1`, `B = 1,00` e as
  maiores chamadas medidas (`a = 0,0942`, `r = 0,0425`), a conta dá teto mais US$ 1,14. Isso é o
  esperado com o que uma rodada de 10 tarefas mediu, não um limite. O limite vem do `max_tokens`
  do adapter (16 000 tokens de saída por chamada, US$ 0,32 a US$ 20 por milhão): com `a` e `r`
  nesse máximo, é teto mais US$ 1,64, mais o custo de entrada das duas chamadas.

## Alternativas consideradas

**Criar a variável e manter o padrão em US$ 0,25.** Rejeitada: a stack padrão continuaria
encerrando tarefas reais por orçamento até alguém editar o `.env`, e o README promete que o modelo
real funciona trocando o provider e a chave.

**Subir o padrão do dataclass `Budget`.** Rejeitada: mudaria o teto de todo chamador de uma vez
(testes, `run_task` direto), e esconderia numa constante uma decisão que é do dono da instalação.

**Deixar a API alargar o teto até um máximo.** Rejeitada: o corpo de `POST /tasks` é entrada não
confiável. A regra "a tarefa só estreita" é o que impede um chamador de escolher quanto gasta.

**Tornar iterações e prazo configuráveis no mesmo PR.** Fora: nenhuma tarefa medida passou de 7
chamadas do agente contra o limite de 10, e nada medido pede um prazo. Entra quando um dado pedir.

## Consequências

- **O que o teto cobre.** O loop confere `spent > max_usd` depois de cobrar cada chamada do
  agente, sobre o gasto de planner mais agente (ADR-034 D7). Três consequências:
  - a chamada que cruza o teto é paga inteira. Nenhuma tarefa da rodada medida cruzou o teto,
    então essa sobra não foi medida; a maior chamada do agente custou US$ 0,0942 e o limite é
    o `max_tokens` (US$ 0,32 de saída, mais a entrada);
  - a chamada do reviewer é cobrada por cima e nunca encerra a tarefa por orçamento. Uma
    tarefa pode terminar `SUCCEEDED` custando mais que o teto;
  - nada confere o gasto logo depois do plano. Com um teto menor que o custo do planner,
    ainda acontece uma chamada paga do agente antes do `BUDGET_EXCEEDED`.
- Uma tarefa descontrolada pode gastar, portanto, até US$ 1,00 mais a chamada que cruza o teto
  mais a revisão, em vez de US$ 0,25 mais as mesmas duas. O teto diário continua limitando o
  total.
- O teto é o do worker na hora do claim. Uma tarefa pausada em aprovação, retomada por um
  worker que subiu com outro valor, segue sob o valor novo.
- Não há limite superior: um valor finito absurdo (`1e400`) é aceito e equivale a teto
  nenhum, como já acontece com o teto diário.
- **Limite conhecido:** o worker do Compose segue com 10 iterações e sem prazo, enquanto a métrica
  publicada foi medida com 30 iterações e 900 s. Na rodada medida a diferença não mudou nenhum
  resultado; uma tarefa que precise de mais de 10 iterações terminaria `TIMED_OUT` na stack e não
  no runner.
- Testes: `tests/test_worker_task_budget.py` sobe um worker real contra um servidor Anthropic
  roteirizado e prova os dois sentidos (teto elevado deixa terminar uma tarefa de US$ 0,30; teto
  baixado encerra uma de US$ 0,15), com o gasto calculado pela tabela de preços de verdade.
  `tests/test_compose.py` prende o padrão do Compose ao do `Settings`, e
  `tests/test_worker_startup.py` a linha de partida.
