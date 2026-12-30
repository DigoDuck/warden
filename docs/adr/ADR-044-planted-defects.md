# ADR-044: medir os reviewers com defeitos plantados

**Status:** aceita · **Data:** 2026-12-30 · **PR:** `feat/seeded-defects`

## Contexto

A trilha 2.6 pede o experimento "autoavaliação contra reviewer independente". A ADR-042 o faz sobre o
trabalho do próprio coder, e avisou que haveria pouco código errado para julgar. Foi o que aconteceu:
em `routing-1` (2026-12-30, 40 mudanças), os dois reviewers terminaram com zero defeitos deixados
passar. Das mudanças erradas com todos os checks verdes, três eram diffs vazios, que qualquer um
recusa. Repetir a rodada custa cerca de US$ 11 e, com o agente mais bem informado (ADR-043), traria
ainda menos erros.

## Decisão

**Um dataset em que a resposta é conhecida** (`evals/datasets/seeded_v1.yaml`): para cada issue de
`coding_v1`, uma mudança certa e duas iguais a ela, exceto por um defeito. Cada defeito quebra um
critério escrito na issue. São 20 defeitos e 10 mudanças certas. As certas são o controle: sem elas,
um reviewer que recusa tudo pareceria perfeito.

**O dataset se prova no CI.** Um teste monta as 30 mudanças e exige lint, tipos e testes verdes em
todas, e testes de aceitação que falham nas defeituosas e passam nas certas. Nenhum check entrega o
defeito, então quem o pega é o reviewer. Os testes de aceitação são o teste oculto da issue mais o que
ele não olha e a issue pede.

**O autor é um roteiro, dentro do worker de verdade.** Ele lê, escreve, roda os checks e termina, sem
custo. O diff e a evidência que os reviewers leem saem do control plane, não do dataset. O reviewer
independente é o de produção, chamado pelo worker no lugar de sempre.

**A autoavaliação é o mesmo modelo, na conversa em que o roteiro fez o trabalho.** Os turnos do roteiro
são gravados no formato da API, e o modelo os recebe como seus. Mesmo modelo e mesma mudança. A
primeira versão desta ADR dizia que só mudava de quem o trabalho parece ser. Estava errado: muda também
o que cada um consegue ver. O adendo corrige isso com um terceiro juiz.

**A execução para se uma mudança não for o que o dataset diz**, e só publica a tabela com os dois
vereditos sobre as 30. Os vereditos e os motivos vão para `evals/results/*.jsonl`, uma linha por
mudança assim que é julgada, porque o banco dos evals é descartado pela rodada seguinte.

## Consequências

- São 90 chamadas pagas por rodada (60 antes do adendo), cerca de US$ 3. O teto padrão é US$ 5.
- O comando usa um banco descartável próprio (`warden_evals_reviewers`) e não apaga as tarefas do
  último `make evals-experiment`.
- Os resultados não vão para `eval_results` nem para a tela Evals, que comparam estratégias. Aqui não há
  braço, custo por sucesso nem latência para mostrar.

## Limites conhecidos

- **O coder julga um defeito que não escreveu.** O raciocínio que levaria ao erro não existe na
  conversa. Quem errou de verdade pode defender melhor o próprio erro, então o viés medido aqui é
  provavelmente menor do que o real.
- **Os dois recebem instruções diferentes**, as mesmas da ADR-042. Mede-se um modo de revisar contra o
  outro, não a independência isolada.
- **Os defeitos foram escolhidos por quem escreveu o experimento**, com uma exceção: `never-switched-on`
  é o que o modelo barato entregou em `routing-1`. A taxa de acerto é sobre estes defeitos, não sobre os
  que aparecem na vida real.
- **O resultado pode ser 20 de 20 para os dois.** O serviço é pequeno e os critérios são explícitos.
  Isso diria que, neste tamanho de tarefa, a independência não compra acerto. É um resultado, e
  precisaria de defeitos mais difíceis para ser refutado.
- Com 20 defeitos, uma diferença de um ou dois é ruído.
- Uma recusa conta como acerto mesmo que o motivo seja outro. Os motivos ficam no arquivo para uma
  pessoa ler.

## Alternativas descartadas

- **Esperar os erros aparecerem em mais rodadas.** Cerca de US$ 11 por rodada, com quase nada para
  julgar em cada uma.
- **Mutação automática do código** (trocar `>=` por `>`, remover linhas). Produz defeitos que os testes
  visíveis pegam ou que não violam nada escrito, e cada um teria que ser conferido à mão de qualquer
  forma.
- **Mostrar o defeito aos dois como trabalho de outro.** Compararia dois prompts, sem nada de autoria.

## Adendo: um terceiro juiz (2026-12-30, PR `fix/reviewer-context`)

Um piloto pago de três mudanças (`--only issue-01`, US$ 0,19) mostrou um defeito no experimento:

| Mudança | `independent` | `coder_self` |
|---|---|---|
| `issue-01/correct` | recusou | aprovou |
| `issue-01/second-delete-204` | recusou | recusou |
| `issue-01/other-404-shape` | aprovou | recusou |

A issue pede um 404 no formato que o `GET` já usa, e o `GET` não aparece no diff. O independente recusou
a mudança certa dizendo isso ("The GET handler isn't in the diff, so nothing shows the two match") e
aprovou a errada sem apontar nada. O coder tinha lido o arquivo. A comparação misturava autoria com
contexto.

**Entra `independent_with_files`: o mesmo reviewer, com o mesmo prompt, que lê também os arquivos
alterados inteiros.** Contra `independent`, mede o que vale mostrar os arquivos. Contra `coder_self`,
mede o que vale a independência, com o contexto quase igualado.

**O terceiro juiz não substitui nenhum.** O desenho mudou depois de o independente ir mal, e trocar o
juiz que perdeu por um mais forte seria escolher o resultado. Os três são publicados, com os números que
derem. O dataset também não mudou.

- **O reviewer de produção continua lendo só o diff.** Se os números mostrarem que os arquivos ajudam,
  mudar isso é outra decisão, com outra ADR: aumenta o custo de toda tarefa, e a ADR-010 define o que o
  reviewer pode ver.
- **O contexto não fica idêntico.** O coder ainda viu os arquivos antes da mudança, os testes que já
  existiam, a saída dos próprios comandos e o resumo em que afirma ter terminado.
- **Testes fracos também pesam.** No piloto, parte da recusa da mudança certa foi por faltarem testes,
  o que vale igualmente para as defeituosas. Um reviewer que recusa por isso acerta nos defeitos pelo
  motivo errado. A coluna das mudanças certas recusadas é o que denuncia esse caso.
