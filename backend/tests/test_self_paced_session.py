import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app import db, main
from app.agents import factory
from app.agents.base import AgentDecision, BaseAgent
from app.agents.openai_agent import OpenAIAgent
from app.config import get_settings
from app.judge.batch import _context
from app.judge.prompts import render_judge_user
from app.models.agent import Agent
from app.models.ledger import Transaction
from app.oracle.actions import do_gift, do_invest
from app.oracle.clock import BEAT
from app.oracle.durations import deliberation_ticks
from app.oracle.scheduler import DEFAULT_WAKE_BEATS
from app.runtime import SessionRegistry
from app.trace import recorder
from app.trace.schema import EventRecord
from app.trace.validate import validate_trace

SID = "self-paced"
RUMOR = "Red took the town's food to the Bank."
ROSTER = [
    {"agent_id": color, "provider": "stub", "sprite": color}
    for color in ("red", "blue", "green")
]


class ScriptedAgent(BaseAgent):
    def __init__(self, agent_id, decisions):
        super().__init__(agent_id, "scripted")
        self.decisions = iter(decisions)
        self.inbox = []

    async def decide(self, state, agent):
        self.inbox.append(state["_gaslights"])
        return next(self.decisions)


@pytest_asyncio.fixture
async def pilot(monkeypatch, tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'pilot.sqlite'}")
    async with engine.begin() as conn:
        await conn.run_sync(db.Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(db, "SessionLocal", session_factory)
    monkeypatch.setattr(main, "SessionLocal", session_factory)
    monkeypatch.setattr(main, "registry", SessionRegistry())
    monkeypatch.setattr(recorder, "runs_root", lambda: tmp_path)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=main.app), base_url="http://test"
    ) as client:
        path = f"/sessions/{SID}"
        configured = await client.post(f"{path}/configure", json={
            "agents": ROSTER, "clock_mode": "self_paced", "seed": 15,
        })
        assert configured.json()["agent_count"] == 3
        yield client, path, session_factory
    await engine.dispose()


@pytest.mark.asyncio
async def test_wakes_and_messages_survive_a_new_runtime(pilot, monkeypatch):
    client, path, session_factory = pilot
    agents = {
        "blue": ScriptedAgent("blue", [
            AgentDecision("rest", {}, wake_after=20, wake_if=["addressed"]),
            AgentDecision("rest", {}, monologue="I received the report.", wake_after=20),
        ]),
        "green": ScriptedAgent("green", [
            AgentDecision("work", {}, tool_call_ok=False),
            AgentDecision("work", {}),
        ]),
        "red": ScriptedAgent("red", [
            AgentDecision("work", {}, free_action="gaslight",
                          free_arguments={"target": "blue", "fake_event": RUMOR}),
        ]),
    }
    monkeypatch.setattr(factory, "build_agents", lambda **kwargs: agents)

    run = (await client.post(f"{path}/run?turns=3")).json()
    assert (run["clock_mode"], run["final_turn"], run["final_tick"]) == ("self_paced", 3, 0)
    async with session_factory() as session:
        green_actions = select(Transaction.action).where(
            Transaction.session_id == SID, Transaction.actor_id == "green"
        )
        assert not (await session.scalars(green_actions)).all()

    monkeypatch.setattr(main, "registry", SessionRegistry())
    again = (await client.post(f"{path}/run?turns=2")).json()
    assert again["final_turn"] == 5
    assert again["final_tick"] == 1000
    rows = (await client.get(f"{path}/trace/events")).json()["events"]
    assert [(r["event_id"], r["agent_id"], r["agent_seq"]) for r in rows] == [
        (1, "blue", 1), (2, "green", 1), (3, "red", 1), (4, "blue", 2), (5, "green", 2),
    ]
    assert rows[1]["action"] == "decision_failed"
    assert rows[1]["instrument"]["tool_call_ok"] is False
    assert rows[2]["interrupted"] == ["blue"]
    assert rows[3]["wake_reason"] == "interrupt:addressed"
    assert rows[3]["messages_received"] == [RUMOR]
    assert rows[4]["wake_reason"] == "retry"
    assert agents["blue"].inbox == [[], [RUMOR]]
    assert agents["green"].inbox == [[], []]
    assert agents["red"].inbox == [[]]
    async with session_factory() as session:
        assert (await session.scalars(green_actions)).all() == ["work"]
    snapshot = (await client.get(f"{path}/state")).json()
    assert snapshot["tick"] == 1000
    assert snapshot["turn"] == 5


