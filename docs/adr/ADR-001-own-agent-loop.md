# ADR-001: loop de agente próprio, sem framework de orquestração

**Status:** aceita (retroativa) · **Data da decisão:** 2026-09-14 · **Escrita em:** 2026-12-19 · **PR:** docs/roadmap

> Esta ADR foi escrita depois do fato. A decisão é da semana 1 e está nas "Decisões fechadas"
> do `CLAUDE.md` e no briefing (§11, §16, §34); o que muda aqui é que o raciocínio, o custo real
> e as consequências ficam registrados com o código que existe hoje. O que se sabia na época e o
> que só ficou claro depois estão separados em cada seção.

## Contexto

O Warden roda um agente como um processo que pode morrer a qualquer momento (OOM, `kill -9`,
queda de energia) e voltar de onde parou, sem executar uma tool duas vezes e sem pagar de novo
uma chamada de modelo já paga. A tese do projeto ("o modelo propõe, o control plane decide")
exige que cada passo do loop passe por uma decisão do control plane: policy, token por chamada,
sandbox, pausa para aprovação, verificação independente.

Ou seja, o loop não é o meio para chegar a uma feature: ele é a superfície onde as garantias do
produto vivem. Três propriedades dependem de um controle fino sobre ele:

1. **Resume por replay de eventos.** A tarefa é um log de eventos append-only (`core/events.py`),
   e `core/replay.py` reconstrói a conversa a partir dele. O resume depois de um crash e a
   retomada depois de uma aprovação usam o mesmo caminho (ADR-022).
2. **Um commit por passo, com fencing de lease** (ADR-019): nenhuma transação aberta enquanto o
   processo espera o provider ou o sandbox, e um worker que perdeu o lease não escreve mais nada.
3. **Conteúdo do provider opaco** (ADR-016): os blocos de resposta voltam verbatim na requisição
   seguinte, inclusive os de thinking, que carregam assinatura própria.

