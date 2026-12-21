"""SDK failures surface as ProviderError at the adapter (ADR-035).

The real `anthropic` SDK runs over a scripted transport: its retry loop and its status-to-exception
mapping are the code that decides which exception class arrives, so they are never replaced.
"""

import anthropic
import httpx2
import pytest
from anthropic import AsyncAnthropic

from tests import fake_secrets
from tests.anthropic_stub import STUB_MODEL, AnthropicStub, error_reply, message_reply
from warden.providers.anthropic import AnthropicProvider
from warden.providers.base import ProviderError, UserMessage

ONE_TURN = [UserMessage(text="hi")]


async def test_an_overload_after_the_sdk_retries_becomes_a_provider_error() -> None:
    stub = AnthropicStub([error_reply(529, "overloaded_error", "Overloaded")] * 3)
    provider = AnthropicProvider(stub.client(max_retries=2))

    with pytest.raises(ProviderError) as excinfo:
        await provider.generate(ONE_TURN)

    exc = excinfo.value
    assert exc.error_type == "OverloadedError"
    assert exc.status_code == 529
    assert exc.provider == "anthropic"
    assert exc.model == "claude-opus-5-5"
    assert exc.usage is None
    assert isinstance(exc.__cause__, anthropic.OverloadedError)
    # The SDK itself retried twice before giving up: three requests reached the transport.
    assert len(stub.requests) == 3


async def test_a_bad_request_is_not_retried() -> None:
    stub = AnthropicStub([error_reply(400, "invalid_request_error", "roles must alternate")])
    provider = AnthropicProvider(stub.client(max_retries=2))

    with pytest.raises(ProviderError) as excinfo:
        await provider.generate(ONE_TURN)

    assert excinfo.value.error_type == "BadRequestError"
    assert excinfo.value.status_code == 400
    assert len(stub.requests) == 1


async def test_a_connection_failure_becomes_a_provider_error() -> None:
    def refuse(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("refused")

    client = AsyncAnthropic(
        api_key=fake_secrets.anthropic_key(),
        base_url="http://anthropic.stub",
        max_retries=0,
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(refuse)),
    )

    with pytest.raises(ProviderError) as excinfo:
        await AnthropicProvider(client).generate(ONE_TURN)

    assert excinfo.value.error_type == "APIConnectionError"
    assert excinfo.value.status_code is None


async def test_a_billed_response_the_adapter_cannot_map_keeps_its_usage() -> None:
    stub = AnthropicStub(
        [
            message_reply(
                text="x",
                stop_reason="a_reason_from_the_future",
                input_tokens=100,
                output_tokens=50,
            )
        ]
    )

    with pytest.raises(ProviderError) as excinfo:
        await AnthropicProvider(stub.client()).generate(ONE_TURN)

    exc = excinfo.value
    assert exc.usage is not None
    assert exc.usage.input_tokens == 100
    assert exc.usage.output_tokens == 50
    assert exc.response_model == STUB_MODEL
    assert exc.error_type == "ValidationError"


async def test_the_detail_is_bounded() -> None:
    stub = AnthropicStub([error_reply(400, "invalid_request_error", "x" * 5000)])

    with pytest.raises(ProviderError) as excinfo:
        await AnthropicProvider(stub.client()).generate(ONE_TURN)

    assert len(excinfo.value.detail) == 300
    assert len(str(excinfo.value)) < 400


def test_an_overlong_response_model_is_cut_to_the_column_width() -> None:
    error = ProviderError(
        provider="anthropic",
        model="x",
        error_type="ValueError",
        detail="d",
        response_model="m" * 300,
    )

    assert error.response_model is not None
    assert len(error.response_model) == 128
