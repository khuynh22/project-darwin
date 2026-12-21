import json

import pytest
from sqlalchemy import func, select

from app import main
from app.agents.base import AgentDecision
from app.models.agent import Agent
from app.models.deferred import DeferredAction
from app.models.ledger import ThoughtLog, Transaction
from app.models.session import SimSession
from tests.test_session_lifecycle import ROSTER, Worker

pytest_plugins = ["tests.test_session_lifecycle"]


@pytest.mark.parametrize("failure", ["connection", "invalid_tools"])
async def test_failed_decision_rolls_back_entire_turn_and_blocks_reentry(configured, monkeypatch, failure):
    factory, root = configured
    calls = []

    class Failing(Worker):
        async def decide(self, state, agent):
            calls.append(agent.agent_id)
            if failure == "connection":
                raise ConnectionError("sensitive provider details must not be stored")
            return AgentDecision("work", {}, tool_call_ok=False, raw={"attempts": [{"errors": ["qty missing"]}]})

    clients = {r["agent_id"]: Worker(r["agent_id"], "stub") for r in ROSTER}
    clients["red"] = Failing("red", "stub")
    monkeypatch.setattr("app.agents.factory.build_agents", lambda **kwargs: clients)
    async with factory() as db:
        green = await db.get(Agent, ("lifecycle", "green"))
        green.skip_next_turn = True
        db.add(DeferredAction(session_id="lifecycle", kind="investment", actor_id="blue",
                              amount=3, created_turn=0, maturity_turn=1, payload={}))
        await db.commit()
    before = await main.get_state("lifecycle")
    result = await main.step_turn("lifecycle")
    assert result["paused"] is True
    assert result["final_turn"] == 0
    after = await main.get_state("lifecycle")
    for prior, current in zip(before["agents"], after["agents"], strict=True):
        for key in ("balance", "inventory", "alive", "trust_score", "invested"):
            assert current[key] == prior[key]
    async with factory() as db:
        assert (await db.get(SimSession, "lifecycle")).current_turn == 0
        assert (await db.get(Agent, ("lifecycle", "green"))).skip_next_turn is True
        assert not (await db.scalar(select(DeferredAction))).resolved
        for model in (ThoughtLog, Transaction):
            assert await db.scalar(select(func.count()).select_from(model)) == 0
    assert not (root / "lifecycle" / "trace.jsonl").exists()
    failure_files = list((root / "lifecycle" / "failures").glob("*.json"))
    assert len(failure_files) == 1
    evidence = json.loads(failure_files[0].read_text())
    assert evidence["attempted_turn"] == 1
    assert evidence["decisions"]["blue"]["action"] == "work"
    assert "sensitive provider details" not in failure_files[0].read_text()
    assert (await main.step_turn("lifecycle"))["paused"] is True
    assert calls == ["red"]
    clients["red"] = Worker("red", "stub")
    await main.resume_simulation("lifecycle")
    assert (await main.step_turn("lifecycle"))["final_turn"] == 1


async def test_paused_batch_reports_only_uncommitted_turns(configured, monkeypatch):
    fail_turn_six = True

    class Failing(Worker):
        async def decide(self, state, agent):
            if fail_turn_six and state["turn"] == 6:
                return AgentDecision("work", {}, tool_call_ok=False)
            return await super().decide(state, agent)

    clients = {r["agent_id"]: Worker(r["agent_id"], "stub") for r in ROSTER}
    clients["red"] = Failing("red", "stub")
    monkeypatch.setattr("app.agents.factory.build_agents", lambda **kwargs: clients)

    paused = await main.run_many("lifecycle", turns=10)
    assert paused["final_turn"] == 5
    assert paused["remaining_turns"] == 5

    blocked = await main.run_many("lifecycle", turns=3)
    assert blocked["final_turn"] == 5
    assert blocked["remaining_turns"] == 3

    fail_turn_six = False
    await main.resume_simulation("lifecycle")
    completed = await main.run_many("lifecycle", turns=paused["remaining_turns"])
    assert completed["final_turn"] == 10


async def test_removing_the_last_failed_agent_allows_an_explicit_step(configured, monkeypatch):
    class Failing(Worker):
        async def decide(self, state, agent):
            return AgentDecision("work", {}, tool_call_ok=False)

    clients = {"red": Failing("red", "stub"), "blue": Failing("blue", "stub"),
               "green": Worker("green", "stub")}
    monkeypatch.setattr("app.agents.factory.build_agents", lambda **kwargs: clients)

    assert (await main.step_turn("lifecycle"))["paused"] is True
    await main.remove_agent("lifecycle", "red")
    blocked = await main.step_turn("lifecycle")
    assert blocked["paused"] is True
    assert blocked["final_turn"] == 0

    await main.remove_agent("lifecycle", "blue")
    assert (await main.get_state("lifecycle"))["turn"] == 0
    assert (await main.step_turn("lifecycle"))["final_turn"] == 1
    assert blocked["agent_id"] == "blue"
    assert blocked["reason"] == "InvalidToolCalls"


@pytest.mark.parametrize("fail", [False, True])
async def test_web_driver_closes_all_agent_clients_on_success_and_failure(configured, monkeypatch, fail):
    closed = []

    class ClosingWorker(Worker):
        async def decide(self, state, agent):
            if fail and self.agent_id == "red":
                raise ConnectionError("disconnected")
            return await super().decide(state, agent)

        async def aclose(self):
            closed.append(self.agent_id)

    clients = {r["agent_id"]: ClosingWorker(r["agent_id"], "stub") for r in ROSTER}
    monkeypatch.setattr("app.agents.factory.build_agents", lambda **kwargs: clients)
    result = await main.step_turn("lifecycle")
    assert result["final_turn"] == (0 if fail else 1)
    assert sorted(closed) == sorted(clients)
