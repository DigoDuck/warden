# ADR-008: três registros separados: auditoria, log de eventos e telemetria

**Status:** aceita (retroativa) · **Data da decisão:** 2026-09-14 · **Escrita em:** 2026-12-19 · **PR:** docs/roadmap

> Esta ADR foi escrita depois do fato. A separação já estava no briefing (§10, §20, §34 item 7)
> e vale no código desde a semana 3; o plano de 12 semanas a reservava como "ADR-008
> (observabilidade × audit)". A telemetria ainda não está na `main`: ela chega com o PR #38
> (`feat/tracing`, ADR-033), e o que esta ADR diz sobre ela vem desse PR, não de código mergeado.

## Contexto

O Warden produz três tipos de rastro sobre o que um agente fez, e a tentação, num projeto
pequeno, é ter um só: "logs". Eles respondem a perguntas diferentes, para pessoas diferentes,
com garantias diferentes, e misturá-los falha de formas previsíveis:

- Se a **auditoria** vira um subproduto da telemetria, ela herda a amostragem, a expiração e a
  perda de dados que a telemetria aceita, e deixa de servir como prova.
- Se a **telemetria** vira a fonte de verdade, um coletor fora do ar passa a corromper o resume
  de uma tarefa.
- Se o **log de eventos** é o único registro, ele carrega o conteúdo que o replay precisa e o
  audit não deveria ter (mensagens do modelo, `raw_content`), e uma política de retenção ou de
  acesso para um estraga o outro.

O briefing (§10) já traçava a linha no "Não faz" dos módulos: `telemetry` "não faz: auditoria (é
outro requisito)"; `audit` "não faz: debugging de alto volume".

## Decisão

Três registros, três donos, três garantias. Cada um tem uma regra do que **nunca** pode ser
usado para fazer.

