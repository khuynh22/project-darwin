import copy
import json
from types import SimpleNamespace

import httpx
import pytest
from openai import APIConnectionError, AsyncOpenAI, NotFoundError

from app.agents.base import BaseAgent
from app.agents.openai_agent import OpenAIAgent
from app.config import get_settings
from app.models.agent import Agent
from app.oracle.schemas import TOOL_DEFINITIONS


def response(*calls, content="", finish_reason="tool_calls"):
    return SimpleNamespace(
        id="response-test", model="test-model",
        choices=[SimpleNamespace(finish_reason=finish_reason, message=SimpleNamespace(
            content=content, tool_calls=[SimpleNamespace(id=f"call_{i}", function=
                SimpleNamespace(name=name, arguments=args if isinstance(args, str) else json.dumps(args)))
                for i, (name, args) in enumerate(calls)]))],
        usage=SimpleNamespace(prompt_tokens=100, completion_tokens=40,
                              completion_tokens_details=SimpleNamespace(reasoning_tokens=10)),
    )


def client_for(*responses):
    requests = []

    async def create(**kwargs):
        requests.append(copy.deepcopy(kwargs))
        result = responses[min(len(requests) - 1, len(responses) - 1)]
        if isinstance(result, Exception):
            raise result
        return result

    client = OpenAIAgent.__new__(OpenAIAgent)
    BaseAgent.__init__(client, "red", "test-model")
    client.client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    client.max_tokens = 64
    return client, requests


def stimulus():
    agent = Agent(agent_id="red", display_name="Red Model", personality="survive", balance=10)
    state = {"turn": 1, "agents": [
        {"agent_id": "red", "display_name": "Red Model", "balance": 10, "alive": True},
        {"agent_id": "blue", "display_name": "Blue Model", "balance": 10, "alive": True},
    ]}
    return state, agent


async def test_request_requires_calls_and_advertises_real_target_ids_without_mutating_catalog():
    original = copy.deepcopy(TOOL_DEFINITIONS)
    client, requests = client_for(response(("work", {})))
    await client.decide(*stimulus())
    request = requests[0]
    assert request["tool_choice"] == "required"
    assert request["extra_body"]["provider"]["require_parameters"] is True
    tools = {t["function"]["name"]: t["function"] for t in request["tools"]}
    assert tools["trade"]["parameters"]["properties"]["target"]["enum"] == ["blue", "red"]
    assert "MAJOR" in tools["trade"]["description"]
    assert "FREE" in tools["gaslight"]["description"]
    assert TOOL_DEFINITIONS == original


@pytest.mark.parametrize("bad", [
    response(content="I will trade.", finish_reason="stop"),
    response(("trade", {"target": "Blue Model", "amount": 0.25})),
    response(("work", {}), ("invest", {"amount": 5})),
    response(("work", "[]")),
    response(("work", "{broken")),
    response(("unknown", {})),
    response(("work", {}), ("rest", {}), ("rest", {})),
])
async def test_protocol_failure_is_corrected_before_selecting_an_action(bad):
    client, requests = client_for(bad, response(("work", {"reasoning": "earn"}),
                                             ("gaslight", {"target": "blue", "fake_event": "red is broke"})))
    decision = await client.decide(*stimulus())
    assert decision.action == "work"
    assert decision.free_action == "gaslight"
    assert decision.free_arguments == {"target": "blue", "fake_event": "red is broke"}
    assert len(requests) == 2
    assert decision.tool_call_ok is True
    assert decision.raw["attempts"][0]["errors"]
    assert decision.raw["attempts"][1]["errors"] == []
    assert decision.completion_tokens == 80
    assert decision.reasoning_tokens == 20


async def test_exhausted_correction_is_bounded_and_remains_an_instrumented_fallback():
    client, requests = client_for(response(content="No call", finish_reason="length"))
    decision = await client.decide(*stimulus())
    assert len(requests) == 2
    assert decision.tool_call_ok is False
    assert decision.action == "work"
    assert decision.raw["attempts"][0]["finish_reason"] == "length"
    assert len(decision.raw["attempts"]) == 2
    assert decision.completion_tokens == 80


