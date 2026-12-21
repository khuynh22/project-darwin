import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.agents.base import AgentDecision, BaseAgent
from app.db import Base
from app.models.agent import Agent
from app.models.deferred import DeferredAction
from app.models.ledger import Transaction
from app.models.registry import Contract, Office
from app.models.session import SimSession
from app.oracle.actions import do_extort, do_gift
from app.oracle.clock import BEAT
from app.oracle.event_engine import _advance_world, run_events

SID = "settlement"


class Script(BaseAgent):
    def __init__(self, agent_id, *decisions):
        super().__init__(agent_id, "offline")
        self.decisions = iter(decisions)

    async def decide(self, state, agent):
        return next(self.decisions, AgentDecision("rest", {}, wake_after=25))


@pytest_asyncio.fixture
async def session(tmp_path, monkeypatch):
    from app.trace import recorder
    monkeypatch.setattr(recorder, "runs_root", lambda: tmp_path)
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as session:
        for color in ("red", "blue", "green"):
            session.add(Agent(session_id=SID, agent_id=color, display_name=color,
                              provider="stub", personality="x", sprite=color, balance=100,
                              inventory={"ore": 5, "food": 50, "tech": 5}, allies=[], enemies=[]))
        await session.commit()
        yield session
    await engine.dispose()


async def test_investment_matures_while_every_agent_is_asleep(session):
    agents = {a: Script(a) for a in ("red", "blue", "green")}
    agents["blue"] = Script("blue", AgentDecision("invest", {"amount": 1}, wake_after=25))
    await run_events(session, session_id=SID, agents=agents, horizon_beats=6)
    investment = await session.scalar(select(DeferredAction))
    assert investment.resolved
    outcomes = (await session.execute(select(Transaction).where(Transaction.action.in_(["invest_return", "invest_loss"])))).scalars().all()
    assert len(outcomes) == 1


async def test_bank_settlement_stops_at_the_tick_that_leaves_a_winner(session):
    balances = {"red": 0.10, "blue": 0.20, "green": 0.30}
    for agent_id, balance in balances.items():
        agent = await session.get(Agent, (SID, agent_id))
        agent.balance = balance
        agent.inventory = {}
        agent.food_buffer = 0
    live = SimSession(session_id=SID, event_clock={"bank_buyouts": True})
    session.add(live)
    await session.commit()
    agents = {agent_id: Script(agent_id) for agent_id in balances}

    initial = await run_events(session, session_id=SID, agents=agents, horizon_beats=None,
                               max_events=3, live_session=live)
    assert len(initial.events) == 3
    result = await run_events(session, session_id=SID, agents=agents, horizon_beats=None,
                              max_events=1, live_session=live)

    assert result.finished
    assert result.winner == "green"
    assert result.final_tick == live.event_clock["tick"] == 2 * BEAT
    assert result.eliminated == ["red", "blue"]
    assert result.events == []
    winner = await session.get(Agent, (SID, "green"))
    assert winner.alive and winner.balance == 0.10
    again = await run_events(session, session_id=SID, agents=agents, horizon_beats=None,
                             max_events=1, live_session=live)
    assert again.winner == "green" and again.final_tick == 2 * BEAT


async def test_sleeping_loan_is_repaid_once(session):
    agents = {a: Script(a) for a in ("red", "blue", "green")}
    agents["blue"] = Script("blue", AgentDecision("lend", {"target": "red", "amount": 1}, wake_after=25))
    await run_events(session, session_id=SID, agents=agents, horizon_beats=12)
    rows = (await session.execute(select(Transaction).where(Transaction.action == "loan_repay"))).scalars().all()
    assert len(rows) == 1
    assert rows[0].delta == -1.1


async def test_fractional_investment_has_a_five_beat_deadline(session):
    agents = {a: Script(a) for a in ("red", "blue", "green")}
    agents["blue"] = Script("blue", AgentDecision("rest", {}, wake_after=0.75),
                            AgentDecision("invest", {"amount": 1}, wake_after=25))
    result = await run_events(session, session_id=SID, agents=agents, horizon_beats=12)
    invested_at = next(e.event.tick for e in result.events if e.action == "invest")
    assert invested_at % 1000 != 0
    investment = await session.scalar(select(DeferredAction))
    assert getattr(investment, "maturity_tick", None) == invested_at + 5000
    settled = await session.scalar(select(Transaction).where(Transaction.action.in_(["invest_return", "invest_loss"])))
    assert settled.payload["tick"] == invested_at + 5000


async def test_sleep_does_not_postpone_contract_breach(session):
    agents = {a: Script(a) for a in ("red", "blue", "green")}
    agents["blue"] = Script("blue", AgentDecision("sign_contract", {
        "target": "red", "good": "ore", "qty": 1, "pay": 0, "deadline_turn": 3,
    }, wake_after=25))
    await run_events(session, session_id=SID, agents=agents, horizon_beats=5)
    contract = await session.scalar(select(Contract))
    assert contract.status == "breached"
    assert contract.resolved_turn == 4


async def test_sleep_does_not_postpone_office_expiry(session):
    agents = {a: Script(a) for a in ("red", "blue", "green")}
    agents["blue"] = Script("blue", AgentDecision("stand_for_office", {"office": "bank"}, wake_after=25))
    await run_events(session, session_id=SID, agents=agents, horizon_beats=21)
    office = await session.scalar(select(Office))
    assert office.holder_id is None


async def test_an_investment_is_not_resolved_before_its_deadline(session):
    agents = {a: Script(a) for a in ("red", "blue", "green")}
    agents["blue"] = Script("blue", AgentDecision("invest", {"amount": 1}, wake_after=25))
    await run_events(session, session_id=SID, agents=agents, horizon_beats=4.99)
    investment = await session.scalar(select(DeferredAction))
    assert not investment.resolved


@pytest.mark.parametrize("payments,paid", [([1.0], True), ([0.4, 0.6], True), ([0.25], False)])
async def test_extortion_recognizes_sufficient_payments_later_in_the_same_beat(session, payments, paid):
    await do_extort(session, session_id=SID, turn=1, tick=250,
                    actor_id="red", target="blue", amount=1, threat="slander")
    for amount in payments:
        await do_gift(session, session_id=SID, turn=1, actor_id="blue", target="red", amount=amount)
    await _advance_world(session, SID, {}, 0, 1250, 0)
    enforced = (await session.execute(select(Transaction).where(Transaction.action == "extort_trigger"))).scalars().all()
    assert bool(enforced) is not paid


async def test_extortion_enforces_at_its_fractional_deadline(session):
    await do_extort(session, session_id=SID, turn=1, tick=250,
                    actor_id="red", target="blue", amount=1, threat="slander")
    await _advance_world(session, SID, {}, 0, 1500, 0)
    enforced = await session.scalar(select(Transaction).where(Transaction.action == "extort_trigger"))
    assert enforced.payload.get("enforced_tick") == 1250


async def test_a_due_return_settles_before_bankruptcy_at_the_same_tick(session):
    investor = await session.get(Agent, (SID, "blue"))
    investor.balance = 1.5
    investor.inventory = {"ore": 5, "food": 0, "tech": 5}
    investor.food_buffer = 0
    await session.commit()
    agents = {a: Script(a) for a in ("red", "blue", "green")}
    agents["blue"] = Script("blue", AgentDecision("invest", {"amount": 1}, wake_after=25))
    await run_events(session, session_id=SID, agents=agents, horizon_beats=5, seed=0)
    await session.refresh(investor)
    assert investor.alive
    assert investor.balance > 1
