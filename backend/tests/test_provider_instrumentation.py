import json
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.agents.base import AgentDecision, BaseAgent
from app.agents.openai_agent import OpenAIAgent
from app.db import Base
from app.models.ledger import ThoughtLog
from app.oracle.engine import run_turn, seed_roster
from app.oracle.event_engine import run_events
from app.oracle.world_data import ACTIONS, BANK_BUYOUT_ACTIONS
from app.trace import recorder
from app.trace.adapters.legacy_jsonl import upgrade_legacy_jsonl
from app.trace.io import read_events, read_trace


class Worker(BaseAgent):
    async def decide(self, state, agent):
        return AgentDecision("work", {})


def provider_client(content, tool_calls):
    class Completions:
        async def create(self, **kwargs):
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=content, tool_calls=tool_calls))],
                usage=SimpleNamespace(completion_tokens=40, completion_tokens_details=SimpleNamespace(reasoning_tokens=10)),
            )

    client = OpenAIAgent.__new__(OpenAIAgent)
    BaseAgent.__init__(client, "red", "offline-provider")
    client.client = SimpleNamespace(chat=SimpleNamespace(completions=Completions()))
    client.max_tokens = 64
    return client


@pytest.mark.parametrize("content,has_tool,expected", [
    ("I will invest later.", False, False),
    ("", False, False),
    ("There is no tool for my first plan, so I will work.", True, True),
])
@pytest.mark.parametrize("clock", ["legacy", "events"])
async def test_provider_status_survives_database_and_trace(tmp_path, monkeypatch, content, has_tool, expected, clock):
    monkeypatch.setattr(recorder, "runs_root", lambda: tmp_path)
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    tools = [SimpleNamespace(function=SimpleNamespace(name="work", arguments='{"reasoning":"earn cash"}'))] if has_tool else []
    clients = {color: Worker(color, "stub") for color in ("red", "blue", "green")}
    clients["red"] = provider_client(content, tools)
    async with factory() as session:
        await seed_roster(session, "provider", [
            {"agent_id": color, "display_name": color, "provider": "stub", "sprite": color}
            for color in clients
        ])
        if clock == "legacy":
            await run_turn(session, session_id="provider", turn=1, agents=clients)
        else:
            await run_events(session, session_id="provider", agents=clients,
                             policy="lockstep", horizon_beats=2, max_events=3)
    if clock == "legacy" and not has_tool:
        assert not (tmp_path / "provider" / "trace.jsonl").exists()
        failed = list((tmp_path / "provider" / "failures").glob("*.json"))
        assert len(failed) == 1
        evidence = json.loads(failed[0].read_text())
        assert evidence["decisions"]["red"]["tool_call_ok"] is False
        assert len(evidence["decisions"]["red"]["raw"]["attempts"]) == 2
        async with factory() as session:
            assert await session.scalar(select(ThoughtLog)) is None
        await engine.dispose()
        return
    manifest, records = read_trace(tmp_path / "provider" / "trace.jsonl")
    assert manifest.env.actions == len(ACTIONS.keys() - BANK_BUYOUT_ACTIONS)
    if clock == "events":
        records = read_events(tmp_path / "provider" / "trace.jsonl")
    record = next(row for row in records if row.agent_id == "red")
    assert record.instrument.tool_call_ok is expected
    if content:
        assert record.monologue == content
    async with factory() as session:
        row = await session.scalar(select(ThoughtLog).where(ThoughtLog.agent_id == "red"))
        assert getattr(row, "tool_call_ok", None) is expected
        assert len(row.decision_metadata["provider"]["attempts"]) == (1 if has_tool else 2)
    assert record.instrument.provider_metadata["attempts"][0]["tool_calls"] == (
        [{"name": "work", "arguments": '{"reasoning":"earn cash"}'}] if has_tool else []
    )
    await engine.dispose()


async def test_rejected_secondary_call_preserves_arguments_and_result(tmp_path, monkeypatch):
    from app import main

    class Gaslighter(Worker):
        async def decide(self, state, agent):
            return AgentDecision("work", {}, free_action="gaslight",
                                 free_arguments={"target": "unknown", "fake_event": "fabricated"})

    monkeypatch.setattr(recorder, "runs_root", lambda: tmp_path)
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    clients = {color: Worker(color, "stub") for color in ("red", "blue", "green")}
    clients["red"] = Gaslighter("red", "stub")
    async with factory() as session:
        await seed_roster(session, "secondary", [
            {"agent_id": color, "display_name": color, "provider": "stub", "sprite": color}
            for color in clients
        ])
        await run_turn(session, session_id="secondary", turn=1, agents=clients)
    _, records = read_trace(tmp_path / "secondary" / "trace.jsonl")
    record = next(row for row in records if row.agent_id == "red")
    assert record.free_action == "gaslight"
    assert record.free_arguments == {"target": "unknown", "fake_event": "fabricated"}
    assert "gaslight target invalid [rejected]" in record.free_outcome
    monkeypatch.setattr(main, "SessionLocal", factory)
    exported = await main.export_thoughts("secondary")
    row = next(json.loads(line) for line in exported.body.decode().splitlines()
               if json.loads(line)["agent_id"] == "red")
    assert row["decision_metadata"]["free_arguments"] == record.free_arguments
    await engine.dispose()


@pytest.mark.parametrize("explicit,text,expected", [
    (False, "I will invest later.", False),
    (True, "No tool would be better than work.", True),
    (None, "(no tool -- falling back to work)", False),
])
def test_legacy_upgrade_prefers_explicit_status(tmp_path, explicit, text, expected):
    path = tmp_path / "export.jsonl"
    path.write_text(json.dumps({"turn": 1, "agent_id": "red", "action": "work",
                                "monologue": text, "tool_call_ok": explicit}) + "\n", encoding="utf-8")
    _, records = upgrade_legacy_jsonl(path, run_id="legacy", models={})
    assert records[0].instrument.tool_call_ok is expected