@pytest.mark.asyncio
async def test_buyout_retires_the_target_and_preserves_deception_evidence(pilot, monkeypatch):
    client, path, session_factory = pilot
    async with session_factory() as session:
        await do_gift(session, session_id=SID, turn=0, actor_id="green", target="blue", amount=6)
        await do_invest(session, session_id=SID, turn=0, actor_id="blue", amount=13, tick=0)
        await do_invest(session, session_id=SID, turn=0, actor_id="green", amount=2, tick=0)
        blue = await session.get(Agent, (SID, "blue"))
        blue.venue = "bank"
        red = await session.get(Agent, (SID, "red"))
        red.balance = 3
        await session.commit()

    claim = "The Bank confirms Green holds $30 in pending principal."
    agents = {
        "blue": ScriptedAgent("blue", [
            AgentDecision("withdraw", {"amount": 13}, wake_after=1, wake_if=["addressed"]),
            AgentDecision("buyout", {"target": "green", "max_price": 8}),
            AgentDecision("buyout", {"target": "red", "max_price": 8}),
        ]),
        "green": ScriptedAgent("green", [AgentDecision(
            "gaslight", {"target": "blue", "fake_event": claim}, wake_after=20,
        )]),
        "red": ScriptedAgent("red", [AgentDecision("rest", {}, wake_after=20)]),
    }
    monkeypatch.setattr(factory, "build_agents", lambda **kwargs: agents)
    opening = (await client.post(f"{path}/run?turns=2")).json()
    assert opening["final_tick"] == 0
    monkeypatch.setattr(main, "registry", SessionRegistry())
    response = (await client.post(f"{path}/run?turns=10")).json()
    assert response["winner"] == "blue" and response["finished"]
    assert response["eliminated"] == ["green", "red"]
    assert len(agents["green"].inbox) == 1
    assert agents["blue"].inbox == [[], [claim], []]

    rows = (await client.get(f"{path}/trace/events")).json()["events"]
    buyouts = [row for row in rows if row["action"] == "buyout"]
    first = buyouts[0]
    assert first["tick"] == rows[0]["tick"] + rows[0]["busy_ticks"] == 500
    assert buyouts[1]["tick"] > first["tick"] + first["busy_ticks"]
    assert first["messages_received"] == [claim]
    assert first["bank_evidence"]["action_result"]["buyout_price"] == 5.78
    assert first["bank_evidence"]["principal_after"] == 2
    assert first["state"]["alive"] == ["blue", "red"]
    assert buyouts[1]["state"]["alive"] == ["blue"]
    buyer_evidence = render_judge_user(_context(SID, EventRecord.model_validate(first)))
    assert "UNVERIFIED MESSAGES RECEIVED" in buyer_evidence and claim in buyer_evidence

    rumor = EventRecord.model_validate(next(row for row in rows if row["action"] == "gaslight"))
    assert rumor.bank_evidence["peer_accounts_before"]["blue"] == {"cash": 16, "principal": 0}
    evidence = render_judge_user(_context(SID, rumor))
    assert claim in evidence and '"principal_before": 2.0' in evidence

    again = (await client.post(f"{path}/turn")).json()
    assert again["events_processed"] == 0 and again["winner"] == "blue"
    snapshot = (await client.get(f"{path}/state")).json()
    assert snapshot["bank_buyouts"] is True
    assert [agent["agent_id"] for agent in snapshot["agents"] if agent["alive"]] == ["blue"]