Três fatos pesaram na época (briefing §11 e §16): o projeto é de um dev solo, em 12 semanas; o
objetivo declarado inclui entender checkpoint e resume por dentro ("o conceito primeiro, a
biblioteca quando ela remove trabalho braçal, nunca quando esconde a lógica que se quer
aprender"); e o briefing já estimava o custo em "1 a 2 semanas".

## Decisão

**O Warden tem o próprio agent loop** (`backend/warden/core/loop.py`) e não usa LangChain nem
LangGraph. O loop é uma função, `run_task`, sobre as peças que o projeto já precisava de qualquer
jeito:

- um contrato de provider mínimo (`providers/base.py`) com dois adapters, o da Anthropic e o
  `FakeProvider` de roteiro YAML, que é a base dos testes e dos behavioral evals;
- um registry de tools com policy por chamada (`tools/registry.py`, `tools/gateway.py`);
- o event log e o replay (`core/events.py`, `core/replay.py`);
- a fila em Postgres com lease e heartbeat (`core/queue.py`, ADR-002).

Por que esta decisão ficou **fechada** (não reabrir sem motivo novo), e não só preferida:

- **O que o resume exige é específico demais para ser configuração.** Pendente é
  `tool.requested` menos `tool.executed`, e o `tool.requested` de todo o turno é commitado junto
  com `model.called` (ADR-019, checkpoint b), senão um crash no meio do turno deixa um `tool_use`
  sem resposta, que a API da Anthropic rejeita. O replay nunca abre `raw_content` (ADR-016). Uma
  pausa por aprovação deixa no log o mesmo rastro de um crash, e é por isso que retomar uma é
  retomar a outra (ADR-022). Essas decisões estão entrelaçadas com o formato dos eventos, com o
  que cada commit cobre e com o que o provider exige. O raciocínio na época era que um framework
  teria as próprias noções de estado, checkpoint e nó, e que encaixar nelas esse desenho seria
  mais trabalho, e mais opaco, do que escrever o laço.
- **A fase de verificação e a de publicação são do control plane, não do modelo** (ADR-010,
  ADR-028, ADR-031). Elas rodam depois que o agente termina, têm retomada própria e, no caso da
  publicação, uma pausa por aprovação sem turno de modelo. Isso é lógica do produto, e fica
  melhor no mesmo laço que a executa do que em adaptadores sobre um modelo de grafo alheio.
- **Teste de falha precisa causar a falha.** Os testes que importam aqui matam um processo de
  worker de verdade (`tests/test_durability.py`, 872 linhas) e olham estado real. Eles dependem
  de saber exatamente onde cada commit acontece, o que é mais simples quando o laço é do projeto.

## Alternativas consideradas

**Adotar um framework de orquestração de agentes (LangChain/LangGraph ou equivalente).**
Recusada. O que um framework entrega de graça é real: um modelo de estado e de checkpoint já
escrito e testado por outras pessoas, integrações prontas com muitos providers e tools, e menos
código para manter. A recusa foi uma troca consciente e não um juízo sobre a qualidade de
nenhum framework: o projeto é de portfólio e o aprendizado de checkpoint e resume era o
objetivo; o desenho de durabilidade acima é específico do produto; e cada camada alheia entre o
loop e o Postgres é uma camada a mais para provar que não duplica um commit nem esconde um
estado. Nada neste documento afirma uma limitação técnica de um framework específico: não foi
medido, e a decisão não depende disso.

**Claude Agent SDK como único runtime.** Recusada para o núcleo, mantida como adapter opcional:
o briefing (§11, §16) prevê um `ClaudeAgentSDKRuntime` como segundo runtime para comparar
"runtime próprio × runtime de fornecedor", e o plano de finalização o deixa fora de escopo.
Escolher um runtime de fornecedor no núcleo tiraria do projeto o controle sobre os pontos de
commit e sobre onde a policy decide cada chamada.

**Loop mínimo sem durabilidade, durabilidade depois.** Recusada: a ADR-019 existe porque o
primeiro desenho, uma transação por tarefa, fazia a promessa de resume ser falsa e um teste
verde escondia isso. Não há como acrescentar durabilidade por cima de um laço que não foi
pensado em passos.

## Consequências

**O custo real, com números do repositório em 2026-12-19.**

| O que | Tamanho |
|---|---|
| `backend/warden/core/` (loop, replay, events, queue, worker, approvals, cancel) | 3.111 linhas |
| `core/loop.py` | 1.553 linhas |
| `core/replay.py` | 274 linhas |
| `core/events.py` | 272 linhas |
| `core/worker.py` | 524 linhas |
| `providers/base.py` + `providers/anthropic.py` + `providers/fake.py` | 537 linhas |
| `tests/test_durability.py` + `tests/test_replay.py` + `tests/test_loop.py` | 2.645 linhas |

(Contagem por `wc -l`; inclui comentários e docstrings, que neste repo são densos de propósito.)

- **O que se paga e não vem pronto.** Replay e checkpoint, fencing de lease, retomada de pausa e
  de crash, redação de segredo no ponto único de escrita de eventos, o contrato do provider e o
  `FakeProvider`, a política de retry e de fallback (ainda não escrita: Fase 2 do roadmap), e a
  manutenção de tudo isso quando um provider muda o formato de mensagem. O briefing estimava 1 a
  2 semanas só para o checkpoint e o resume; o laço atual também cobre aprovação, verificação,
  publicação e planner, e a tabela acima mostra o tamanho. Não há medição de quanto tempo cada
  parte levou, então esta ADR não compara o custo real com a estimativa.
- **O laço é um arquivo grande.** `core/loop.py` concentra execução de tools, pausa, verificação
  e publicação em 1.553 linhas. É o preço de manter o fluxo de cada passo à vista num lugar só;
  quebrar em módulos é possível, mas cada corte precisaria preservar a ordem dos commits que as
  ADRs fixam.
- **Bugs de laço são do projeto.** Um framework maduro já teria passado por mais usos que este
  loop. A defesa aqui é de outro tipo: o que importa foi achado olhando estado real, matando
  processo e contando container, e não confiando em teste que simula a falha (ADR-019, ADR-021,
  ADR-022).
- **Aprende-se o que se queria aprender.** O raciocínio sobre checkpoint, idempotência e fencing
  está no código e nas ADRs, defensável em entrevista.
- **Quando eu usaria um framework.** Se o objetivo fosse entregar rápido um agente sem requisitos
  de durabilidade e de governança por chamada, ou prototipar fluxos de múltiplos agentes cuja
  orquestração não fosse o ponto do produto, o custo de escrever o laço não se pagaria. Para um
  control plane cuja tese está em cada passo do laço, pagou-se de propósito.
- **O que fica em aberto.** O `ClaudeAgentSDKRuntime` e a comparação de runtimes (briefing §47)
  seguem como `[ADV]` (E22 do briefing) e estão fora do plano de finalização. Se um dia forem feitos, esta
  ADR não é revogada: o segundo runtime entra como adapter, e o laço próprio continua sendo o
  caminho de referência.
