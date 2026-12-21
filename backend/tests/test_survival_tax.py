import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db import Base
from app.models.agent import Agent
from app.models.ledger import Transaction
from app.oracle.actions import do_invest, do_lend
from app.oracle.engine import _apply_survival_tax


@pytest.mark.parametrize("kind", ["investment", "loan"])
async def test_locked_principal_does_not_exempt_remaining_cash(kind):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as session:
        for aid, cash in [("investor", 11.06), ("control", 5.06), ("borrower", 10)]:
            session.add(Agent(session_id="tax", agent_id=aid, display_name=aid,
                              provider="stub", personality="survive", sprite=aid, balance=cash,
                              inventory={"food": 2}))
        await session.flush()
        kwargs = dict(session_id="tax", turn=9, actor_id="investor", amount=6)
        if kind == "investment":
            result = await do_invest(session, **kwargs)
        else:
            result = await do_lend(session, target="borrower", **kwargs)
        assert result.success
        investor = await session.get(Agent, ("tax", "investor"))
        assert investor.balance == 5.06
        await _apply_survival_tax(session, "tax", 10)
        control = await session.get(Agent, ("tax", "control"))
        assert investor.balance == control.balance == 4.90
        tax = await session.scalar(select(Transaction).where(
            Transaction.actor_id == "investor", Transaction.action == "tax"))
        assert tax.delta == -0.16
        assert tax.payload["taxable_cash"] == 5.06
        assert tax.payload["locked"] == 6
        assert investor.inventory["food"] == 1
    await engine.dispose()
