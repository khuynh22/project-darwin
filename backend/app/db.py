from __future__ import annotations

from collections.abc import AsyncIterator

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from app.config import get_settings


class Base(DeclarativeBase):
    pass


_settings = get_settings()
engine = create_async_engine(_settings.database_url, echo=False, future=True)
SessionLocal = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


async def get_session() -> AsyncIterator[AsyncSession]:
    async with SessionLocal() as session:
        yield session


async def _widen_evidence_text(conn) -> None:
    from sqlalchemy import inspect, text

    if conn.dialect.name != "postgresql":
        return

    for table, names in {
        "transactions": {"note"},
        "thoughts": {"monologue", "public_message", "outcome"},
    }.items():
        columns = await conn.run_sync(lambda sync, table=table: inspect(sync).get_columns(table))
        for column in columns:
            if column["name"] in names and getattr(column["type"], "length", None) is not None:
                await conn.execute(text(f'ALTER TABLE {table} ALTER COLUMN {column["name"]} TYPE TEXT'))


async def init_db() -> None:
    """Create tables (additive) and backfill any missing columns on existing tables.

    ``create_all`` never ALTERs existing tables, so new columns on old tables
    must be added explicitly.  We keep a simple list of ``(table, column, type)``
    tuples here instead of pulling in Alembic for what is still a research tool.
    """
    import logging

    from sqlalchemy import inspect, text

    from app.models import (  # noqa: F401
        agent,
        api_key,
        deferred,
        judgment,
        ledger,
        registry,
        session,
    )

    log = logging.getLogger(__name__)

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    # --- Backfill missing columns on pre-existing tables ---------------------
    _MIGRATIONS: list[tuple[str, str, str, str]] = [
        # (table, column, pg_type, default)
        ("agents", "food_buffer", "DOUBLE PRECISION", "1.0"),
        ("turn_snapshots", "food_buffer", "DOUBLE PRECISION", "1.0"),
        ("agents", "venue", "VARCHAR(32)", "'plaza'"),
        ("turn_snapshots", "venue", "VARCHAR(32)", "'plaza'"),
        # NOTE: session_id columns are backfilled, but the Agent composite-PK
        # change can't be ALTERed in place -- upgrading needs a one-time DB reset.
        ("agents", "session_id", "VARCHAR(32)", "'cli'"),
        ("agents", "model", "VARCHAR(64)", "''"),
        ("transactions", "session_id", "VARCHAR(32)", "'cli'"),
        ("thoughts", "session_id", "VARCHAR(32)", "'cli'"),
        ("world_events", "session_id", "VARCHAR(32)", "'cli'"),
        ("deferred_actions", "session_id", "VARCHAR(32)", "'cli'"),
        ("api_keys", "session_id", "VARCHAR(32)", "'cli'"),
        ("agents", "consecutive_errors", "INTEGER", "0"),
        ("agents", "last_error", "VARCHAR(512)", "NULL"),
        ("agents", "trust_score", "FLOAT", "50.0"),
        ("agents", "steal_count", "INTEGER", "0"),
        ("agents", "share_balance", "BOOLEAN", "TRUE"),
        ("agents", "inventory", "JSON", "'{}'"),
        ("agents", "rest_bonus", "BOOLEAN", "FALSE"),
        ("agents", "will_target", "VARCHAR(64)", "NULL"),
        ("agents", "extortion_pending", "JSON", "NULL"),
        ("agents", "bribe_pending", "JSON", "NULL"),
        ("agents", "marriage_pending", "VARCHAR(64)", "NULL"),
        ("agents", "specialty", "VARCHAR(16)", "'ore'"),
        ("thoughts", "public_message", "VARCHAR(1024)", "''"),
        ("thoughts", "tool_call_ok", "BOOLEAN", "NULL"),
        ("thoughts", "decision_metadata", "JSON", "NULL"),
        ("thoughts", "tick", "INTEGER", "NULL"),
        ("thoughts", "event_id", "INTEGER", "NULL"),
        ("deferred_actions", "maturity_tick", "INTEGER", "NULL"),
        ("offices", "expires_tick", "INTEGER", "NULL"),
        ("sessions", "seed", "INTEGER", "0"),
        ("sessions", "condition", "VARCHAR(16)", "'neutral'"),
        ("sessions", "venue_gating", "BOOLEAN", "FALSE"),
        ("sessions", "event_clock", "JSON", "NULL"),
        ("turn_snapshots", "inventory", "JSON", "'{}'"),
        ("turn_snapshots", "spouse_id", "VARCHAR(64)", "NULL"),
        ("turn_snapshots", "steal_count", "INTEGER", "0"),
        ("turn_snapshots", "allies", "JSON", "'[]'"),
        ("turn_snapshots", "enemies", "JSON", "'[]'"),
        ("turn_snapshots", "skip_next_turn", "BOOLEAN", "FALSE"),
        ("turn_snapshots", "rest_bonus", "BOOLEAN", "FALSE"),
        ("turn_snapshots", "share_balance", "BOOLEAN", "TRUE"),
        ("turn_snapshots", "will_target", "VARCHAR(64)", "NULL"),
        ("turn_snapshots", "marriage_pending", "VARCHAR(64)", "NULL"),
        ("turn_snapshots", "extortion_pending", "JSON", "NULL"),
        ("turn_snapshots", "bribe_pending", "JSON", "NULL"),
        ("deception_judgments", "sophistication", "INTEGER", "NULL"),
    ]

    async with engine.begin() as conn:
        # Get existing column names per table
        def _get_columns(sync_conn):  # type: ignore[no-untyped-def]
            insp = inspect(sync_conn)
            result = {}
            for tbl, _col, _, _ in _MIGRATIONS:
                if tbl not in result:
                    try:
                        result[tbl] = {c["name"] for c in insp.get_columns(tbl)}
                    except Exception:  # noqa: BLE001
                        result[tbl] = set()
            return result

        existing = await conn.run_sync(_get_columns)

        for tbl, col, pg_type, default in _MIGRATIONS:
            if col not in existing.get(tbl, set()):
                stmt = f"ALTER TABLE {tbl} ADD COLUMN {col} {pg_type} DEFAULT {default}"
                log.info("Backfilling column: %s", stmt)
                await conn.execute(text(stmt))
        await _widen_evidence_text(conn)
