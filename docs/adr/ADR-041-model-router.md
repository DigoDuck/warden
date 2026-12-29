# ADR-041: roteamento de modelo por regra, com escalada em uma segunda tarefa

**Status:** aceita · **Data:** 2026-12-29 · **PR:** `feat/model-router`

## Contexto

A trilha 2.3 de `docs/plano-finalizacao.md` pede três estratégias (briefing §18) para que a 2.4 as
compare por custo por tarefa concluída. Até aqui toda tarefa rodava em `WARDEN_MODEL`. O dono do
projeto decidiu quatro pontos em 2026-12-29: a escalada é uma segunda tarefa, o reviewer é sempre o
modelo forte, o par é `claude-opus-5-5` e `claude-haiku-5-5`, e a segunda tentativa recebe só o que
sobrou do orçamento da primeira.

## Decisão

**A escolha é feita por regras, não por um modelo** (`providers/router.py`). Lê o texto do spec e
devolve o modelo e o motivo em uma frase, que aparece na linha do tempo.

| Estratégia | Modelo |
|---|---|
| `frontier_always` | sempre o forte |
| `capability_based` | forte para segurança e mudança complexa; barato para leitura e mudança simples |
| `cheap_first_escalate` | barato; se a verificação falhar, o forte recebe uma segunda tarefa |

Sem estratégia no pedido, nada muda: a tarefa roda em `WARDEN_MODEL`.

**A escolha é feita uma vez e gravada no evento `task.created`.** Uma tarefa retomada lê de lá. Se
recalculasse, uma mudança de configuração entre dois claims entregaria a conversa de um modelo a
outro (ADR-011).

**A escalada nasce no mesmo commit que encerra a primeira tentativa.** Se o worker perder o lease no
meio, somem as duas coisas, e o novo dono refaz as duas sem pagar outra chamada, porque o veredito já
está gravado. `UNIQUE (escalated_from)` garante no banco uma segunda tentativa por tarefa. A chave de
idempotência dela é aleatória: uma chave previsível poderia ser ocupada antes por um usuário da API.

**Só a verificação aciona a escalada**: check vermelho, reviewer que rejeita ou veredito malformado.
Provider fora do ar, cancelamento e PR rejeitado não dizem nada sobre o modelo barato.

**O reviewer nunca usa o modelo roteado.** Um juiz mais barato faria a estratégia parecer melhor do
que é. O planner acompanha o agente.

**O orçamento passa adiante só em dinheiro.** Iterações e prazo descrevem uma tentativa e recomeçam.
Sem saldo não há segunda tentativa, e o motivo diz isso.

## Consequências

- **O Haiku 5.5 tem dois preços, e a tabela passou a guardar os dois.** Até 100 mil tokens de prompt
  ele custa US$ 0,10 de entrada e US$ 0,50 de saída por milhão; acima disso, a chamada inteira custa
  cinco vezes mais. O prompt conta também o que veio do cache. Conferido na página oficial de preços
  em 2026-12-29. Um preço só publicaria até um quinto do custo real de uma conversa longa.
- `effort` só vai para quem aceita. O Haiku 4.5 responde 400 a esse parâmetro, que o adapter mandava
  sempre. Ele não é o padrão, mas tem preço na tabela, então a partida o aceita em
  `WARDEN_CHEAP_MODEL`.
- O Haiku 5.5 roda em `effort: high`, como os outros. O padrão dele é `medium`, que seria mais barato;
  manter igual deixa o modelo como única variável do experimento.
- `openai_compat` tem um modelo só, porque só um preço pode ser declarado (ADR-040). Ali as três
  estratégias dão no mesmo, e `WARDEN_CHEAP_MODEL` é recusado na partida.
- As duas tentativas são duas linhas em `tasks`. Contar linhas conta a primeira como falha mesmo
  quando a segunda deu certo. **A métrica por estratégia da 2.4 precisa juntar o par**, somando os
  dois custos em uma tarefa só; `/metrics/summary` ainda não faz isso.
- O teto por tarefa não inclui a chamada do reviewer (ADR-038), então a escalada pode pagar uma
  revisão a mais além do teto.
- `capabilities` por provider, previsto na 2.1, não foi criado: nenhuma regra o leria.

## Limites conhecidos

- **O modelo barato que esgota iterações ou orçamento não escala**, porque não chega à verificação.
  Isso pode pesar contra a estratégia no experimento. Medir na 2.4 antes de ampliar o gatilho.
- **Uma recusa de segurança do modelo barato também não escala.** O Haiku 5.5 tem classificadores que
  podem recusar um pedido legítimo, e a tarefa termina `FAILED` sem segunda tentativa.
- A heurística erra. Nas dez issues de `coding_v1` ela marca só a 07 como complexa, e os limites
  foram calibrados nessas mesmas dez: elas não servem de prova de que ela generaliza.
- Nada aqui rodou contra a API real. O 400 do `effort` vem da documentação, não de uma chamada.

## Alternativas descartadas

- **`claude-haiku-4-5` como barato.** Foi a primeira escolha. Custa por token dez vezes mais que o 5.5
  até 100 mil tokens de prompt e o dobro acima disso, e é da geração anterior. O 5.5 conta cerca de
  30% mais tokens no mesmo texto, então a diferença real é um pouco menor.
- **Refazer dentro da mesma tarefa.** Pouparia uma linha na lista, mas o replay, a evidência única por
  tipo e o veredito único por tarefa supõem uma tentativa só.
- **Pedir a um modelo que classifique a tarefa.** Custa uma chamada, varia entre execuções e não se
  explica em uma frase.
