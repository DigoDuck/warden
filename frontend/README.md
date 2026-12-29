# Frontend do Warden

Frontend do control plane (Vite + React + TypeScript). A base de ferramental veio na Semana 4
(`docs/plano-12-semanas.md`, ADR-023), sem decisão visual; a identidade visual veio depois, e vive no
`DESIGN.md` da raiz (tokens de cor, tipografia, espaçamento, ícones e acessibilidade), aplicada
pelo ADR-024. Há paleta e fontes (Fira Sans e Fira Code, self-hosted), mas **não há kit de
componentes** (shadcn ou outro): os componentes são próprios, em `src/components/ui/`.

A interface é em inglês. Rotas: `/` (Tasks), `/tasks/new`, `/tasks/:id`, `/approvals`, `/policies`
(regras e simulação), `/audit` (trilha e verificação da cadeia), `/metrics`, `/users`
(administração, escopo `users:manage`) e `/login`; qualquer outro caminho mostra a tela 404.

## Rodar localmente

```bash
npm ci
npm run dev        # http://localhost:5173
npm run typecheck  # tsc --noEmit
npm run lint       # eslint .
npm test -- --run  # vitest
npm run build      # build de produção
npm run e2e        # Playwright contra processos reais (ver "Testes de navegador")
```

Requer Node **22.12+** (a máquina de desenvolvimento usa 22.14.0) e o backend em
`../backend` com dependências instaladas (`uv sync --directory backend`): o cliente
tipado é gerado a partir do schema OpenAPI real do backend, não de um arquivo estático.

## Cliente de API tipado (`npm run gen:api`)

`src/api/schema.d.ts` **não é versionado** (veja `.gitignore` na raiz do repo). Ele é gerado
por `scripts/gen-api.mjs`, que roda `warden.api.openapi_export` (novo arquivo do backend, o
único que este track pode adicionar) via `uv` e converte o JSON resultante com
`openapi-typescript`. Esse script roda antes de `dev`, `build`, `test` e `typecheck`
(hooks `pre*` no `package.json`), então o schema nunca fica desatualizado em relação às
rotas de `warden/api/routes_*.py`: se o backend mudar um contrato, o próximo comando já
gera o tipo novo, e um uso incompatível quebra o `tsc --noEmit` na hora.

O cliente chama a API na mesma origem, sob `/api`, e o `server.proxy` do `vite.config.ts`
repassa para o backend em `http://127.0.0.1:8000` (o que `make api` sobe) tirando o
prefixo. Motivo: o backend não tem CORS, então uma chamada direta de `:5173` para `:8000`
morre no preflight do navegador. No `docker compose up` o container `frontend` já faz o mesmo papel com Caddy (`frontend/Caddyfile`, que serve o
build estático e repassa `/api` para a `api`); TLS e domínio público ficam para a Fase 6 do
`docs/plano-finalizacao.md`. `VITE_API_BASE_URL` sobrescreve a base se precisar.

`src/api/client.ts` é um wrapper fino sobre `fetch`, tipado a partir de `schema.d.ts`: anexa
o bearer token (ver abaixo), e transforma qualquer resposta não 2xx em um `ApiError`
tipado em vez de deixar o chamador checar `response.status` manualmente.

## Login e sessão

Toda rota, menos `/login`, pede sessão (ADR-039). O primeiro admin é criado no backend com
`python -m warden.api.create_admin --email ...` (ou `make admin email=...`); os demais usuários, na
tela "Users". A tela "Sign in" chama `POST /auth/login` e guarda o token em `sessionStorage`, como
bearer, nunca em `localStorage`: ele vale só para a aba atual. `GET /me` diz quem está logado e
com quais escopos, e a navegação esconde o que o papel não abre (quem autoriza é a API; cada tela
mantém o próprio estado 403). "Sign out" chama `POST /auth/logout`, que revoga o token. Uma
resposta 401 de qualquer chamada limpa o token e o cache e volta para `/login`, que leva de volta
à tela em que o usuário estava.

`make user-token` continua existindo só como caminho de dev e CI.

## Por que cada dependência não óbvia

- **`@tailwindcss/vite`** em vez do PostCSS clássico: Tailwind v4 troca a configuração em
  JS por um plugin de build; menos arquivo de config.
- **`openapi-typescript`**: gera tipos a partir do OpenAPI em vez de escrever `interface`
  manualmente para cada rota, a fonte de verdade fica no backend.
- **`vitest` + `@testing-library/react` + `jsdom`**: mesma escolha do `docs/briefing.md`
  (tabela de stack). `jsdom` fica fixado em `29.x` porque a versão `30` exige uma patch
  de Node mais nova do que a instalada na máquina de dev (`22.14.0`); ver `engines.node`
  do pacote.
- **`typescript` fixado em `5.9.x`**: `typescript-eslint` ainda não suporta a major `7`
  (`typescript: '>=4.8.4 <6.1.0'` no `peerDependencies`).
- **`react`/`react-dom` fixados em `18.3.x`**: a stack do briefing pede React 18, não a
  major mais recente do registry.
- Nenhum kit de UI (shadcn ou outro) foi instalado: decisão deliberada, mantida no ADR-024; os tokens do
  `DESIGN.md` mais o Tailwind v4 cobrem as telas atuais.

## Testes de navegador (`npm run e2e`, ou `make e2e` na raiz)

`e2e/flow.e2e.ts` percorre, num Chromium real, o fluxo que a Fase 1 promete: entrar, submeter uma
tarefa, ver a negação da policy na timeline, aprovar o pull request e ver a tarefa concluída. Em
seguida passa o axe (WCAG 2.1 A e AA) em todas as telas, já com dados.

Nada é simulado dentro da aplicação. `e2e/stack.py` cria o banco `warden_e2e` do zero, roda as
migrações, cria dois usuários e sobe a API e um worker de verdade: o worker reivindica a tarefa,
executa as tools num container de sandbox, roda lint, tipos e testes, e abre o pull request por
HTTP. Só as duas bordas que o resto do projeto já substitui em teste são falsas: o modelo
(`FakeProvider` repetindo `e2e/script.yaml`) e o GitHub (`backend/tests/fake_github.py` atrás de um
socket). O lançador sobrescreve `GITHUB_TOKEN`, `GITHUB_REPO` e `GITHUB_API_URL`, para que essa
pilha nunca alcance o GitHub real, mesmo que o shell tenha um token.

Precisa de Postgres em `DATABASE_URL`, de Docker com a imagem `warden-sandbox:dev` (`make
sandbox-image`) e, uma vez por máquina, de `npx playwright install chromium`. Um worker, sem
retry: um teste que só passa na segunda tentativa esconderia o tipo de defeito de tempo que esta
suíte existe para achar.
