"""Adapter for the chat-completions API: OpenAI itself, and the servers that speak the same
format (Ollama, vLLM, OpenRouter). Which one is only a base URL (ADR-040).

"Compatible" is loose in practice, so this boundary trusts the response less than the Anthropic
adapter does: the SDK builds its objects without validating them, and every field read here may
be missing, null or something the specification does not list.
"""

import json
from collections.abc import Sequence
from typing import Any, Final, cast

from openai import APIConnectionError, AsyncOpenAI, OpenAIError, omit
from openai.types.chat import (
    ChatCompletion,
    ChatCompletionMessageParam,
    ChatCompletionToolParam,
)

from warden.providers.base import (
    AssistantMessage,
    Completion,
    Message,
    ProviderError,
    Refusal,
    StopReason,
    ToolCall,
    ToolResultsMessage,
    ToolSchema,
    Usage,
    UserMessage,
    is_transient_status,
    retries_before,
)

PROVIDER_NAME = "openai_compat"
OPENAI_BASE_URL: Final = "https://api.openai.com/v1"
# Same premise as ANTHROPIC_MAX_RETRIES: the SDK's retries are the only ones a call gets
# (ADR-035), so the number is pinned instead of inherited from an SDK default.
OPENAI_MAX_RETRIES: Final = 2


def to_chat_messages(
    messages: Sequence[Message], *, system: str | None = None
) -> list[ChatCompletionMessageParam]:
    rendered: list[dict[str, Any]] = []
    if system is not None:
        rendered.append({"role": "system", "content": system})
    for message in messages:
        match message:
            case UserMessage():
                rendered.append({"role": "user", "content": message.text})
            case AssistantMessage():
                # Echoed exactly as the provider returned it. See ADR-016.
                rendered.append(message.raw_content)
            case ToolResultsMessage():
                rendered.extend(
                    {
                        "role": "tool",
                        "tool_call_id": result.tool_call_id,
                        # This API has no error flag, so the model learns it from the text.
                        "content": f"[tool error] {result.content}"
                        if result.is_error
                        else result.content,
                    }
                    for result in message.results
                )
    return cast(list[ChatCompletionMessageParam], rendered)


def to_chat_tools(tools: Sequence[ToolSchema]) -> list[ChatCompletionToolParam]:
    return [
        ChatCompletionToolParam(
            type="function",
            function={"name": t.name, "description": t.description, "parameters": t.input_schema},
        )
        for t in tools
    ]


def _arguments(raw: object) -> dict[str, Any]:
    """The call's arguments, or {} when the model did not write a JSON object.

    Not an error: a weak model does this often, and failing the task would hide it. Policy
    judges the empty arguments like any others, and the tool's own schema then answers which
    field is missing, which the model can act on.
    """
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return {}
    return raw if isinstance(raw, dict) else {}


def _tool_calls(message: Any) -> list[ToolCall]:
    calls = []
    for call in message.tool_calls or []:
        if call.type != "function":
            continue
        if not call.id:
            # Approvals, results and replay all find a call by its id.
            raise ValueError(f"the response calls {call.function.name!r} without an id")
        calls.append(
            ToolCall(
                id=call.id,
                name=call.function.name,
                arguments=_arguments(call.function.arguments),
            )
        )
    return calls


def _usage(response: ChatCompletion) -> Usage | None:
    usage = response.usage
    if usage is None or usage.prompt_tokens is None or usage.completion_tokens is None:
        return None
    details = usage.prompt_tokens_details
    cached = (details.cached_tokens or 0) if details is not None else 0
    # prompt_tokens includes the cached ones here, and `Usage` counts them apart: without the
    # subtraction they would be billed twice.
    return Usage(
        input_tokens=max(0, usage.prompt_tokens - cached),
        output_tokens=usage.completion_tokens,
        cache_read_input_tokens=cached,
    )


