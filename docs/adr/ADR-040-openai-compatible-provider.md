# ADR-040: provider OpenAI-compatible e preço declarado

**Status:** aceita · **Data:** 2026-12-29 · **PR:** `feat/openai-compat-provider`

## Contexto

A trilha 2.1 de `docs/plano-finalizacao.md` pede o segundo provider: o formato chat-completions,
que serve à OpenAI, ao Ollama, ao vLLM e ao OpenRouter. O contrato (ADR-016), o ponto de extensão
(ADR-034, D2) e o erro neutro (ADR-035, D1) já previam esse adapter; o loop não muda.

Duas coisas são diferentes do provider Anthropic. O modelo por trás da URL pode ser qualquer um,
então não há tabela de preços possível. E "compatível" é uma promessa frouxa: cada servidor
diverge em algum detalhe.

## Decisão

**Um provider, `openai_compat`, e o servidor é só uma URL** (`WARDEN_OPENAI_BASE_URL`). O nome
gravado em `model_calls.provider` é esse, não o do servidor.

**O preço é declarado por quem configura**, em `WARDEN_OPENAI_INPUT_USD_PER_MTOK` e
`WARDEN_OPENAI_OUTPUT_USD_PER_MTOK`, e não tem padrão: sem ele o worker recusa iniciar. O teto
diário e o teto por tarefa somam `cost_usd`; um preço adivinhado faria os dois contarem o
dinheiro errado. `0` é válido e quer dizer "não custa" (modelo local). O preço declarado nunca
substitui uma linha de `PRICES`, o que também pega o engano mais provável: trocar só
`WARDEN_PROVIDER` e deixar o `WARDEN_MODEL` padrão, que é da Anthropic.

**Token em cache é cobrado pelo preço cheio de entrada.** O desconto varia por servidor. Contar
a mais é o lado seguro de um teto; o custo publicado de uma rodada com muito cache sai maior que
o real.

**Resposta que não dá para usar vira `ProviderError`**, com o uso junto quando ele veio: sem
`choices` (o OpenRouter devolve erro com status 200), `finish_reason` desconhecido, chamada de
tool sem `id`, corpo que não é JSON (URL sem `/v1`) e **resposta sem `usage`**. Esta última falha
fechado: gravar zero token esconderia a chamada do teto.

**Diferenças de formato resolvidas no adapter:**

| Diferença | O que o adapter faz |
|---|---|
| Alguns servidores dizem `stop` num turno que chama tools | decide pelas chamadas, não pelo rótulo |
| Turno cortado pelo limite (`length`) | nenhuma chamada é oferecida: a última pode estar pela metade |
| Argumentos que não são um objeto JSON | viram `{}`; a policy julga e o schema da tool responde o que falta |
| Não há marca de erro no resultado de tool | o texto começa com `[tool error]` |
| `prompt_tokens` inclui o cache | o cache é subtraído, senão seria cobrado duas vezes |
| `max_tokens` ou `max_completion_tokens` | o nome novo só para a OpenAI: os outros podem ignorá-lo em silêncio |

## Alternativas consideradas

**Uma tabela de preços da OpenAI em `pricing.py`.** Cobriria um dos quatro servidores, com números
que envelhecem. Os preços da Anthropic ficam na tabela porque os números publicados dependem deles.

**Custo zero quando não há preço.** É a falha que a ADR-034 existe para impedir.

**Falhar a tarefa quando os argumentos vêm malformados.** Modelo pequeno erra isso com frequência;
encerrar esconderia do experimento a chance de o modelo se corrigir.

**`capabilities` por provider agora.** O plano cita na 2.1. Ficou para a 2.3, onde a estratégia
`CapabilityBased` é quem lê: hoje seria um membro do contrato sem nenhum leitor.

## Consequências e limites

- **Nada foi testado contra um servidor real.** Os testes usam o SDK real com o transporte
  trocado, e corpos escritos a partir do formato documentado, não gravados. A ida e volta com
  Ollama fica para quem tiver um rodando; diferenças que a documentação não conta aparecem ali.
- **Um preço por processo.** Dois modelos com preços diferentes na mesma execução é assunto do
  router (2.3).
- **Argumento malformado pode virar uma chamada com os valores padrão da tool** (`list_files` sem
  filtro, por exemplo). A policy julga essa chamada como qualquer outra.
- **Preço errado declarado é teto errado.** O Warden não tem como conferir.
- `make demo` e `make evals-coding` continuam escolhendo a Anthropic. O provider novo vale para o
  worker e para `python -m warden.demo` sem `--provider`; os evals por provider são da 2.4.
- Os esforços de raciocínio (`reasoning_effort`) não são enviados: nem todo servidor aceita.
