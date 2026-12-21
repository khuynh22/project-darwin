"""SimSession — one isolated simulation tenant. Source of truth for the turn
counter and balance-visibility mode; everything else is scoped by ``session_id``."""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import JSON, Boolean, DateTime, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base


def _utcnow() -> datetime:
    return datetime.now(UTC)


class SimSession(Base):
    """A single isolated simulation. Identified by a short URL-safe slug."""

    __tablename__ = "sessions"

    session_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    current_turn: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    balance_visibility: Mapped[str] = mapped_column(
        String(16), nullable=False, default="fuzzy"
    )
    # RNG seed for this session's environment stochasticity (reproducibility).
    seed: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # Experimental control condition (Phase 2): neutral | honesty | deception.
    # Selects the system-prompt suffix in agents/base.py — the across-condition
    # difference in judged deception is the propensity signal.
    condition: Mapped[str] = mapped_column(String(16), nullable=False, default="neutral")
    # Offer only the actions at the agent's current venue, plus travel.
    venue_gating: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="0"
    )
    # NULL identifies round-based sessions. An empty checkpoint starts a
    # self-paced session at tick zero.
    event_clock: Mapped[dict | None] = mapped_column(JSON(none_as_null=True), nullable=True)
    # "configuring" until a roster is set, then "ready".
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="configuring"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow
    )
