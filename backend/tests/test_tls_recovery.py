import json
import ssl

import httpx
import pytest
from openai import APIConnectionError, AsyncOpenAI

from app.agents.openai_agent import OpenAIAgent
from app.agents.transport import failure_details, retry_reason
from tests.test_tool_protocol import stimulus


def sdk_factory(monkeypatch, handler):
    clients = []

    def factory(**kwargs):
        kwargs["http_client"] = httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
            event_hooks=kwargs.get("http_client").event_hooks if kwargs.get("http_client") else {},
        )
        client = AsyncOpenAI(**kwargs)
        clients.append(client)
        return client

    monkeypatch.setattr("openai.AsyncOpenAI", factory)
    return clients


def valid_response(request):
    return httpx.Response(200, request=request, json={
        "id": "tls-test", "model": "test-model", "object": "chat.completion", "created": 0,
        "choices": [{"index": 0, "finish_reason": "tool_calls", "message": {"role": "assistant", "content": None,
                     "tool_calls": [{"id": "test", "type": "function", "function": {"name": "work", "arguments": "{}"}}]}}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}})


async def test_ssl_read_failure_recovers_on_new_client_and_preserves_uncertainty(monkeypatch):
    requests = []

    async def handler(request):
        requests.append(request)
        trace = request.extensions.get("trace")
        if trace:
            await trace("http11.send_request_headers.started", {"request": "secret must not be logged"})
            await trace("http11.receive_response_headers.started", {})
        if len(requests) == 1:
            error = ssl.SSLError(ssl.SSL_ERROR_SSL, "secret must not be logged")
            error.reason = "DECRYPTION_FAILED_OR_BAD_RECORD_MAC"
            if trace:
                await trace("http11.receive_response_headers.failed", {"exception": error})
            raise error
        return valid_response(request)

    clients = sdk_factory(monkeypatch, handler)
    monkeypatch.setattr("app.agents.openai_agent.asyncio.sleep", no_sleep)
    agent = OpenAIAgent("red", "test-model", api_key="secret", base_url="https://example.test")
    try:
        decision = await agent.decide(*stimulus())
        assert decision.tool_call_ok is True
        assert len(clients) == 2 and clients[0].is_closed()
        assert len(requests) == 2 and requests[0].content == requests[1].content
        event = decision.raw["transport"][0]
        assert event["retry_reason"] == "tls_transport"
        assert event["possible_duplicate_inference"] is True
        assert event["causes"][-1]["reason"] == "DECRYPTION_FAILED_OR_BAD_RECORD_MAC"
        assert decision.raw["http_requests"][0]["last_stage"] == "http11.receive_response_headers.failed"
        assert "secret" not in json.dumps(decision.raw)
    finally:
        await agent.client.close()


async def no_sleep(delay):
    pass


@pytest.mark.parametrize("certificate", [False, True])
async def test_ssl_recovery_is_bounded_and_never_retries_bad_certificates(monkeypatch, certificate):
    calls = []

    async def handler(request):
        calls.append(request)
        error = (ssl.SSLCertVerificationError(1, "bad certificate") if certificate
                 else ssl.SSLError(1, "tls interrupted"))
        raise error

    clients = sdk_factory(monkeypatch, handler)
    monkeypatch.setattr("app.agents.openai_agent.asyncio.sleep", no_sleep)
    agent = OpenAIAgent("red", "test-model", api_key="secret", base_url="https://example.test")
    try:
        with pytest.raises(APIConnectionError):
            await agent.decide(*stimulus())
        assert len(calls) == (1 if certificate else 3)
        assert len(clients) == len(calls)
        assert agent.last_metadata["transport"][-1]["retry"] is False
    finally:
        await agent.client.close()


def test_ssl_diagnostics_keep_safe_fields_and_cause_module_only():
    error = ssl.SSLError(1, "Bearer private-key https://private.example/path")
    error.reason = "UNEXPECTED_EOF_WHILE_READING"
    report = failure_details(error)
    assert report["causes"][0]["module"] == "ssl"
    assert report["causes"][0]["reason"] == "UNEXPECTED_EOF_WHILE_READING"
    assert "private" not in json.dumps(report)


def test_certificate_failure_wrapped_as_connect_error_is_not_retried():
    error = httpx.ConnectError("bad certificate")
    error.__cause__ = ssl.SSLCertVerificationError(1, "verification failed")
    assert retry_reason(error) is None


async def test_production_client_keeps_certificate_verification_enabled():
    agent = OpenAIAgent("red", "test-model", api_key="test", base_url="https://example.test")
    try:
        context = agent.client._client._transport._pool._ssl_context
        assert context.verify_mode == ssl.CERT_REQUIRED
        assert context.check_hostname is True
        assert agent.client.max_retries == 0
    finally:
        await agent.aclose()