def from_chat_completion(
    response: ChatCompletion, *, requested_model: str, retries: int = 0
) -> Completion:
    """Map one API response onto the domain `Completion`. ValueError when it cannot be used."""
    usage = _usage(response)
    if not response.choices or response.choices[0].message is None:
        # OpenRouter reports an upstream failure as a 200 with an `error` and no choices.
        raise ValueError(f"the response has no choices: {response.model_extra or ''}")
    if usage is None:
        # Fail closed: recording it as zero tokens would hide the call from the spend cap.
        raise ValueError("the response reports no usage, so the call cannot be priced")

    choice = response.choices[0]
    message = choice.message
    refusal = None
    tool_calls: list[ToolCall] = []
    stop_reason: StopReason
    match choice.finish_reason:
        case "length":
            # The last call's arguments may be cut in half, so none of them is offered to run.
            stop_reason = "max_tokens"
        case "content_filter":
            stop_reason = "refusal"
            refusal = Refusal()
        case "stop" | "tool_calls":
            tool_calls = _tool_calls(message)
            if tool_calls:
                # Decided by the calls, not by the label: some servers say `stop` here.
                stop_reason = "tool_use"
            elif message.refusal:
                stop_reason = "refusal"
                refusal = Refusal(explanation=message.refusal)
            elif choice.finish_reason == "tool_calls":
                raise ValueError("finish_reason is tool_calls but the response calls no function")
            else:
                stop_reason = "end_turn"
        case other:
            raise ValueError(f"unusable finish_reason: {other!r}")

    return Completion(
        provider=PROVIDER_NAME,
        model=response.model or requested_model,
        stop_reason=stop_reason,
        text=message.content or "",
        tool_calls=tool_calls,
        usage=usage,
        # Fields the SDK does not know (a server's own `reasoning`) are kept by model_dump.
        raw_content=message.model_dump(mode="json", exclude_none=True),
        refusal=refusal,
        requested_model=requested_model,
        retries=retries,
        request_id=getattr(response, "_request_id", None),
    )


class OpenAICompatProvider:
    """Calls a chat-completions server. Whether a request costs money depends on the server."""

    name = PROVIDER_NAME

    def __init__(self, client: AsyncOpenAI, *, model: str) -> None:
        self._client = client
        self._model = model
        # OpenAI's reasoning models refuse `max_tokens`; other servers may silently ignore the
        # newer name, which would leave the output unlimited.
        self._new_limit_name = str(client.base_url).rstrip("/") == OPENAI_BASE_URL

    async def generate(
        self,
        messages: Sequence[Message],
        *,
        tools: Sequence[ToolSchema] | None = None,
        system: str | None = None,
        model: str | None = None,
        max_tokens: int = 16000,
    ) -> Completion:
        requested = model or self._model

        def failure(
            exc: Exception, response: ChatCompletion | None = None, retries: int = 0
        ) -> ProviderError:
            status_code = getattr(exc, "status_code", None)
            return ProviderError(
                provider=PROVIDER_NAME,
                model=requested,
                error_type=type(exc).__name__,
                status_code=status_code,
                detail=getattr(exc, "message", None) or str(exc),
                # A response that arrived was billed even when it cannot be used (ADR-035).
                usage=_usage(response) if response is not None else None,
                response_model=response.model if response is not None else None,
                # A timeout is an APIConnectionError too.
                transient=isinstance(exc, APIConnectionError) or is_transient_status(status_code),
                retries=retries,
            )

        try:
            # The raw response only for `retries_taken`, which the parsed one does not carry.
            raw = await self._client.chat.completions.with_raw_response.create(
                model=requested,
                messages=to_chat_messages(messages, system=system),
                tools=to_chat_tools(tools) if tools else omit,
                max_completion_tokens=max_tokens if self._new_limit_name else omit,
                max_tokens=omit if self._new_limit_name else max_tokens,
            )
            response: object = raw.parse()
        except OpenAIError as exc:
            raise failure(exc, retries=retries_before(exc)) from exc
        if not isinstance(response, ChatCompletion):
            # The SDK hands back the raw text of a 200 that is not JSON.
            raise failure(ValueError("the answer is not a chat completion; check the base URL"))
        try:
            return from_chat_completion(
                response, requested_model=requested, retries=raw.retries_taken
            )
        except ValueError as exc:
            raise failure(exc, response, raw.retries_taken) from exc
