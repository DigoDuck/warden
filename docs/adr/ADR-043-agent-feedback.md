# ADR-043: o que o agente precisa saber para não perder trabalho certo

**Status:** aceita · **Data:** 2026-12-30 · **PR:** `feat/agent-feedback`

## Contexto

A primeira rodada paga do experimento de roteamento (`routing-1`, 2026-12-30, 10 itens, 4 braços) teve
7 falhas em 40 resultados. Em 6 delas o teste oculto passou: o código funcionava, e o que reprovou foi
`ruff format`, `ruff check` ou `mypy`. O agente nunca foi avisado de que esses comandos decidem.

Nas primeiras tentativas do modelo barato apareceu outra coisa: diffs vazios. Numa delas a trilha
mostra a causa. O modelo escreveu um patch com o cabeçalho de um hunk errado e recebeu "Refused by
policy (...) corrupt patch at line 11 (...) Do not retry this call". O prompt de sistema dizia que uma
recusa é final. Ele obedeceu e encerrou a tarefa sem mudar nada.

Por fim, o teste oculto rodava só na última tentativa. Três das cinco escaladas vieram de uma rejeição
do reviewer com os checks verdes, e a tabela não dizia se elas foram justas. Foi preciso recuperar os
diffs do banco descartável e rodar os testes à mão: as três eram.

## Decisão

**O prompt de sistema lista os checks que decidem**, montado das mesmas constantes que a verificação
executa (`verify/runner.py`), para os dois não se separarem. Um teste garante que a policy padrão deixa
o agente rodar cada comando mostrado.

**Uma chamada que o control plane não consegue ler continua negada, mas não é chamada de recusa.** A
decisão gravada não muda: `deny`, sem regra, com a linha de auditoria (ADR-017). Muda o que o modelo lê:
a chamada não rodou, por qual motivo, e pode ser corrigida. `Decision.unreadable` separa os dois casos.
Isso não afrouxa a policy, porque a chamada corrigida é julgada do zero.

**A primeira tentativa de uma escalada também é medida.** O teste oculto roda nela, e com
`--self-review` o coder também a julga. O resultado fica em quatro colunas novas de `eval_results`,
nulas nas rodadas antigas. A tabela dos reviewers passa a contar essa mudança; a tabela dos braços
não muda, porque uma escalada continua sendo uma tarefa só (ADR-042).

## Consequências

- **Números de antes e de depois não se misturam.** O agente recebe outra instrução, então a próxima
  rodada precisa de outro nome de experimento. O runner não recusa a mistura: ele compara provider,
  dataset e modelos, e o prompt não é nenhum deles. Os commits aparecem na tabela publicada.
- O agente gasta algumas chamadas a mais rodando os checks. Se isso custa menos do que a tentativa que
  evita, só a próxima rodada diz.
- A autoavaliação da primeira tentativa é uma chamada paga a mais por escalada, no modelo barato.
- Um modelo que erra sempre o mesmo patch agora insiste. Quem o para são os tetos de iterações, tempo e
  dinheiro, os mesmos de qualquer outra falha de tool.

## Limites conhecidos

- O efeito das duas primeiras decisões **não foi medido**: os testes provam que o agente recebe a
  informação, não que ele a usa.
- Só um dos diffs vazios teve a causa confirmada na trilha.

## Alternativas descartadas

- **O control plane rodar `ruff format` antes de verificar.** Esconderia a falha mudando código depois
  que o agente terminou, e o que se publica deixaria de ser o que ele entregou.
- **Tirar lint e tipos dos checks que decidem.** Trocaria a régua para melhorar a nota.
- **`git apply --recount`, que aceita o cabeçalho errado.** O caminho que descobre quais arquivos um
  patch toca é o que a policy julga (ADR-017). Torná-lo mais tolerante pede uma análise própria.
- **Recusar `finish` com diff vazio.** Há tarefas só de leitura, em que não mudar nada é o certo.
