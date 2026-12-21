import asyncio

import pytest
import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app import main
from app.agents.base import AgentDecision, BaseAgent
from app.db import Base
from app.models.registry import Contract, Office
from app.oracle.engine import run_turn
from app.runtime import SessionRegistry, SessionRuntime
from app.trace import recorder
from app.trace.io import read_trace

ROSTER = [{"agent_id": color, "provider": "stub", "sprite": color}
          for color in ("red", "blue", "green")]


class Worker(BaseAgent):
    async def decide(self, state, agent):
        return AgentDecision("work", {}, monologue="produce goods")


@pytest_asyncio.fixture
async def configured(tmp_path, monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    monkeypatch.setattr(main, "SessionLocal", factory)
    monkeypatch.setattr(main, "registry", SessionRegistry())
    monkeypatch.setattr(recorder, "runs_root", lambda: tmp_path)
    await main.configure_simulation("lifecycle", {"agents": ROSTER, "seed": 1})
    yield factory, tmp_path
    await engine.dispose()


async def test_reset_removes_registries_only_for_its_session(configured):
    factory, _ = configured
    async with factory() as session:
        for sid in ("lifecycle", "other"):
            session.add(Contract(
                session_id=sid, contract_id="k1", proposer_id="red", counterparty_id="blue",
                terms={}, created_turn=1, deadline_turn=8, status="open",
            ))
            session.add(Office(session_id=sid, office="bank", holder_id="red", since_turn=1))
        await session.commit()
    await main.reset_simulation("lifecycle")
    async with factory() as session:
        for model in (Contract, Office):
            assert await session.scalar(select(func.count()).select_from(model).where(model.session_id == "lifecycle")) == 0
            assert await session.scalar(select(func.count()).select_from(model).where(model.session_id == "other")) == 1


async def test_reconfigure_archives_trace_and_records_a_new_manifest(configured):
    factory, root = configured
    agents = {r["agent_id"]: Worker(r["agent_id"], "stub") for r in ROSTER}
    async with factory() as session:
        await run_turn(session, session_id="lifecycle", turn=1, agents=agents, seed=1)
    path = root / "lifecycle" / "trace.jsonl"
    old_contents = path.read_bytes()
    await main.configure_simulation("lifecycle", {"agents": ROSTER, "seed": 99})
    async with factory() as session:
        await run_turn(session, session_id="lifecycle", turn=1, agents=agents, seed=99)
    manifest, records = read_trace(path)
    assert manifest.env.seed == 99
    assert len(records) == 3
    assert len({(r.turn, r.agent_id) for r in records}) == 3
    archives = list(path.parent.glob("trace.*.jsonl"))
    assert len(archives) == 1
    assert archives[0].read_bytes() == old_contents


@pytest.mark.parametrize("operation", ["configure", "reset", "remove", "resume"])
async def test_lifecycle_mutations_wait_for_the_session_lock(configured, operation):
    runtime = await main.registry.get_or_load("lifecycle")
    async with runtime.lock:
        calls = {
            "configure": lambda: main.configure_simulation("lifecycle", {"agents": ROSTER}),
            "reset": lambda: main.reset_simulation("lifecycle"),
            "remove": lambda: main.remove_agent("lifecycle", "red"),
            "resume": lambda: main.resume_simulation("lifecycle"),
        }
        task = asyncio.create_task(calls[operation]())
        try:
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(asyncio.shield(task), timeout=0.1)
        finally:
            runtime.lock.release()
            try:
                await task
            finally:
                await runtime.lock.acquire()


async def test_runtime_replacement_retains_the_same_session_lock(configured):
    original = await main.registry.get_or_load("lifecycle")
    await main.configure_simulation("lifecycle", {"agents": ROSTER})
    replacement = await main.registry.get_or_load("lifecycle")
    assert replacement.lock is original.lock
    await main.reset_simulation("lifecycle")
    await main.configure_simulation("lifecycle", {"agents": ROSTER})
    assert (await main.registry.get_or_load("lifecycle")).lock is original.lock


async def test_failed_reconfigure_preserves_roster_and_trace(configured, monkeypatch):
    factory, root = configured
    agents = {r["agent_id"]: Worker(r["agent_id"], "stub") for r in ROSTER}
    async with factory() as session:
        await run_turn(session, session_id="lifecycle", turn=1, agents=agents, seed=1)
    path = root / "lifecycle" / "trace.jsonl"
    original_trace = path.read_bytes()

    async def fail_seed(*args, **kwargs):
        raise RuntimeError("seed failed")

    monkeypatch.setattr(main, "seed_roster", fail_seed)
    with pytest.raises(RuntimeError, match="seed failed"):
        await main.configure_simulation("lifecycle", {"agents": ROSTER, "seed": 99})
    snapshot = await main.get_state("lifecycle")
    assert len(snapshot["agents"]) == 3
    assert snapshot["seed"] == 1
    assert path.read_bytes() == original_trace


@pytest.mark.parametrize("replace", [True, False])
async def test_stale_runtime_load_does_not_cross_a_lifecycle_boundary(monkeypatch, replace):
    registry = SessionRegistry()
    started, released = asyncio.Event(), asyncio.Event()
    old = SessionRuntime("race", "fuzzy", [{"model": "old"}])
    new = SessionRuntime("race", "fuzzy", [{"model": "new"}])

    async def load(session_id):
        started.set()
        await released.wait()
        return old

    monkeypatch.setattr(registry, "_load_from_db", load)
    task = asyncio.create_task(registry.get_or_load("race"))
    await started.wait()
    if replace:
        registry.put(new)
    else:
        registry.forget("race")
    released.set()
    assert await task is (new if replace else None)
