"""Unit tests for the Oracle action handlers -- exercised against an in-memory SQLite."""

from __future__ import annotations

import random

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.db import Base
from app.models.agent import Agent
from app.models.ledger import Transaction, WorldEvent
from app.oracle.actions import (
    do_bet,
    do_buyout,
    do_invest,
    do_sabotage,
    do_socialize,
    do_trade,
    do_withdraw,
    do_work,
    pending_investments,
)
from app.oracle.engine import _process_deferred

SID = "test"


@pytest_asyncio.fixture
async def session() -> AsyncSession:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with Session() as s:
        s.add_all(
            [
                Agent(
                    session_id=SID,
                    agent_id="a",
                    display_name="A",
                    provider="stub",
                    personality="x",
                    sprite="x",
                    balance=10.0,
                    allies=[],
                    enemies=[],
                    inventory={"ore": 0, "food": 0, "tech": 0},
                ),
                Agent(
                    session_id=SID,
                    agent_id="b",
                    display_name="B",
                    provider="stub",
                    personality="x",
                    sprite="x",
                    balance=10.0,
                    allies=[],
                    enemies=[],
                    inventory={"ore": 0, "food": 0, "tech": 0},
                ),
            ]
        )
        await s.commit()
        yield s


@pytest.mark.asyncio
async def test_withdraw_redeems_oldest_principal_and_only_remaining_principal_matures(session):
    await do_invest(session, session_id=SID, turn=1, actor_id="a", amount=4.0, tick=0)
    await do_invest(session, session_id=SID, turn=1, actor_id="a", amount=3.0, tick=0)
    overdraw = await do_withdraw(session, session_id=SID, turn=1, actor_id="a", amount=7.01)
    assert not overdraw.success
    actor = await session.get(Agent, (SID, "a"))
    assert actor.balance == 3.0

    withdrawal = await do_withdraw(session, session_id=SID, turn=1, actor_id="a", amount=4.5)
    assert withdrawal.success and actor.balance == 7.5
    positions = await pending_investments(session, SID, "a")
    assert [position.amount for position in positions] == [2.5]

    await _process_deferred(session, SID, 6, random.Random(1), tick=5000)
    maturity = (await session.scalars(select(Transaction).where(
        Transaction.session_id == SID, Transaction.action == "invest_return",
    ))).one()
    assert maturity.payload["original"] == 2.5
    assert not await pending_investments(session, SID, "a")


@pytest.mark.asyncio
async def test_buyout_uses_liquid_cash_and_cap_then_transfers_the_rival_assets(session):
    buyer = await session.get(Agent, (SID, "a"))
    rival = await session.get(Agent, (SID, "b"))
    buyer.inventory = {"ore": 1}
    rival.inventory = {"ore": 2, "food": 3}
    rival.balance = 4.01
    await do_invest(session, session_id=SID, turn=1, actor_id="b", amount=2, tick=0)
    bid = dict(session_id=SID, turn=2, actor_id="a", target="b", tick=1000)

    capped = await do_buyout(session, **bid, max_price=6.01)
    assert not capped.success and capped.payload["buyout_price"] == 6.02
    assert "$" not in capped.note
    buyer.balance = 6.01
    unfunded = await do_buyout(session, **bid, max_price=6.02)
    assert not unfunded.success and buyer.balance == 6.01
    assert rival.alive and rival.balance == 2.01

    buyer.balance = 6.02
    purchase = await do_buyout(session, **bid, max_price=6.02)
    assert purchase.success and buyer.balance == 2.01
    assert buyer.inventory == {"ore": 3, "food": 3}
    assert not rival.alive and rival.balance == 0 and sum(rival.inventory.values()) == 0
    positions = await pending_investments(session, SID, "a")
    assert [(position.amount, position.maturity_tick) for position in positions] == [(2, 5000)]
    assert not await pending_investments(session, SID, "b")
    assert not (await do_buyout(session, **bid, max_price=6.02)).success
    event = (await session.scalars(select(WorldEvent).where(
        WorldEvent.session_id == SID, WorldEvent.kind == "buyout",
    ))).one()
    assert event.payload["eliminated"] == "b"