| | Auditoria | Log de eventos | Telemetria |
|---|---|---|---|
| Tabela ou destino | `audit_log` | `task_events` | traces (OTLP para o Jaeger), depois logs e métricas |
| Código | `audit/log.py` | `core/events.py`, `core/replay.py` | `telemetry/` (PR #38) |
| Pergunta que responde | quem fez o quê, e dá para provar que ninguém reescreveu? | o que aconteceu nesta tarefa, em que ordem, para reconstruí-la? | por que está lento ou quebrado? onde foi o tempo? |
| Quem lê | revisor, segurança, o endpoint `/audit/verify` | o replay (código), o Timeline da UI | quem depura |
| Integridade | hash chain, `UPDATE`/`DELETE`/`TRUNCATE` revogados do role `warden_app` | `seq` por tarefa sob lock de linha, append-only por convenção do código | nenhuma: pode ser descartada |
| Retenção | permanente | enquanto a tarefa existir | a do backend de traces, sem garantia |

### 1. Auditoria: a prova (`audit_log`)

Cada linha guarda `hash = sha256(prev_hash + JSON canônico dos campos)`, e a migração 0003 revoga
`UPDATE`/`DELETE`/`TRUNCATE` do role `warden_app` (ADR-007). A tabela é independente do resto
do modelo, sem foreign key: apagar uma tarefa nunca arrasta a trilha. Os eventos que o código
grava hoje incluem `task.submitted`, `task.cancel_requested`, `task.finished`, `policy.deny`,
`approval.requested`, `approval.granted`/`approval.rejected`, `token.issued`, `token.revoked`,
`credential.granted`/`credential.denied`, `tool.auth_failed`, `tool.forbidden` e
`publish.workspace_changed`.

**Não é amostrada, nem pode ser:** um registro que pode faltar uma linha não prova nada. Cada
`audit.append` acontece dentro de um checkpoint curto, junto do que ele registra (ADR-007, ADR-022).

**Limites honestos, herdados da ADR-007.** É *tamper-evident*, não *tamper-proof*: um
superusuário do Postgres pode reescrever as linhas seguintes e recalcular a cadeia, e apagar as
últimas linhas não é detectável só pela cadeia (a ancoragem externa do hash da cabeça não está
implementada). E a aplicação ainda conecta como o dono do banco: `DATABASE_URL` aponta para o
usuário `warden` (`docker-compose.yml`, `.env.example`), então a imutabilidade provada em teste é a
do **role** `warden_app` (`SET LOCAL ROLE`), não a do processo em execução. Trocar a conexão de
runtime para `warden_app` está na trilha 6.1 do plano de finalização.

### 2. Log de eventos: a fonte de verdade do replay (`task_events`)

A tarefa é o seu log de eventos (briefing §12): `task_events` guarda `seq` crescente por tarefa,
alocado sob `SELECT ... FOR NO KEY UPDATE` na linha da tarefa (`core/events.py::append_event`).
`core/replay.py` reconstrói a conversa, os pendentes, as aprovações e o estado de verificação **só**
desse log, sem consultar outra tabela (ADR-016, ADR-019, ADR-022). É por isso que o resume depois
de um crash e a retomada depois de uma aprovação são o mesmo caminho.

O log tem conteúdo que a auditoria e a telemetria não devem ter: `raw_content` opaco do provider
(ADR-016, para o replay devolvê-lo verbatim), argumentos de tools (já em forma segura) e saída de
tools.

**Redação no ponto único de escrita.** Todo payload passa por `_redact_value` dentro de
`append_event`, que corre cada string por `broker.redact` (ADR-025, ADR-006): nada chega ao banco
antes disso. Na `main`, `broker.redact` conhece o valor configurado do token do GitHub; o PR #38
acrescenta o reconhecimento da forma de tokens (GitHub, `sk-...`, AWS, JWT, chave PEM), que é uma
heurística com teto conhecido. A defesa não depende só dela: o modelo nunca vê credencial (ADR-006).

### 3. Telemetria: a lente (traces, depois logs e métricas)

Hoje, na `main`, não existe código de telemetria. O que se sabe do desenho vem do PR #38
(`.worktrees/tracing`, `backend/warden/telemetry/tracing.py`, ADR-033 naquele branch):

- **Allow-list de atributos.** Um span só carrega chaves de `ALLOWED_ATTRIBUTES`; uma chave fora da
  lista levanta `ValueError`. Entram ids, números, nomes de tool e modelo, o efeito e as regras de
  uma decisão, o `args_hash` e um status curto. **Nunca entram**, e não existe chave para isso:
  argumentos e saída de tool, argv, conteúdo de arquivo, `raw_content`, prompt e saída do modelo.
- **Exceções registram o tipo, nunca a mensagem.**
- **Exportação que não segura a tarefa.** OTLP/HTTP, sem exportador quando o endpoint não está
  configurado, `BatchSpanProcessor` em thread própria: coletor fora do ar custa uma linha de log
  nessa thread, não uma tarefa. Não há amostragem; os spans podem se perder em fila cheia, na
  indisponibilidade do coletor ou na expiração do backend, e isso é aceito.
- **Ainda não existe:** logs estruturados com `trace_id` (trilha 0.3 do plano de finalização) e as
  métricas em `/metrics/summary` (PR #39, derivadas de fatos no Postgres, não de telemetria).

O link entre os registros é `tasks.trace_id`: dá para ir do trace à tarefa e, dali, ao log de
eventos e à auditoria. O contrário é proibido, porque a telemetria é descartável.

### O que cada registro nunca pode ser usado para fazer

- **Auditoria:** nunca para reconstruir a conversa nem para depurar desempenho. Ela não tem o
  conteúdo do replay, e o briefing (§10) a exclui de "debugging de alto volume". Nunca é editada: corrigir um erro é acrescentar uma linha, não alterar a anterior.
- **Log de eventos:** nunca como prova de não adulteração. O role da aplicação pode escrever nele
  (a imutabilidade do banco só existe para `audit_log`), então a defesa contra reescrita é a
  cadeia da auditoria, não este log. Nunca carrega segredo: tudo passa pela redação na escrita.
- **Telemetria:** nunca como fonte de verdade para nada que decide: nem resume, nem custo
  cobrado, nem status, nem aprovação. Nunca carrega segredo nem conteúdo de arquivo. Se um dado
  só existe nela, ele pode sumir; se a lógica do produto depender dela, o tema é de outro registro.

## Alternativas consideradas

**Um registro só (logs estruturados).** Menos código. Recusada pelas falhas acima: a garantia mais
forte (auditoria) ficaria presa à mais fraca (telemetria).

**Auditoria dentro de `task_events`.** Recusada: o log de eventos é por tarefa e carrega conteúdo
de replay; a auditoria é global, independente de tarefa (atores sem tarefa: um token revogado, um
aprovador) e não deve carregar `raw_content`.

**Derivar o log de eventos dos spans.** Recusada: o replay de um crash não pode depender de um
coletor ter recebido os spans.

**Assinar cada linha de auditoria em vez de encadear.** Considerada na ADR-007 e recusada por custo
de gestão de chave sem ganho contra o risco que importa.

## Consequências

- Um novo dado passa por três perguntas: preciso dele para reconstruir a tarefa (evento)? alguém
  precisará provar que aconteceu (auditoria)? ajuda a depurar (span)? A resposta pode ser mais de uma,
  e cada registro guarda só o que é dele.
- Os números de `/metrics/summary` (PR #39) e de `docs/metrics.md` vêm de linhas no Postgres
  (o `summary.py` daquele PR lê `model_calls`, `tool_calls`, `tasks`, `approvals` e
  `task_events`), nunca de spans, por esta ADR.
- A allow-list de atributos de span e a redação em `append_event` são os dois pontos únicos onde
  um segredo seria barrado. Os testes de redação de eventos estão em `backend/tests/test_events.py`;
  os de span chegam com o PR #38 (`test_tracing.py`). Que nenhum log de processo vaze segredo ainda
  não é verificado: é a trilha 0.3 do plano de finalização.
- Fica a lacuna de a aplicação conectar como dono do banco (trilha 6.1) e a de a auditoria não ter
  ancoragem externa (ADR-007). Ambas limitam o que se pode afirmar em entrevista, e o README final
  deve dizê-las.