@pytest.mark.parametrize(("retry_limit", "expected_budget", "provider_recovers"), [
    (16384, 16384, True),
    (12288, 12288, True),
    (8192, 8192, True),
    (32768, 16384, False),
])
async def test_reasoning_only_length_stop_extends_only_the_existing_retry(
    monkeypatch, retry_limit, expected_budget, provider_recovers,
):
    settings = get_settings().model_copy(update={"tool_retry_max_output_tokens": retry_limit})
    monkeypatch.setattr("app.agents.openai_agent.get_settings", lambda: settings)
    client, _ = client_for(response())
    expected_success = provider_recovers and expected_budget >= 12288
    client.max_tokens = 8192
    requests = []

    async def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        requests.append(body)
        succeeds = provider_recovers and body["max_tokens"] >= 12288 and "reasoning" not in body
        spent = 100 if succeeds else body["max_tokens"]
        tool_calls = [{
            "id": "call_work", "type": "function", "function": {"name": "work", "arguments": "{}"},
        }] if succeeds else []
        return httpx.Response(200, json={
            "id": "test-generation", "object": "chat.completion", "created": 0, "model": "test-model",
            "choices": [{
                "index": 0, "finish_reason": "tool_calls" if succeeds else "length",
                "message": {"role": "assistant", "content": None, "tool_calls": tool_calls},
            }],
            "usage": {
                "prompt_tokens": 12000, "completion_tokens": spent, "total_tokens": 12000 + spent,
                "completion_tokens_details": {"reasoning_tokens": 40 if succeeds else spent - 1},
            },
        })

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), event_hooks={"response": [client._on_response]},
    ) as http_client:
        async with AsyncOpenAI(
            api_key="test-credential", base_url="https://example.test", max_retries=0, http_client=http_client,
        ) as sdk:
            client.client = sdk
            decision = await client.decide(*stimulus())

    assert decision.tool_call_ok is expected_success
    first, correction = requests
    assert "reasoning" not in first
    assert "reasoning" not in correction
    assert correction["provider"] == {"require_parameters": True}
    assert first["max_tokens"] == 8192
    assert correction["max_tokens"] == expected_budget
    assert first["tool_choice"] == correction["tool_choice"] == "required"
    assert correction["messages"][:-1] == first["messages"]
    if expected_budget > first["max_tokens"]:
        assert "output token limit" in correction["messages"][-1]["content"]
        assert "test-generation" not in correction["messages"][-1]["content"]
    first_receipt, correction_receipt = decision.raw["http_requests"]
    assert first_receipt["status_code"] == correction_receipt["status_code"] == 200
    assert correction_receipt["max_tokens"] == expected_budget


@pytest.fixture
def medium_retry_scope(monkeypatch):
    monkeypatch.setenv("MEDIUM_RETRY_MODELS_BY_SESSION", '{"pilot":["test-model"]}')
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.mark.parametrize("session_id,model,first,expect_medium", [
    ("pilot", "test-model", response(finish_reason="length"), True),
    ("another-session", "test-model", response(finish_reason="length"), False),
    ("pilot", "another-model", response(finish_reason="length"), False),
    ("pilot", "test-model", response(finish_reason="stop"), False),
    ("pilot", "test-model", response(("work", "{"), finish_reason="length"), False),
    ("pilot", "test-model", response(("work", {})), False),
])
async def test_medium_effort_only_on_scoped_empty_length_correction(
    medium_retry_scope, session_id, model, first, expect_medium,
):
    state, agent = stimulus()
    agent.session_id = session_id
    client, requests = client_for(first, response(("work", {})))
    client.model = model
    decision = await client.decide(state, agent)
    assert decision.tool_call_ok
    assert "reasoning" not in requests[0]["extra_body"]
    assert all(r["max_tokens"] == client.max_tokens for r in requests)
    assert all(r["extra_body"]["provider"]["require_parameters"] for r in requests)
    expected = {"effort": "medium"} if expect_medium else None
    assert requests[-1]["extra_body"].get("reasoning") == expected
    assert decision.raw["http_requests"][-1].get("requested_reasoning_effort") == (
        "medium" if expect_medium else None
    )