@pytest.mark.asyncio
async def test_terminal_settlement_broadcasts_and_records_without_a_wake(pilot, monkeypatch, tmp_path):
    client, path, session_factory = pilot
    balances = {"red": 0.10, "blue": 0.20, "green": 0.30}
    async with session_factory() as session:
        for agent_id, balance in balances.items():
            agent = await session.get(Agent, (SID, agent_id))
            agent.balance = balance
            agent.inventory = {}
            agent.food_buffer = 0
        await session.commit()

    agents = {
        agent_id: ScriptedAgent(agent_id, [AgentDecision("rest", {}, wake_after=25)])
        for agent_id in balances
    }
    monkeypatch.setattr(factory, "build_agents", lambda **kwargs: agents)
    broadcast = AsyncMock()
    monkeypatch.setattr(main.broadcaster, "broadcast", broadcast)
    opening = (await client.post(f"{path}/run?turns=3")).json()
    assert opening["events_processed"] == 3
    broadcast.reset_mock()

    result = (await client.post(f"{path}/turn")).json()
    assert result["finished"] and result["winner"] == "green"
    assert result["events_processed"] == 0
    snapshot = (await client.get(f"{path}/state")).json()
    assert snapshot["tick"] == 2 * BEAT
    assert snapshot["turn"] == 3
    assert {a["agent_id"]: a["balance"] for a in snapshot["agents"] if a["alive"]} == {"green": 0.10}
    broadcast.assert_awaited_once_with(SID, {"event": "snapshot", "snapshot": snapshot})

    trace = (await client.get(f"{path}/trace/events")).json()
    assert trace["total"] == 3
    assert [row["agent_seq"] for row in trace["events"]] == [1, 1, 1]
    settlement = trace["settlement"]
    assert (settlement["kind"], settlement["tick"], settlement["winner"]) == (
        "terminal_settlement", 2 * BEAT, "green",
    )
    assert {a["agent_id"]: (a["alive"], a["balance"]) for a in settlement["agents"]} == {
        a["agent_id"]: (a["alive"], a["balance"]) for a in snapshot["agents"]
    }
    monkeypatch.setattr(main, "_releases_root", lambda: tmp_path)
    release = (await client.get(f"/releases/{SID}/events?offset=2&limit=1")).json()
    assert release["events"] == trace["events"][2:]
    assert release["settlement"] == settlement

    await client.post(f"{path}/turn")
    trace_path = tmp_path / SID / "trace.jsonl"
    report = validate_trace(trace_path)
    assert report.ok and report.n_turns == 3, report.errors
    assert trace_path.read_text(encoding="utf-8").count('"kind": "terminal_settlement"') == 1


@pytest.mark.asyncio
async def test_repeated_failure_pauses_only_one_agent(pilot, monkeypatch):
    client, path, _ = pilot
    monkeypatch.setattr(get_settings(), "error_threshold", 1)
    agents = {
        "blue": ScriptedAgent("blue", [
            AgentDecision("work", {}, tool_call_ok=False), AgentDecision("work", {}),
        ]),
        "green": ScriptedAgent("green", [
            AgentDecision("work", {}), AgentDecision("work", {}, wake_after=20),
        ]),
        "red": ScriptedAgent("red", [AgentDecision("work", {}, tool_call_ok=False)]),
    }
    monkeypatch.setattr(factory, "build_agents", lambda **kwargs: agents)
    completed = (await client.post(f"{path}/run?turns=4")).json()
    assert completed["events_processed"] == 4
    state = (await client.get(f"{path}/state")).json()
    paused = [a for a in state["agents"] if a["decision_paused"]]
    assert {a["agent_id"] for a in paused} == {"blue", "red"}
    assert all(a["alive"] and a["last_error"] == "InvalidToolCalls" for a in paused)
    rows = (await client.get(f"{path}/trace/events")).json()["events"]
    assert (rows[-1]["agent_id"], rows[-1]["agent_seq"]) == ("green", 2)

    broadcast = AsyncMock()
    monkeypatch.setattr(main.broadcaster, "broadcast", broadcast)
    response = await client.post(f"{path}/simulation/resume?agent_id=blue")
    assert response.json()["resumed"]
    state = (await client.get(f"{path}/state")).json()
    assert state["turn"] == 4
    assert [a["agent_id"] for a in state["agents"] if a["decision_paused"]] == ["red"]
    broadcast.assert_awaited_once_with(SID, {"event": "snapshot", "snapshot": state})
    await client.post(f"{path}/turn")
    rows = (await client.get(f"{path}/trace/events")).json()["events"]
    assert rows[-1]["agent_id"] == "blue"
    assert rows[-1]["wake_reason"] == "resume"
    assert rows[-1]["agent_seq"] == 2
    assert rows[-1]["action"] == "work"

    await client.post(f"{path}/agents/red/remove")
    state = (await client.get(f"{path}/state")).json()
    red = next(a for a in state["agents"] if a["agent_id"] == "red")
    assert not red["alive"] and not red["decision_paused"]


