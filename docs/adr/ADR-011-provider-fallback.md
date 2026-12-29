# ADR-011: fallback de provider por conversa, com circuit breaker

**Status:** aceita · **Data:** 2026-12-29 · **PR:** `feat/resilient-provider`

## Contexto

Com dois providers (ADR-040), a queda de um não precisa parar o Warden. A trilha 2.2 de
`docs/plano-finalizacao.md` pede timeout, retry, circuit breaker e fallback. Duas decisões antigas
limitam o desenho: a resposta do modelo é opaca e só o provider que a escreveu consegue lê-la de
volta (ADR-016), e quem repete uma chamada é o SDK, nunca o control plane (ADR-035).

## Decisão

**Uma conversa nunca troca de provider.** Uma chamada só pode ir para o fallback enquanto o
histórico não tem nenhuma resposta do modelo: a primeira do agente, a do planner e a do reviewer.
Depois disso, uma queda termina a tarefa `FAILED` com o motivo, como antes.

Não há estado guardando essa escolha. Cada resposta leva o nome do provider que a escreveu
(`AssistantMessage.provider`), na memória e no evento `model.called`. Uma tarefa retomada, depois
de uma aprovação ou de um crash, volta ao provider certo porque o próprio histórico diz qual é.
Histórico anterior a esta mudança não tem o nome e é do primário, o único que existia.

**Só queda aciona o fallback.** Queda é ninguém atender, timeout, 408, 409, 429 ou 5xx (a lista
que os SDKs repetem). Chave inválida, modelo errado ou requisição recusada falham como antes:
responder por outro lugar esconderia o engano, a outro preço.

**O circuit breaker evita redescobrir a queda.** Três falhas seguidas do primário abrem o
circuito; durante 60 s as conversas novas vão direto ao fallback; depois uma única chamada testa, e
o resultado fecha ou reabre. Sem ele, cada tarefa pagaria as três tentativas do SDK antes de trocar.
O breaker vive no processo do worker e é compartilhado pelas tarefas dele. Ele nunca barra uma
conversa que só o primário pode continuar: ali um circuito aberto só trocaria uma chance por uma
falha certa.

**O reviewer também usa o fallback.** Ele não tem histórico, e perder uma tarefa pronta por falta
de revisão sai caro. O veredito mostra na tela o modelo que o deu e que foi um fallback.

**Desligado por padrão.** Ligar manda o código para outra empresa. A configuração do fallback é
conferida na partida, como a do primário: um fallback quebrado seria descoberto só na queda para a
qual ele existe. Com `WARDEN_PROVIDER=fake` ele é ignorado, e `make demo` e `make evals-coding` o
desligam: um número publicado é de um modelo só.

**O que fica registrado.** A tentativa que falhou e a que respondeu são duas linhas em
`model_calls`, cada uma com a sua latência e o seu `retries`; a segunda leva `fallback_from`.
Com o circuito aberto não houve tentativa, então há uma linha só, também com `fallback_from`.

## Decisões que o Diogo tomou (29/12/2026)

1. Queda no meio da tarefa falha, em vez de recomeçar do zero no outro provider.
2. O fallback vale para o reviewer.
3. O fallback vem desligado.

## Alternativas consideradas

**Traduzir o histórico para o formato do outro provider.** Os blocos de raciocínio da Anthropic são
assinados e não têm equivalente; o que sobrasse seria outra conversa com cara de ser a mesma.

**Recomeçar a tarefa no outro provider.** Paga tudo de novo, e o workspace já foi alterado.

**Retry próprio em volta do SDK.** Três vezes três tentativas, cada uma podendo ser cobrada.

**Breaker também no fallback.** Pular o último da fila é ficar sem ninguém para perguntar.

## Consequências e limites

- **Um provider que aceita a conexão e não responde segura a chamada por até 30 minutos** antes da
  troca (600 s vezes três tentativas do SDK, ADR-035). Não encurtei: uma resposta legítima de 16 mil
  tokens pode levar minutos. Um endereço que não atende falha em segundos.
- **Fallback com chave inválida só aparece na queda.** A partida confere que há chave, não que ela
  funciona. Durante os 60 s de circuito aberto, as tarefas novas falhariam em sequência.
- **Uma resposta 200 com erro dentro** (o OpenRouter faz isso quando o servidor dele cai) conta como
  resposta inutilizável, não como queda, e não aciona o fallback.
- **Cada worker tem o seu breaker.** Com vários processos, cada um descobre a queda sozinho.
- O fallback é outro provider, não outro modelo do mesmo.
- Desligar o fallback com uma tarefa dele parada em aprovação faz essa tarefa falhar na retomada.
- `retries` só conta o que o SDK informa; linhas antigas têm 0.
