# Evidência TDD: trilha 1.8 (e2e no navegador)

**Branch:** `feat/e2e-browser-flow` · **Data:** 2026-12-29 · **Plano de origem:** `docs/plano-finalizacao.md`, Fase 1, linha 1.8
("Playwright: login, submeter, ver deny, aprovar, concluir; checagem axe; job no CI"). Não houve
arquivo `*.plan.md`.

## Jornadas

1. Como operador, quero entrar, submeter uma tarefa, ver o que a policy negou, aprovar o pull
   request e ver a tarefa concluída, tudo pelo navegador.
2. Como visitante, quero que uma senha errada seja recusada sem revelar o motivo.
3. Como pessoa que usa leitor de tela ou teclado, quero telas sem violação detectável de WCAG A/AA.

## Não houve RED clássico, e por quê

Esta trilha não cria comportamento: ela testa de ponta a ponta o que as trilhas 1.1 a 1.7 já
entregaram. Na primeira execução os quatro testes passaram. Um teste que nunca falhou não prova
nada, então a prova de que eles não são vazios foi feita **quebrando o sistema de propósito**, que
é a convenção deste repositório ("Non-vacuous (verified)" em `evals/datasets/behavioral_v1.yaml`):

| Mutação | Comando | Resultado |
|---|---|---|
| Tirar de `e2e/script.yaml` o passo que lê `.env` | `npx playwright test -g "operator submits"` | **FALHOU** em `flow.e2e.ts:52`: `getByRole('tabpanel').getByText('Denied')` não encontrado |
| Página de login com contraste ruim e um campo sem rótulo, plantados por script | teste temporário, não versionado | axe acusou `color-contrast` e `label`; na página íntegra, 15 regras passaram |

As duas mutações foram desfeitas antes do commit.

## Defeito de integração encontrado no caminho

Esta é a primeira branch em que os PRs da Fase 1 rodam juntos. O `typecheck` falhou: o #66 usa
`ProvenanceBadge kind="gerado" | "verificado"` e o #67 renomeou os valores para `"generated" |
"verified"`. Dez testes de `Approvals` falharam pelo mesmo motivo. Corrigido no commit
`Use the renamed provenance kinds in the approval card`, que depois foi levado para o #67, junto
com um merge do #66: por isso o #66 entra antes do #67.

## O que os testes garantem

Comando: `npm run e2e` em `frontend/` (ou `make e2e` na raiz). Resultado: `4 passed (31.5s)`.

| # | Garantia | Teste (`frontend/e2e/flow.e2e.ts`) | Resultado |
|---|---|---|---|
| 1 | Senha errada mostra um alerta genérico e não sai do login | `a wrong password is refused without saying why` | PASS |
| 2 | Uma tarefa submetida pela tela chega a "Waiting for approval" só depois de verificação e verdict | `an operator submits a task, ...` | PASS |
| 3 | A leitura de `.env` aparece na timeline como **Denied**, com a regra `never-read-secrets` | idem | PASS |
| 4 | A aba Diff mostra `src/notes.py` com o selo **Verified** | idem | PASS |
| 5 | A fila mostra a regra `open-pr-needs-human`, e o diálogo diz que libera `github:pr:open` | idem | PASS |
| 6 | Aprovar pela tela faz o worker retomar, abrir o PR e a tarefa terminar **Succeeded** | idem | PASS |
| 7 | Tasks, New task, Detalhe, Approvals (histórico), Policies, Audit, Metrics e Users, com dados, sem violação axe WCAG 2.1 A/AA | `the screens an operator uses have no detectable ...` | PASS |
| 8 | A tela de login sem violação axe | `the sign-in screen has no detectable ...` | PASS |

O estado deixado no banco depois da execução confirma que o caminho foi o real, e não um atalho
do teste: eventos `task.created`, `policy.decided` (deny), `verify.recorded` ×4, `verify.verdict`,
`publish.requested`, `approval.requested`, `approval.granted`, `tool.executed`, `task.finished`;
evidências `diff=ok`, `lint=passed`, `types=passed`, `tests=passed`; tarefa `SUCCEEDED`.

## O que é real e o que é substituto

Real: Postgres, migrações, API, login por senha, worker, sandbox Docker, lint, tipos e testes do
repositório alvo, fila de aprovação, chamada HTTP que abre o PR, o navegador.
Substituto: o modelo (`FakeProvider` com `e2e/script.yaml`) e o GitHub (`tests/fake_github.py`
atrás de um socket), as mesmas duas bordas que os testes de backend já substituem.

## Lacunas conhecidas

- **Localmente a imagem de sandbox foi uma substituta sem `git`**: a sessão que escreveu isto não
  alcança os mirrors do Debian. O roteiro usa `write_file`, que não depende de `git`. A prova com
  a imagem real é o job `e2e` do CI.
- **axe só acha o que é detectável por máquina**: não testa ordem de foco, leitura por leitor de
  tela nem telas abaixo de 1024px.
- O Detalhe é auditado na aba Timeline; as abas Cost, Diff, Evidence e Decision não passam pelo axe.
- Fluxos não cobertos: rejeitar uma aprovação, cancelar uma tarefa, usuário com papel `user`,
  conta bloqueada, gestão de usuários. Estão cobertos por testes de componente e de API.
- Não há medição de cobertura para e2e. A cobertura dos testes unitários do frontend na base desta
  branch (trilha 1.3) foi de 97,88% de linhas.
