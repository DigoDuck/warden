# ADR-039: login por senha, papéis e gestão de usuários

**Status:** aceita · **Data:** 2026-12-28 · **PR:** `feat/auth-login-users`

## Contexto

Até aqui o único jeito de usar a API era `make user-token`: um comando no host que emite um
token com os escopos que o operador digitar. Não havia senha, login, logout nem gestão de
usuários (ADR-020 e ADR-030 deixaram isso para depois). A Fase 1 de `docs/plano-finalizacao.md`
pede que tudo aconteça pelo navegador, e a trilha 1.2 é o backend disso.

O que já existia e foi reaproveitado: emissão, verificação e revogação de token por `jti`
(ADR-005), a decisão de que a API autoriza por **escopo**, não por papel (ADR-020), e a regra de
que mudança de papel é ação explícita e auditada (ADR-030).

## Decisão

**Senha com `hashlib.scrypt`** (stdlib, nenhuma dependência nova), guardada como
`scrypt$n$r$p$salt$hash`. Os parâmetros viajam com o hash: subir o custo depois não exige
migração. Parâmetros `n=2**15, r=8, p=3` (cerca de 32 MiB e 0,2 s por tentativa), a opção da
OWASP para quando 128 MiB por hash é demais: a memória é o que limita quantos logins simultâneos
uma VPS pequena aguenta. Senha de 12 a 128 caracteres, sem regra de composição; o teto existe
para limitar o trabalho do scrypt. O cálculo roda em `asyncio.to_thread`, senão travaria o event
loop e os streams SSE de todos.

**`POST /auth/login`** confere a senha e chama `issue_user_token` com os escopos do papel e
validade de 8 horas, sem refresh. **`POST /auth/logout`** revoga o `jti` do token apresentado.
**`GET /me`** devolve e-mail, papel e os escopos do token.

**Uma resposta só para toda falha de login.** Senha errada, e-mail desconhecido, conta
desativada, conta bloqueada e conta sem senha respondem o mesmo 401, e todas pagam um scrypt de
verdade (contra um hash falso quando não há o que conferir). Nem a mensagem nem o tempo dizem se
o e-mail tem conta.

**Limite de tentativas na linha do usuário.** `failed_logins` e `locked_until` ficam em `users`,
não em memória: não há Redis, e o limite precisa valer entre processos e sobreviver a reinício.
Depois de 5 erros seguidos a conta bloqueia por 60 s, dobrando a cada novo erro até o teto de 15
minutos. O login faz `SELECT ... FOR UPDATE` na linha: sem isso, dez tentativas simultâneas
leriam "zero erros" e seriam todas conferidas. Tentativa feita durante o bloqueio é recusada
**sem contar**, para que ninguém consiga manter uma conta bloqueada para sempre.

**Três papéis em uma coluna**, cada um um superconjunto do anterior (`identity/roles.py`), com
`CHECK` no banco:

| Papel | Escopos | Na policy (`user.role`) |
|---|---|---|
| `user` | `tasks:read`, `tasks:write`, `policies:read` | tarefas só leem |
| `worker` | os de `user` + `approvals:read`, `approvals:decide`, `audit:read` | pode mandar alterar código |
| `admin` | os de `worker` + `users:manage`, `admin` | pode mandar alterar código |

A regra `write-source` de `policies/default.yaml` passa a aceitar `[worker, admin]`; sem isso, as
tarefas de um admin não conseguiriam escrever código.

**Mudar papel, desativar ou redefinir senha revoga todos os tokens vivos do usuário**
(`revoke_all_for_user`). O token carrega os escopos do momento do login; sem a revogação, o mapa
de papéis seria decorativo por até 8 horas.

**Gestão de usuários** (`/users`, escopo `users:manage`): listar, criar, mudar papel, desativar
ou reativar, redefinir senha. Não há exclusão: tarefas e a trilha de auditoria continuam citando
o usuário. Cada ação grava audit com quem fez e o valor antigo e novo, nunca a senha. O **último
admin ativo** não pode ser rebaixado nem desativado: a checagem trava todos os admins ativos com
`FOR UPDATE`, em ordem de id, para que dois pedidos simultâneos não passem os dois.

**Primeiro admin por comando** (`make admin email=...`, ou
`docker compose exec api python -m warden.api.create_admin --email ...`). A senha vem de prompt
ou de stdin, nunca de argumento. Um e-mail que já existe é recusado, não promovido.

**O 403 passa a dizer o escopo que falta** (`missing scope: users:manage`). O requisito de uma
rota não é segredo, e é o que deixa a interface explicar o que falta.

## Decisões que o Diogo tomou (28/12/2026)

1. **Token em `sessionStorage`, como bearer**, e não em cookie HttpOnly. Não há superfície de
   CSRF e o SSE continua como está. O custo é conhecido: um XSS consegue ler o token. O cookie
   fica como evolução para a Fase 6, que já mexe em CSP e proxy.
2. **Uma coluna, três papéis**, em vez de separar papel de policy e papel de API. O mesmo campo
   segue com dois significados até a trilha 5.2, que decide o modelo de papéis.
3. **`worker` e `admin` decidem aprovações.** O operador do dia a dia é o usuário primário
   (`PRODUCT.md`). O custo: quem submete uma tarefa pode aprovar a própria publicação. Não há
   separação de funções.
4. **Sessão de 8 horas, sem refresh.**

## Alternativas consideradas

**bcrypt ou argon2.** Seriam dependência nova para algo que a stdlib resolve. O scrypt é
memory-hard e está em `hashlib`.

**Bloqueio definitivo após N erros.** Transforma o limite em arma: quem sabe o e-mail do admin o
tranca para fora de vez. O atraso com teto limita o estrago a 15 minutos.

**Anunciar o bloqueio (429).** Mais amigável para o dono da conta, e confirma para qualquer um
que aquele e-mail existe. Recusado; a mensagem única já diz "ou tentativas demais".

**Auditar cada senha errada.** A trilha é append-only e a rota é aberta: um estranho poderia
inflá-la sem limite. Audita-se o bloqueio (`auth.locked`); os erros individuais ficam no contador.

**Limite por IP.** Atrás de proxy a API não vê o IP real com confiança. Fica para o Caddy, na
Fase 6.

## Consequências e limites conhecidos

- **`worker` lê a trilha inteira e todas as aprovações**, de todos os usuários. `audit:read` não
  tem recorte por usuário (ADR-020, nota da trilha 1.7).
- **`make user-token` continua emitindo qualquer escopo**, por fora do mapa de papéis, e funciona
  até para usuário desativado. Exige shell no host, que já dá acesso ao banco; é ferramenta de
  dev, CI e evals, não um caminho de produção.
- **O bloqueio ainda permite incomodar:** quem sabe um e-mail consegue manter a conta bloqueada
  em janelas de até 15 minutos. Um admin destrava redefinindo a senha.
- **O usuário não troca a própria senha.** Só um admin redefine. Entra com a tela de usuários
  (trilha 1.3) se fizer falta.
- **O e-mail é comparado como foi escrito**, com maiúsculas e minúsculas.
- **A migração 0011 rebaixa para `user` qualquer papel fora dos três** (a demo gravava
  `submitter`). Só para baixo: nunca amplia o que alguém pode fazer.
- A UI ainda não tem tela de login: é a trilha 1.3. Até lá o fluxo pelo navegador segue sendo o
  token colado em Settings.
