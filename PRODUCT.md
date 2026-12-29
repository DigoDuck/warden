# Product

<!-- impeccable:product-schema 1 -->

> Fatos de produto do Warden, confirmados pelo Diogo em 27/12/2026 na abertura da Fase 1 de
> `docs/plano-finalizacao.md`. Direção visual não mora aqui: está em `DESIGN.md`.

## Platform

web

## Users

**Primário: engenheiro de plataforma que opera agentes no dia a dia.** Ele submete tarefas,
acompanha execuções, decide aprovações e, quando algo sai errado, reconstrói o que aconteceu. Usa
o Warden em desktop, ao lado de um terminal e de um repositório, várias vezes por dia. Conhece
os termos (policy, scope, token, diff) e não precisa que a tela os explique.

**Secundário: avaliador técnico** (entrevistador, visitante da demo) que abre o sistema por
poucos minutos. Não é para quem a tela é desenhada, mas ela precisa ser legível para ele sem
tutorial: o que o operador vê é a própria demonstração.

## Product Purpose

Warden é um control plane para workloads agentic: agentes rodam como deploys, com identidade
própria, política determinística, sandbox sem rede, evidência independente e auditoria
append-only. Existe para que deixar um agente agir seja uma decisão do sistema, não um ato de
confiança no modelo.

Sucesso, para o operador: saber em segundos o estado de cada tarefa, por que uma ação foi
permitida, negada ou parada para aprovação, quanto custou, e poder provar depois o que aconteceu.

O que alguém precisa entender em dois minutos de uso: **o modelo propõe, o control plane
decide**, demonstrado por uma negação de policy, uma aprovação humana e a evidência verificada.

## Positioning

Três afirmações que um painel de observabilidade de LLM ou de framework de agentes não pode
fazer com verdade:

1. **A policy é determinística e fica fora do modelo.** Default deny, o efeito mais restritivo
   vence, e nenhuma saída do modelo é tratada como instrução.
2. **A evidência é calculada pelo control plane**, nunca tirada do relato do agente. O que o
   modelo escreveu é rotulado como gerado; o que o sistema mediu, como verificado.
3. **A trilha de auditoria é append-only e encadeada por hash**, verificável por qualquer leitor.

## Operating Context

- Fluxo principal: submeter tarefa, acompanhar a timeline, decidir aprovações, ler evidência e
  verdict, conferir custo, auditar depois.
- Ambiente: desktop, navegador, sessão longa; `docker compose up` local ou uma VPS.
- Ao lado: terminal, o repositório alvo, o pull request que o control plane abre, o Jaeger
  para o trace.
- A fila de aprovações é a tela onde um erro custa mais: aprovar publica algo fora do sistema.

## Capabilities and Constraints

- Hoje: fila de tarefas durável, policy engine em YAML, sandbox Docker sem rede, tokens curtos
  por execução, aprovação humana, verificação com evidência e verdict, publicação de PR depois
  do verdict, auditoria com hash chain, métricas de custo, teto diário de gasto.
- A policy é somente leitura pela interface: muda por commit, não pela tela.
- **Idioma da interface: inglês.** Os termos do domínio ficam em inglês em todo lugar: allow,
  deny, require approval, verdict, policy, scope, evidence, audit.
- Documentação do projeto (`docs/`, ADRs, este arquivo, `DESIGN.md`) em português.
- Desktop primeiro. Abaixo de 1024px a tela precisa funcionar, sem compromisso de refinamento
  antes da Fase 7.
- Ainda não decidido: modelo de papéis da interface (trilha 1.2), modo demo público (Fase 6).

## Brand Commitments

- Nome: Warden. Linha: "Run agents like you run deploys".
- Voz: seca, operacional, precisa. Frases curtas, sem entusiasmo, sem metáfora. Um erro diz o
  que falhou e o que fazer.
- Sem logo, cor ou fonte fixados fora do `DESIGN.md`. O que está lá pode evoluir.

## Evidence on Hand

- `docs/metrics.md`: medições reais com data, dataset e versão.
- `docs/adr/`: decisões e alternativas descartadas.
- `make demo-fake`: uma tarefa completa, roteirizada, sem custo.
- Não existem depoimentos, clientes nem benchmarks comparativos. Não inventar.

## Product Principles

1. **A decisão aparece antes do detalhe.** Efeito, regra que decidiu e motivo vêm antes de
   argumentos e JSON.
2. **Proveniência sempre visível.** Nada que o modelo gerou aparece sem rótulo ao lado do que o
   sistema verificou.
3. **Toda ação irreversível pede confirmação** e mostra o que será liberado: escopos, prazo,
   custo até ali.
4. **A interface não promete o que o backend não garante.** Uma simulação de policy diz que é
   simulação; uma métrica diz de quando é e sobre o quê.
5. **Utilizável sem terminal.** O que o operador precisa fazer no dia a dia cabe no navegador.

## Accessibility & Inclusion

WCAG 2.1 AA. Teclado em todo fluxo, foco sempre visível, estado nunca só por cor, respeito a
`prefers-reduced-motion`. Checagem automática com axe na trilha 1.8.
