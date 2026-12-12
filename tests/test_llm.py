"""AnthropicModel against a fake HTTP transport: checks the request the SDK sends and the error mapping.
No network and no API key are used."""

import json

import anthropic
import httpx2 as httpx  # the anthropic SDK uses httpx2
import pytest

from app.llm import AnthropicModel
from app.resilience import FatalError, RetryableError
from app.tools import tool_definitions


def model_with(handler) -> AnthropicModel:
    client = anthropic.Anthropic(api_key="test-key", max_retries=0,
                                 http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    return AnthropicModel(effort="medium", client=client)


def ok_response(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={
        "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-opus-5-5",
        "content": [{"type": "text", "text": "Looking up."},
                    {"type": "tool_use", "id": "toolu_1", "name": "find_customer",
                     "input": {"email_domain": "kaveriinfra.example"}}],
        "stop_reason": "tool_use", "stop_sequence": None,
        "usage": {"input_tokens": 1200, "output_tokens": 80}})


def test_request_shape_and_reply_conversion():
    seen = {}

    def handler(request):
        seen["body"] = json.loads(request.content)
        seen["beta"] = request.headers.get("anthropic-beta", "")
        return ok_response(request)

    reply = model_with(handler).create(model="claude-opus-5-5", system="sys",
                                       messages=[{"role": "user", "content": "hi"}], tools=tool_definitions())
    body = seen["body"]
    assert body["model"] == "claude-opus-5-5" and body["max_tokens"] == 16000
    assert body["output_config"] == {"effort": "medium"} and body["fallbacks"] == "default"
    assert "thinking" not in body and "tool_choice" not in body
    assert "server-side-fallback-2026-07-01" in seen["beta"]
    assert len(body["tools"]) == 7
    assert reply["stop_reason"] == "tool_use"
    assert reply["usage"] == {"input_tokens": 1200, "output_tokens": 80}
    assert reply["content"][1] == {"type": "tool_use", "id": "toolu_1", "name": "find_customer",
                                   "input": {"email_domain": "kaveriinfra.example"}}


@pytest.mark.parametrize("status,exc", [(429, RetryableError), (500, RetryableError), (529, RetryableError),
                                        (400, FatalError), (401, FatalError)])
def test_status_mapping(status, exc):
    m = model_with(lambda r: httpx.Response(status, json={"type": "error", "error": {"type": "x", "message": "m"}}))
    with pytest.raises(exc):
        m.create(model="claude-opus-5-5", system="s", messages=[{"role": "user", "content": "hi"}], tools=[])


def test_network_error_is_retryable():
    def boom(request):
        raise httpx.ConnectError("reset")

    with pytest.raises(RetryableError):
        model_with(boom).create(model="claude-opus-5-5", system="s", messages=[{"role": "user", "content": "x"}], tools=[])