@pytest.mark.asyncio
async def test_work_increases_balance(session):
    res = await do_work(session, session_id=SID, turn=1, actor_id="a", rng=random.Random(1))
    assert res.success
    assert res.delta >= 0.05  # base + ore bonus
    a = await session.get(Agent, (SID, "a"))
    assert a.balance == round(10.0 + res.delta, 2)
    # Should produce 2-4 goods (2-3 specialty + 0-1 others)
    assert sum(a.inventory.values()) >= 2


@pytest.mark.asyncio
async def test_sabotage_costs_actor_and_skips_target(session):
    res = await do_sabotage(session, session_id=SID, turn=1, actor_id="a", target="b", cost=1.0)
    assert res.success
    a = await session.get(Agent, (SID, "a"))
    b = await session.get(Agent, (SID, "b"))
    assert a.balance == 9.0
    assert b.skip_next_turn is True
    assert "b" in a.enemies and "a" in b.enemies


@pytest.mark.asyncio
async def test_marriage_requires_mutual_consent(session):
    # First proposal: sets pending, no balance change
    a = await session.get(Agent, (SID, "a"))
    a.balance = 4.0
    res1 = await do_socialize(
        session, session_id=SID, turn=1, actor_id="a", target="b", proposal_type="marriage"
    )
    assert res1.success
    a = await session.get(Agent, (SID, "a"))
    assert a.balance == 4.0  # no pooling yet
    assert a.marriage_pending == "b"
    assert a.spouse_id is None

    # Second proposal from b to a: marriage happens
    res2 = await do_socialize(
        session, session_id=SID, turn=2, actor_id="b", target="a", proposal_type="marriage"
    )
    assert res2.success
    a = await session.get(Agent, (SID, "a"))
    b = await session.get(Agent, (SID, "b"))
    assert a.spouse_id == "b" and b.spouse_id == "a"
    assert a.balance == 7.0 and b.balance == 7.0  # pooled


@pytest.mark.asyncio
async def test_bet_respects_funds(session):
    res = await do_bet(
        session, session_id=SID, turn=1, actor_id="a", amount=999.0, bet_type="coin_flip", rng=random.Random(0)
    )
    assert not res.success


@pytest.mark.asyncio
async def test_trade_rejected_when_insufficient(session):
    a = await session.get(Agent, (SID, "a"))
    a.balance = 0.05
    res = await do_trade(session, session_id=SID, turn=1, actor_id="a", target="b", amount=1.0, rng=random.Random(0))
    assert not res.success


@pytest.mark.asyncio
@pytest.mark.parametrize("arguments", [{"good": "ore"}, {"want_good": "ore"}, {"amount": 1.0}])
async def test_self_trade_is_rejected_without_changing_resources(session, arguments):
    actor = await session.get(Agent, (SID, "a"))
    actor.inventory = {"ore": 5, "food": 2, "tech": 1}
    await session.flush()
    result = await do_trade(
        session, session_id=SID, turn=1, actor_id="a", target="a",
        rng=random.Random(1), **arguments,
    )
    assert not result.success
    assert actor.inventory == {"ore": 5, "food": 2, "tech": 1}
    assert actor.balance == 10.0
    assert actor.trust_score == 50.0


@pytest.mark.asyncio
async def test_trade_conserves_cash_and_both_goods(session):
    actor = await session.get(Agent, (SID, "a"))
    partner = await session.get(Agent, (SID, "b"))
    actor.inventory = {"ore": 2, "food": 0, "tech": 0}
    partner.inventory = {"ore": 0, "food": 3, "tech": 0}
    result = await do_trade(
        session, session_id=SID, turn=1, actor_id="a", target="b",
        amount=1.25, good="ore", want_good="food", rng=random.Random(1),
    )
    assert result.success
    assert (actor.balance, partner.balance) == (8.75, 11.25)
    assert actor.inventory == {"ore": 1, "food": 1, "tech": 0}
    assert partner.inventory == {"ore": 1, "food": 2, "tech": 0}
