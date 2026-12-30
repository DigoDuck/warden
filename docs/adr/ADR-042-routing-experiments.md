# ADR-042: experimentos por braço, e o coder como segundo juiz

**Status:** aceita · **Data:** 2026-12-29 · **PR:** `feat/eval-experiments`

## Contexto

A trilha 2.4 de `docs/plano-finalizacao.md` prepara dois experimentos que a 2.6 roda com dinheiro:
as três estratégias de roteamento (ADR-041) e o reviewer independente contra o coder que julga o
próprio trabalho (briefing §23). Faltavam o runner por estratégia, um lugar para guardar os números e
uma métrica que não contasse uma escalada como duas tarefas.

## Decisão

**Uma escalada é uma tarefa em toda métrica** (`metrics/summary.py`). Quem pediu, pediu uma vez,
esperou as duas tentativas e pagou as duas. Custo, tokens, iterações e tempo de trabalho somam; o
resultado é o da última; o período é o dia em que a última terminou. Uma primeira tentativa cuja
segunda ainda roda não conta em lugar nenhum. Isso corrige a tela Metrics, que contava uma tarefa
salva como uma falha e um sucesso.

**São quatro braços: as três estratégias e o modelo forte com menos esforço**
(`frontier_always:medium`). O quarto é o rival que o router precisa vencer: se pedir menos raciocínio
ao mesmo modelo der o mesmo resultado pelo mesmo preço, o router não se paga. Decisão do dono do
projeto em 2026-12-30. O esforço menor vale para o coder e o planner; o reviewer continua em `high`
nos quatro, porque um juiz mais raso deixaria passar mais e faria o braço parecer melhor. É só do
experimento: o produto não ganhou estratégia nem configuração nova.

**O experimento roda item por item, e dentro de cada item, braço por braço.** Quando o teto de gasto
corta a rodada no meio, todos os braços têm os mesmos itens. A tabela só compara itens que todos
terminaram, pelo mesmo motivo.

**Os resultados ficam no banco da aplicação** (`eval_runs`, `eval_results`), um commit por item. As
tarefas continuam no banco descartável dos evals: no banco da aplicação, um worker de verdade poderia
pegá-las, e elas gastariam o teto diário. Por isso `eval_results` não aponta para `tasks`. As linhas
de `eval_runs` são a primeira escrita, então um banco sem a migração falha antes de gastar.
`finished_at` nulo quer dizer que a rodada morreu no meio. Não há coluna de resumo: ele é calculado
dos resultados, e assim os dois não podem discordar.

**Os dois reviewers julgam a mesma mudança.** Rodar o dataset uma vez para cada reviewer, como o
briefing sugere, compararia também dois códigos diferentes, porque o coder não escreve a mesma coisa
duas vezes. Com `--self-review`, o coder recebe a pergunta depois que a tarefa acabou. O veredito dele
vai para `verdicts` como `coder_self` e **não decide nada**: só o runner escreve, nenhum código da
aplicação lê.

**O coder responde dentro da própria conversa, no modelo que escreveu a mudança**, e lê o mesmo que o
independente lê (spec, diff, checks). O que sobra de diferença é a independência: ele tem o próprio
raciocínio à frente. O veredito vem em JSON no texto, e não por uma tool, porque a API amarra os
blocos de raciocínio a tudo que veio antes: oferecer uma tool a mais poderia recusar a chamada.

**A API ganhou spans, só nas requisições que mudam algo.** A tela consulta várias leituras a cada 4 ou
5 segundos e o Jaeger do Compose guarda 5000 traces: rastrear leituras expulsaria os traces das
tarefas em cerca de duas horas com uma aba aberta. O span leva método, status e o molde da rota
(`/tasks/{task_id}`), nunca o endereço.

## Consequências

- `GET /metrics/summary` ganha `escalation_rate`, `review_cost_total` e `by_strategy`. A tela que os
  mostra é a 2.5.
- O custo da autoavaliação fica fora do custo da tarefa: o experimento pediu, a tarefa não.
- `make evals-coding` e a tabela publicada não mudam. `make evals-experiment` imprime as tabelas em
  Markdown; publicá-las é a 2.6.
- O teto total é conferido entre itens. Um item em andamento termina nos quatro braços, então o
  gasto pode passar do teto em até uma rodada desse item.
- Rodadas com o `FakeProvider` também são gravadas, com `provider = 'fake'`. Quem mostrar números
  precisa separá-las das medidas.

## Limites conhecidos

- **O experimento dos reviewers tem pouca chance de achar diferença neste dataset.** Na rodada de
  2026-12-24 o teste oculto passou nos 10 itens: sem código errado não há o que deixar escapar, e
  "0 contra 0" não prova nada. Rodar também com o modelo barato aumenta a chance de haver defeitos.
- O modelo barato que esgota iterações, orçamento ou é recusado por segurança não escala (ADR-041). No
  experimento isso conta como falha da estratégia, com a categoria registrada.
- Só o provider `anthropic` foi preparado para medir, porque a pergunta ao coder precisa fechar a
  chamada `finish` no formato dele.

- `medium` é um degrau abaixo do padrão do projeto. `--arms frontier_always:low` mede o degrau
  seguinte, mas os braços extras multiplicam o gasto.

## Alternativas descartadas

- **O esforço menor como uma quarta estratégia de roteamento.** Viraria opção do produto antes de
  existir prova de que serve para alguma coisa.
- **`coder_self` dentro do loop, como sombra do reviewer.** Colocaria código de experimento, e uma
  chamada paga a mais, no caminho de toda tarefa.
- **Uma rodada completa por braço, em sequência.** Um corte pelo teto deixaria o último braço sem
  itens, e a comparação seria sobre conjuntos diferentes.

## Adendo: a tela Evals (2026-12-30, PR `feat/evals-screen`)

- **A conta da comparação mudou de `evals/` para `backend/warden/metrics/comparison.py`.** O runner que
  imprime as tabelas e a API que alimenta a tela usam a mesma função, então não podem discordar.
- **Com rodadas repetidas, cada item pesa o mesmo em todos os braços**: conta tantas vezes quanto no
  braço que menos o terminou. Uma segunda rodada interrompida não dá mais peso às tarefas que rodou.
- **Um nome de experimento pertence a um provider, um dataset e um par de modelos.** O runner recusa
  reusar o nome com outra combinação, porque um ensaio e uma medição sob o mesmo nome virariam uma
  média só.
- **Sem Recharts**, que o briefing previa. O gráfico são quatro barras de uma medida só, e uma tabela
  com barras em CSS mostra o mesmo sem dependência nova. Um gráfico ao longo do tempo reabre a escolha.
- **A tela só lê.** Um experimento sobe containers e gasta dinheiro, então começa num terminal, por
  quem tem a chave. O briefing previa `POST /evals/runs`; não foi criado.
- Ensaios com o `FakeProvider` aparecem marcados como ensaio, na lista e no topo da página deles.

A ADR-043 muda o que se mede numa escalada: a primeira tentativa também passa pelo teste oculto.
