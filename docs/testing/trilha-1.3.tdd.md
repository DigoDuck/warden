# Evidência TDD: trilha 1.3 (login na UI)

**Branch:** `feat/login-ui` · **Data:** 2026-12-29 · **Plano de origem:** `docs/plano-finalizacao.md`, Fase 1, linha 1.3.
Não houve arquivo `*.plan.md`; as jornadas abaixo foram derivadas da linha do plano e da ADR-039.

## Jornadas

1. Como operador, quero entrar com e-mail e senha, para usar o sistema sem terminal.
2. Como operador, quero ser levado ao login quando a sessão acaba e voltar para onde estava.
3. Como operador, quero ver quem sou e sair, para encerrar a sessão no servidor.
4. Como admin, quero criar usuários, mudar papel, desativar e redefinir senha pela tela.
5. Como usuário sem um escopo, quero ver só o que posso usar e uma explicação quando não posso.

## Ciclos RED e GREEN

Comando em todos: `npm test -- --run` em `frontend/` (o grupo entre parênteses filtra o arquivo).

| Grupo | Commit RED | Resultado RED | Commit GREEN | Resultado GREEN |
|---|---|---|---|---|
| Sessão, guarda de rota, 401, escopo do 403 | `19b3f51` | 11 falharam, 209 passaram | `2410e68` | 220 passaram |
| Tela de login (`Login`) | `1c7a048` | 16 falharam de 16 | `7c863cf` | 236 passaram |
| Chip do usuário, sair, navegação por escopo (`AppShell`) | `9b9401b` | 6 falharam, 11 passaram | `84a4231` | 236 passaram |
| Tela de usuários (`Users`) | `56a3c10` | 20 falharam de 20 | `fde669b` | 258 passaram |

Um teste já passava no RED ("worker não vê o link Users"): vale só como regressão.
Depois do último GREEN houve um commit de correção (`b90344f`): o lint recusou `Date.now()` durante
a renderização, e o bloqueio de conta passou a ser comparado com a hora em que a lista foi buscada.

## O que os testes garantem

| # | Garantia | Arquivo de teste | Tipo | Resultado |
|---|---|---|---|---|
| 1 | Sem token, qualquer rota do shell leva a `/login?next=<rota>` | `components/SessionGuard.test.tsx` | componente | PASS |
| 2 | Um 401 limpa token e cache e leva a `/login?...&reason=expired`, sem laço | `components/SessionGuard.test.tsx`, `App.test.tsx` | componente | PASS |
| 3 | `missing scope: X` de um 403 vira o escopo mostrado na tela | `api/client.test.ts` | unidade | PASS |
| 4 | Login guarda o token e segue para `next` | `pages/Login.test.tsx` | componente | PASS |
| 5 | `next` externo (`//evil.example`, `https://...`, `/\host`) é trocado por `/` | `pages/Login.test.tsx` | componente | PASS |
| 6 | Senha errada: um alerta, e-mail mantido, senha limpa, foco na senha | `pages/Login.test.tsx` | componente | PASS |
| 7 | 422 aparece no campo; erro de rede tem mensagem própria | `pages/Login.test.tsx` | componente | PASS |
| 8 | Sair limpa a aba mesmo se o pedido de logout falhar | `components/AppShell.test.tsx` | componente | PASS |
| 9 | Itens de navegação seguem os escopos; sem `approvals:read` não há sondagem | `components/AppShell.test.tsx` | componente | PASS |
| 10 | Criar usuário: senha curta barrada antes do pedido; 409 no campo de e-mail | `pages/Users.test.tsx` | componente | PASS |
| 11 | Mudar papel, desativar e redefinir senha passam por diálogo de confirmação | `pages/Users.test.tsx` | componente | PASS |
| 12 | 409 do último admin vira mensagem com o que fazer | `pages/Users.test.tsx` | componente | PASS |

## Verificação fora dos testes unitários

Chromium real contra a API real desta branch (banco de dev migrado), 12 passos, todos conferidos:
guarda de rota preservando a query; senha errada com alerta e foco; login voltando para a rota
pedida; navegação do admin; senha curta recusada; usuário criado com toast; último admin recusado;
sair limpando o token; navegação reduzida para o papel `user`; zero pedidos a `/approvals` em 6 s
como `user`; `/users` mostrando "sem permissão"; sessão revogada no servidor levando a
`/login?...&reason=expired`. Nenhum erro no console.

## Cobertura e lacunas

`npx vitest run --coverage` (pacote `@vitest/coverage-v8` instalado sem salvar; o repositório não
tem ferramenta de cobertura no frontend): linhas 97,88% (739/755), ramos 90,64% (678/748),
funções 97,33%, instruções 97,1%. Não há gate de cobertura no CI do frontend.

Não coberto: o prompt nativo de senha do navegador, larguras abaixo de 1024px, e o fluxo completo
com worker (trilha 1.8).