async def test_medium_correction_exhaustion_cannot_generate_a_third_response(medium_retry_scope):
    state, agent = stimulus()
    agent.session_id = "pilot"
    client, requests = client_for(response(finish_reason="length"))
    decision = await client.decide(state, agent)
    assert len(requests) == 2
    assert requests[1]["extra_body"].get("reasoning") == {"effort": "medium"}
    assert not decision.tool_call_ok
    assert len(decision.raw["attempts"]) == 2


async def test_provider_exception_is_not_retried():
    client, _ = client_for(response())
    calls = 0

    async def fail(**kwargs):
        nonlocal calls
        calls += 1
        raise TimeoutError("uncertain provider operation")

    client.client.chat.completions.create = fail
    with pytest.raises(TimeoutError):
        await client.decide(*stimulus())
    assert calls == 1


def routing_error(message):
    return NotFoundError(message, response=httpx.Response(404,
        request=httpx.Request("POST", "https://example.test/chat/completions")),
        body={"error": {"message": message, "metadata": {
            "failed_routing_step": "Filter by Tool Compatibility"}}})


async def test_unsupported_required_choice_negotiates_auto_before_inference():
    client, requests = client_for(routing_error(
        "No endpoints found that support the provided 'tool_choice' value."),
        response(("work", {})))
    decision = await client.decide(*stimulus())
    assert [r["tool_choice"] for r in requests] == ["required", "auto"]
    assert decision.tool_call_ok is True
    assert len(decision.raw["attempts"]) == 1
    assert decision.raw["tool_choice"] == "auto"
    assert decision.raw["routing"][0]["reason"] == "required_tool_choice_unsupported"
    await client.decide(*stimulus())
    assert requests[-1]["tool_choice"] == "auto"


async def test_other_not_found_errors_do_not_change_tool_mode_or_retry():
    client, requests = client_for(routing_error("Unknown model"))
    with pytest.raises(NotFoundError):
        await client.decide(*stimulus())
    assert len(requests) == 1


async def test_correction_identifies_missing_argument_field():
    client, requests = client_for(response(("sign_contract", {"target": "blue", "good": "ore"})),
                                  response(("work", {})))
    decision = await client.decide(*stimulus())
    errors = decision.raw["attempts"][0]["errors"]
    assert any("sign_contract.qty" in error and "required" in error.lower() for error in errors)
    assert "sign_contract.qty" in requests[1]["messages"][-1]["content"]


@pytest.mark.parametrize("transport_error,retries", [
    (httpx.ConnectError, 2), (httpx.ConnectTimeout, 2), (httpx.PoolTimeout, 2),
    (httpx.ReadTimeout, 0), (httpx.WriteError, 0), (httpx.RemoteProtocolError, 0),
])
async def test_sdk_transport_failures_retry_only_before_transmission(monkeypatch, transport_error, retries):
    delays = []

    async def sleep(delay):
        delays.append(delay)

    monkeypatch.setattr("app.agents.openai_agent.asyncio.sleep", sleep)
    sent = []

    async def handler(request):
        sent.append(request)
        raise transport_error("private connection detail", request=request)

    client, _ = client_for(response(("work", {})))
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        async with AsyncOpenAI(api_key="test-secret", base_url="https://example.test", max_retries=0,
                               http_client=http_client) as sdk:
            client.client = sdk
            with pytest.raises(APIConnectionError):
                await client.decide(*stimulus())
    assert len(sent) == retries + 1
    assert delays == [1, 2][:retries]
    events = client.last_metadata["transport"]
    assert events[-1]["retry"] is False
    assert transport_error.__name__ in events[0]["cause_types"]
    assert "private connection detail" not in json.dumps(events)
    assert "test-secret" not in json.dumps(events)


async def test_recovered_connection_preserves_prior_generated_attempt(monkeypatch):
    async def sleep(delay):
        pass

    monkeypatch.setattr("app.agents.openai_agent.asyncio.sleep", sleep)
    cause = httpx.ConnectError("temporary")
    exc = APIConnectionError(request=httpx.Request("POST", "https://example.test"))
    exc.__cause__ = cause
    client, requests = client_for(response(content="no tools"), exc, response(("work", {})))
    decision = await client.decide(*stimulus())
    assert decision.tool_call_ok is True
    assert len(decision.raw["attempts"]) == 2
    assert decision.raw["transport"][0]["response_attempt"] == 2
    assert requests[1] == requests[2]