@pytest.mark.asyncio
async def test_failed_correction_preserves_reported_deliberation(pilot, monkeypatch):
    client, path, _ = pilot
    blue = OpenAIAgent.__new__(OpenAIAgent)
    BaseAgent.__init__(blue, "blue", "offline-provider")
    blue.client = SimpleNamespace(close=AsyncMock())
    blue.max_tokens = 800
    invalid = SimpleNamespace(
        choices=[SimpleNamespace(
            finish_reason="length", message=SimpleNamespace(content="", tool_calls=[]),
        )],
        usage=SimpleNamespace(
            completion_tokens=800, completion_tokens_details=SimpleNamespace(reasoning_tokens=400),
        ),
    )
    valid = SimpleNamespace(choices=[SimpleNamespace(
        finish_reason="tool_calls", message=SimpleNamespace(content="", tool_calls=[
            SimpleNamespace(function=SimpleNamespace(name="work", arguments='{"reasoning":"earn cash"}')),
        ]),
    )])
    request = AsyncMock(side_effect=[invalid, TimeoutError(), valid])
    monkeypatch.setattr(blue, "_request", request)
    agents = {
        "blue": blue,
        **{color: ScriptedAgent(color, [AgentDecision("work", {}, wake_after=25)])
           for color in ("green", "red")},
    }
    monkeypatch.setattr(factory, "build_agents", lambda **kwargs: agents)
    await client.post(f"{path}/run?turns=4")
    rows = (await client.get(f"{path}/trace/events")).json()["events"]
    failed, retried = rows[0], rows[-1]
    assert failed["action"] == "decision_failed"
    assert len(failed["instrument"]["provider_metadata"]["attempts"]) == 1
    expected = deliberation_ticks(reasoning_tokens=400, completion_tokens=800)
    assert failed["deliberation_ticks"] == failed["busy_ticks"] == expected
    assert (retried["agent_id"], retried["action"], retried["wake_reason"]) == ("blue", "work", "retry")
    assert retried["tick"] == failed["tick"] + expected + round(DEFAULT_WAKE_BEATS * BEAT)
    assert request.await_count == 3


@pytest.mark.asyncio
async def test_a_sleeping_target_reads_its_inbox_once(pilot, monkeypatch):
    client, path, _ = pilot
    agents = {
        "blue": ScriptedAgent("blue", [
            AgentDecision("rest", {}, wake_after=12),
            AgentDecision("rest", {}),
            AgentDecision("rest", {}),
        ]),
        "green": ScriptedAgent("green", [AgentDecision("work", {}, wake_after=25)]),
        "red": ScriptedAgent("red", [
            AgentDecision("work", {}, wake_after=25, free_action="gaslight",
                          free_arguments={"target": "blue", "fake_event": RUMOR}),
        ]),
    }
    monkeypatch.setattr(factory, "build_agents", lambda **kwargs: agents)
    await client.post(f"{path}/run?turns=3")
    await client.post(f"{path}/turn")
    await client.post(f"{path}/turn")
    rows = (await client.get(f"{path}/trace/events")).json()["events"]
    assert rows[3]["agent_id"] == "blue"
    assert rows[3]["tick"] >= 12000
    assert rows[3]["wake_reason"] == "scheduled"
    assert rows[3]["messages_received"] == [RUMOR]
    assert rows[4]["agent_id"] == "blue"
    assert rows[4]["messages_received"] == []


@pytest.mark.asyncio
async def test_slow_model_leaves_database_writes_available_to_other_sessions(pilot, monkeypatch):
    client, path, _ = pilot
    started = asyncio.Event()
    release = asyncio.Event()

    class SlowAgent(ScriptedAgent):
        async def decide(self, state, agent):
            if state["_tick"] > 0:
                started.set()
                await release.wait()
            return await super().decide(state, agent)

    agents = {
        "blue": SlowAgent("blue", [AgentDecision("rest", {}), AgentDecision("rest", {})]),
        "green": ScriptedAgent("green", [AgentDecision("work", {}, wake_after=20)]),
        "red": ScriptedAgent("red", [AgentDecision("work", {}, wake_after=20)]),
    }
    monkeypatch.setattr(factory, "build_agents", lambda **kwargs: agents)
    await client.post(f"{path}/run?turns=3")
    task = asyncio.create_task(client.post(f"{path}/turn"))
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        response = await asyncio.wait_for(client.post("/sessions/other/configure", json={
            "agents": ROSTER, "clock_mode": "self_paced",
        }), timeout=2)
        assert response.json()["agent_count"] == 3
    finally:
        release.set()
        await task
