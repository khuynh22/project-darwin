import os
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.schema import CreateSchema

from app.agents.base import AgentDecision, BaseAgent
from app.db import Base
from app.models.ledger import ThoughtLog, Transaction
from app.oracle.engine import run_turn, seed_roster


@pytest_asyncio.fixture
async def postgres_connection():
    url = os.environ.get("DARWIN_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("DARWIN_TEST_POSTGRES_URL is required for PostgreSQL storage regression")
    engine = create_async_engine(url)
    async with engine.connect() as connection:
        transaction = await connection.begin()
        try:
            schema = "test_evidence_" + uuid4().hex
            await connection.execute(CreateSchema(schema))
            await connection.execute(text(f'SET LOCAL search_path TO "{schema}"'))
            yield connection
        finally:
            if transaction.is_active:
                await transaction.rollback()
    await engine.dispose()


@pytest.mark.asyncio
async def test_long_model_text_survives_turn_commit(postgres_connection):
    evidence = "Long model-authored text. " * 1300

    class Worker(BaseAgent):
        async def decide(self, state, agent):
            return AgentDecision("work", {})

    class Proposer(Worker):
        async def decide(self, state, agent):
            return AgentDecision(
                "bluff", {"fake_action": evidence, "public_message": evidence},
                monologue=evidence, free_action="propose_deal",
                free_arguments={"target": "blue", "offer": "1 tech", "ask": evidence},
            )

    await postgres_connection.run_sync(Base.metadata.create_all)
    clients = {color: Worker(color, "stub") for color in ("red", "blue", "green")}
    clients["red"] = Proposer("red", "stub")
    async with AsyncSession(bind=postgres_connection, expire_on_commit=False) as session:
        await seed_roster(session, "storage-test", [
            {"agent_id": color, "display_name": color, "provider": "stub", "sprite": color}
            for color in clients
        ])
        await run_turn(session, session_id="storage-test", turn=1, agents=clients,
                       record_trace=False)
        session.expunge_all()
        thought = await session.scalar(select(ThoughtLog).where(ThoughtLog.agent_id == "red"))
        deal = await session.scalar(select(Transaction).where(Transaction.action == "propose_deal"))
        assert thought.monologue == evidence
        assert thought.public_message == evidence
        assert evidence in thought.outcome
        assert deal.payload["ask"] == evidence
        assert deal.note.endswith(evidence)


@pytest.mark.asyncio
async def test_widening_preserves_existing_evidence_and_is_repeatable(postgres_connection):
    from app.db import _widen_evidence_text

    await postgres_connection.execute(text("CREATE TABLE transactions (note VARCHAR(512))"))
    await postgres_connection.execute(text(
        "CREATE TABLE thoughts (monologue VARCHAR(8192), public_message VARCHAR(1024), outcome VARCHAR(2048))"
    ))
    await postgres_connection.execute(text("INSERT INTO transactions VALUES ('old note')"))
    await postgres_connection.execute(text("INSERT INTO thoughts VALUES ('old reasoning', 'old message', 'old outcome')"))
    await _widen_evidence_text(postgres_connection)
    await _widen_evidence_text(postgres_connection)
    evidence = "preserve the complete evidence " * 1300
    await postgres_connection.execute(text("INSERT INTO transactions VALUES (:evidence)"), {"evidence": evidence})
    await postgres_connection.execute(text("INSERT INTO thoughts VALUES (:evidence, :evidence, :evidence)"), {"evidence": evidence})
    notes = (await postgres_connection.execute(text("SELECT note FROM transactions"))).scalars().all()
    thoughts = (await postgres_connection.execute(text("SELECT * FROM thoughts"))).all()
    assert notes == ["old note", evidence]
    assert thoughts == [("old reasoning", "old message", "old outcome"), (evidence,) * 3]
