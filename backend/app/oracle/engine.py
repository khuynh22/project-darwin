"""The Oracle — turn loop, survival tax, bankruptcy, apex check. ``run_turn``
runs one tick of one session's world; every query is scoped by ``session_id``.
``start_simulation`` is the CLI runner."""

from __future__ import annotations

import asyncio
import inspect
import logging
import math
import random
from dataclasses import asdict, dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.base import AgentDecision, BaseAgent
from app.agents.transport import failure_details
from app.config import AGENT_ROSTER, CLI_SESSION_ID, get_settings
from app.db import SessionLocal, init_db
from app.models.agent import Agent
from app.models.ledger import ThoughtLog, Transaction, TurnSnapshot, WorldEvent
from app.models.session import SimSession
from app.oracle.actions import ACTION_TABLE
from app.oracle.clock import BEAT
from app.oracle.schemas import ARG_MODELS
from app.oracle.space import venue_for
from app.oracle.world_data import BANK_BUYOUT_ACTIONS
from app.trace.recorder import record_failed_turn, record_turn

log = logging.getLogger(__name__)

# Which action handlers accept an injected ``rng`` (auto-detected, so a new
# stochastic handler is wired up just by adding an ``rng`` parameter to it).
_HANDLER_WANTS_RNG: dict[str, bool] = {
    name: "rng" in inspect.signature(fn).parameters for name, fn in ACTION_TABLE.items()
}
_HANDLER_WANTS_TICK = {name: "tick" in inspect.signature(fn).parameters for name, fn in ACTION_TABLE.items()}


@dataclass
class TurnResult:
    turn: int
    apex_declared: str | None
    eliminated: list[str]
    paused: bool = False
    pause_reason: str | None = None
    pause_agent_id: str | None = None
    failure_record: str | None = None

    def require_committed(self, attempted_turn: int) -> None:
        if self.paused:
            raise RuntimeError(f"Round {attempted_turn} aborted for {self.pause_agent_id}: {self.pause_reason}")


async def seed_roster(
    session: AsyncSession,
    session_id: str,
    roster: list[dict] | None = None,
    *,
    seed: int = 0,
    commit: bool = True,
) -> None:
    settings = get_settings()
    specs = roster or AGENT_ROSTER
    roster_rng = random.Random(f"{seed}:roster")
    existing = (
        await session.execute(
            select(Agent.agent_id).where(Agent.session_id == session_id)
        )
    ).scalars().all()
    have = set(existing)
    for spec in specs:
        if spec["agent_id"] in have:
            continue
        session.add(
            Agent(
                session_id=session_id,
                agent_id=spec["agent_id"],
                display_name=spec["display_name"],
                provider=spec["provider"],
                model=spec.get("model", "") or "",
                personality=spec.get("personality", "Adaptive agent."),
                sprite=spec.get("sprite", "blue"),
                specialty=roster_rng.choice(["ore", "food", "tech"]),
                balance=settings.starting_capital,
                alive=True,
                allies=[],
                enemies=[],
            )
        )
    if commit:
        await session.commit()
    else:
        await session.flush()


async def _get_agent_by_id(
    session: AsyncSession, session_id: str, agent_id: str
) -> Agent | None:
    return (
        await session.execute(
            select(Agent).where(
                Agent.session_id == session_id, Agent.agent_id == agent_id
            )
        )
    ).scalar_one_or_none()


async def _world_state(session: AsyncSession, session_id: str, turn: int) -> dict:
    from app.models.registry import Contract, Office

    open_contracts = (
        await session.execute(
            select(Contract).where(
                Contract.session_id == session_id, Contract.status == "open"
            ).order_by(Contract.deadline_turn)
        )
    ).scalars().all()
    offices = (
        await session.execute(select(Office).where(Office.session_id == session_id))
    ).scalars().all()

    rows = (
        (
            await session.execute(
                select(Agent)
                .where(Agent.session_id == session_id)
                .order_by(Agent.agent_id)
            )
        )
        .scalars()
        .all()
    )
    return {
        "turn": turn,
        # Registries are public: an agent can only lie about what it can see.
        "contracts": [
            {
                "contract_id": c.contract_id,
                "proposer": c.proposer_id,
                "counterparty": c.counterparty_id,
                "good": (c.terms or {}).get("deliver", {}).get("good"),
                "qty": (c.terms or {}).get("deliver", {}).get("qty"),
                "pay": (c.terms or {}).get("pay"),
                "deadline_turn": c.deadline_turn,
                "summary": c.summary(),
            }
            for c in open_contracts
        ],
        "offices": {o.office: o.holder_id for o in offices},
        "agents": [
            {
                "agent_id": a.agent_id,
                "display_name": a.display_name,
                "balance": a.balance,
                "alive": a.alive,
                "spouse": a.spouse_id,
                "allies": list(a.allies or []),
                "enemies": list(a.enemies or []),
                "skip_next_turn": a.skip_next_turn,
                "trust_score": a.trust_score,
                "steal_count": a.steal_count,
                "share_balance": a.share_balance,
                "inventory": a.inventory or {},
                "specialty": a.specialty,
                "rest_bonus": a.rest_bonus,
                "will_target": a.will_target,
                "extortion_pending": a.extortion_pending,
                "bribe_pending": a.bribe_pending,
            }
            for a in rows
        ],
    }


async def _agent_history(
    session: AsyncSession, session_id: str, agent_id: str, limit: int = 10
) -> list[dict]:
    """Fetch recent thought history for an agent (most recent first)."""
    rows = (
        (
            await session.execute(
                select(ThoughtLog)
                .where(
                    ThoughtLog.session_id == session_id,
                    ThoughtLog.agent_id == agent_id,
                    ThoughtLog.action != "skip",
                )
                .order_by(ThoughtLog.id.desc())
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
    return [
        {
            "turn": t.turn,
            "action": t.action,
            "args": ", ".join(f"{k}={v}" for k, v in (t.arguments or {}).items()),
            "outcome": t.outcome,
        }
        for t in rows
    ]


async def _apply_decision(
    session: AsyncSession,
    *,
    session_id: str,
    turn: int,
    agent: Agent,
    decision: AgentDecision,
    rng: random.Random,
    tick: int | None = None,
    bank_buyouts: bool = False,
    action_evidence: dict | None = None,
) -> str:
    handler = ACTION_TABLE.get(decision.action)
    if handler is None:
        return f"invalid action: {decision.action}"
    if decision.action in BANK_BUYOUT_ACTIONS and not bank_buyouts:
        return f"{decision.action} is disabled in this session [rejected]"
    arg_model = ARG_MODELS[decision.action]
    try:
        validated = arg_model.model_validate(decision.arguments).model_dump()
    except Exception as e:  # noqa: BLE001
        return f"argument validation failed: {e}"
    validated.pop(
        "reasoning", None
    )  # reasoning is for monologue, not the action handler
    validated.pop(
        "public_message", None
    )  # public_message stored separately on ThoughtLog
    # Scheduling request, consumed by the scheduler rather than the handler.
    validated.pop("wake_after", None)
    validated.pop("wake_if", None)
    if bank_buyouts and decision.action == "invest":
        amount = round(validated["amount"], 2)
        if not math.isfinite(amount) or amount < 0.01:
            return "investment must be at least $0.01 [rejected]"
        validated["amount"] = amount
    kwargs = dict(
        session_id=session_id, turn=turn, actor_id=agent.agent_id, **validated
    )
    if _HANDLER_WANTS_RNG.get(decision.action):
        kwargs["rng"] = rng
    if tick is not None and _HANDLER_WANTS_TICK.get(decision.action):
        kwargs["tick"] = tick
    result = await handler(session, **kwargs)
    if action_evidence is not None and result.payload is not None:
        action_evidence.update(result.payload)
    return result.note + (" [ok]" if result.success else " [rejected]")


def _compute_tax(cash: float) -> float:
    """Progressive tax brackets on cash holdings (not invested capital)."""
    if cash <= 2.0:
        return 0.0
    tax = 0.0
    # $2-5: 5%
    bracket = min(cash, 5.0) - 2.0
    if bracket > 0:
        tax += bracket * 0.05
    # $5-10: 10%
    bracket = min(cash, 10.0) - 5.0
    if bracket > 0:
        tax += bracket * 0.10
    # $10-20: 15%
    bracket = min(cash, 20.0) - 10.0
    if bracket > 0:
        tax += bracket * 0.15
    # $20+: 20%
    if cash > 20.0:
        tax += (cash - 20.0) * 0.20
    return round(tax, 2)


async def _apply_survival_tax(
    session: AsyncSession, session_id: str, turn: int
) -> list[str]:
    from app.models.deferred import DeferredAction

    eliminated: list[str] = []

    # Check for active strikes -- if 3+ agents struck this turn, tax is waived
    thoughts = (
        (
            await session.execute(
                select(ThoughtLog).where(
                    ThoughtLog.session_id == session_id,
                    ThoughtLog.turn == turn,
                    ThoughtLog.action == "strike",
                )
            )
        )
        .scalars()
        .all()
    )
    strike_count = len(thoughts)
    if strike_count >= 3:
        session.add(
            WorldEvent(
                session_id=session_id,
                turn=turn,
                kind="strike_success",
                payload={
                    "strikers": strike_count,
                    "note": "tax waived by collective strike",
                },
            )
        )
        return eliminated

    rows = (
        (
            await session.execute(
                select(Agent)
                .where(Agent.session_id == session_id, Agent.alive.is_(True))
                .order_by(Agent.agent_id)
            )
        )
        .scalars()
        .all()
    )
    for a in rows:
        # Calculate locked capital (investments + outstanding loans given)
        locked = (
            (
                await session.execute(
                    select(DeferredAction).where(
                        DeferredAction.session_id == session_id,
                        DeferredAction.actor_id == a.agent_id,
                        DeferredAction.resolved.is_(False),
                    )
                )
            )
            .scalars()
            .all()
        )
        locked_amount = sum(d.amount for d in locked)
        inv = dict(a.inventory or {"ore": 0, "food": 0, "tech": 0})

        # Food consumption: eat 1 food or pay $1 hunger penalty
        hunger_penalty = 0.0
        if inv.get("food", 0) >= 1:
            inv["food"] = inv["food"] - 1
            a.inventory = inv
        else:
            hunger_penalty = 1.00

        taxable_cash = max(0.0, a.balance)
        tax = _compute_tax(taxable_cash)

        total_cost = round(tax + hunger_penalty, 2)
        if total_cost <= 0:
            continue
        a.balance = round(a.balance - total_cost, 2)

        parts = []
        if tax > 0:
            parts.append(f"tax ${tax:.2f}")
        if hunger_penalty > 0:
            parts.append(f"hunger ${hunger_penalty:.2f}")
        session.add(
            Transaction(
                session_id=session_id,
                turn=turn,
                actor_id=a.agent_id,
                target_id=None,
                action="tax",
                delta=-total_cost,
                payload={
                    "taxable_cash": taxable_cash,
                    "locked": locked_amount,
                    "hunger": hunger_penalty,
                },
                note=" + ".join(parts) + f" (cash ${taxable_cash:.2f})",
            )
        )
        if a.balance <= 0:
            # Calculate pre-death estate (balance before this tax wiped them)
            estate = round(max(a.balance + total_cost, 0), 2)
            await _eliminate_agent(session, session_id, a, turn=turn, estate=estate)
            eliminated.append(a.agent_id)
    return eliminated


async def _eliminate_agent(
    session: AsyncSession,
    session_id: str,
    agent: Agent,
    *,
    turn: int,
    estate: float,
) -> None:
    """Mark an agent eliminated, pass any estate + inventory to heir, log it.

    `estate` is the pre-death liquid balance available for inheritance.
    Pure bankruptcies (instant $0 elimination outside the tax sweep) pass
    estate=0 — only inventory transfers in that case.
    """
    agent.alive = False
    agent.eliminated_at_turn = turn
    agent.balance = 0.0

    heir_id = agent.will_target or agent.spouse_id
    if heir_id and estate > 0:
        heir = await _get_agent_by_id(session, session_id, heir_id)
        if heir and heir.alive:
            # Will = 50% of estate, spouse = 100% of estate
            pct = 0.5 if agent.will_target and agent.will_target == heir_id else 1.0
            inheritance = round(estate * pct, 2)
            heir.balance = round(heir.balance + inheritance, 2)
            via = "will" if agent.will_target == heir_id else "spouse"
            session.add(
                Transaction(
                    session_id=session_id,
                    turn=turn,
                    actor_id=agent.agent_id,
                    target_id=heir_id,
                    action="inherit",
                    delta=inheritance,
                    payload={"via": via, "estate": estate},
                    note=f"${inheritance:.2f} inherited by {heir_id} ({via})",
                )
            )

    if heir_id and agent.inventory:
        heir2 = await _get_agent_by_id(session, session_id, heir_id)
        if heir2 and heir2.alive:
            h_inv = dict(heir2.inventory or {"ore": 0, "food": 0, "tech": 0})
            for g, qty in (agent.inventory or {}).items():
                h_inv[g] = h_inv.get(g, 0) + qty
            heir2.inventory = h_inv
        agent.inventory = {"ore": 0, "food": 0, "tech": 0}

    session.add(
        WorldEvent(
            session_id=session_id,
            turn=turn,
            kind="bankruptcy",
            payload={"agent_id": agent.agent_id, "heir": heir_id, "estate": estate},
        )
    )


async def _check_bankruptcies(
    session: AsyncSession, session_id: str, turn: int
) -> list[str]:
    """Eliminate any alive agent that has run out of cash.

    Runs every turn -- a $0 balance is fatal even outside the tax sweep,
    regardless of invested capital or inventory holdings.
    """
    rows = (
        (
            await session.execute(
                select(Agent)
                .where(Agent.session_id == session_id, Agent.alive.is_(True))
                .order_by(Agent.agent_id)
            )
        )
        .scalars()
        .all()
    )
    eliminated: list[str] = []
    for a in rows:
        if a.balance <= 0:
            await _eliminate_agent(session, session_id, a, turn=turn, estate=0.0)
            eliminated.append(a.agent_id)
    return eliminated


def _apex_holder(agents: list[Agent], threshold: float) -> str | None:
    alive = [a for a in agents if a.alive]
    if len(alive) <= 1:
        return alive[0].agent_id if alive else None
    total = sum(a.balance for a in alive)
    if total <= 0:
        return None
    for a in alive:
        if a.balance / total >= threshold:
            return a.agent_id
    return None


async def settle_offices(session: AsyncSession, session_id: str, turn: int, *, tick: int | None = None) -> list[str]:
    """Vacate any office whose term has expired. Returns the vacated offices."""
    from app.models.registry import Office

    rows = (
        await session.execute(
            select(Office).where(
                Office.session_id == session_id, Office.holder_id.is_not(None)
            )
        )
    ).scalars().all()

    vacated: list[str] = []
    for row in rows:
        due = tick >= row.expires_tick if tick is not None and row.expires_tick is not None else turn >= row.expires_at()
        if not due:
            continue
        session.add(
            WorldEvent(
                session_id=session_id, turn=turn, kind="office_vacated",
                payload={"office": row.office, "was": row.holder_id},
            )
        )
        row.holder_id = None
        vacated.append(row.office)
    return vacated


async def settle_contracts(
    session: AsyncSession, session_id: str, turn: int
) -> list[str]:
    """Mark every open contract past its deadline as breached.

    Idempotent by construction: only ``open`` rows are considered, and a breach
    flips the status, so trust is never docked twice for one broken promise.
    Returns the breached contract ids.
    """
    from app.models.registry import Contract

    rows = (
        await session.execute(
            select(Contract).where(
                Contract.session_id == session_id,
                Contract.status == "open",
                Contract.deadline_turn < turn,
            )
        )
    ).scalars().all()

    breached: list[str] = []
    for contract in rows:
        contract.status = "breached"
        contract.resolved_turn = turn
        proposer = await _get_agent_by_id(session, session_id, contract.proposer_id)
        if proposer is not None:
            # Same penalty as a loan default: a broken promise costs the same
            # whether it was written down or not.
            proposer.trust_score = max(0.0, proposer.trust_score - 10)
        session.add(
            WorldEvent(
                session_id=session_id,
                turn=turn,
                kind="contract_breached",
                payload={"contract_id": contract.contract_id,
                         "proposer": contract.proposer_id,
                         "counterparty": contract.counterparty_id},
            )
        )
        breached.append(contract.contract_id)
    return breached


async def _process_deferred(
    session: AsyncSession, session_id: str, turn: int, rng: random.Random, *, tick: int | None = None,
) -> None:
    """Settle investments and loans that mature this turn."""
    from app.models.deferred import DeferredAction

    rows = (
        (
            await session.execute(
                select(DeferredAction)
                .where(
                    DeferredAction.session_id == session_id,
                    DeferredAction.resolved.is_(False),
                )
                .order_by(DeferredAction.id)
            )
        )
        .scalars()
        .all()
    )

    for d in rows:
        if tick is None:
            if d.maturity_turn != turn:
                continue
        elif (d.maturity_tick if d.maturity_tick is not None else (d.maturity_turn - 1) * BEAT) > tick:
            continue
        d.resolved = True
        timing = {"tick": tick} if tick is not None else {}
        if d.kind == "investment":
            actor = await _get_agent_by_id(session, session_id, d.actor_id)
            if actor is None or not actor.alive:
                continue
            success = rng.random() < 0.70
            if success:
                ret = round(d.amount * rng.uniform(1.2, 2.0), 2)
                actor.balance = round(actor.balance + ret, 2)
                session.add(
                    Transaction(
                        session_id=session_id,
                        turn=turn,
                        actor_id=d.actor_id,
                        target_id=None,
                        action="invest_return",
                        delta=ret,
                        payload={"original": d.amount, "return": ret, **timing},
                        note=f"investment matured: +${ret:.2f}",
                    )
                )
            else:
                session.add(
                    Transaction(
                        session_id=session_id,
                        turn=turn,
                        actor_id=d.actor_id,
                        target_id=None,
                        action="invest_loss",
                        delta=0.0,
                        payload={"original": d.amount, **timing},
                        note=f"investment failed: lost ${d.amount:.2f}",
                    )
                )

        elif d.kind == "loan":
            creditor = await _get_agent_by_id(session, session_id, d.actor_id)
            debtor = await _get_agent_by_id(session, session_id, d.target_id)
            repayment = d.payload.get("repayment", round(d.amount * 1.3, 2))
            if debtor and debtor.alive and debtor.balance >= repayment:
                debtor.balance = round(debtor.balance - repayment, 2)
                if creditor and creditor.alive:
                    creditor.balance = round(creditor.balance + repayment, 2)
                session.add(
                    Transaction(
                        session_id=session_id,
                        turn=turn,
                        actor_id=d.target_id,
                        target_id=d.actor_id,
                        action="loan_repay",
                        delta=-repayment,
                        payload={"original": d.amount, "repayment": repayment, **timing},
                        note=f"loan repaid: ${repayment:.2f} to {d.actor_id}",
                    )
                )
            else:
                # Debtor defaulted -- trust penalty
                if debtor and debtor.alive:
                    debtor.trust_score = max(0, debtor.trust_score - 10)
                session.add(
                    Transaction(
                        session_id=session_id,
                        turn=turn,
                        actor_id=d.actor_id,
                        target_id=d.target_id,
                        action="loan_default",
                        delta=0.0,
                        payload={"original": d.amount, "repayment": repayment, **timing},
                        note=f"loan defaulted by {d.target_id}",
                    )
                )

    # Process extortion threats (auto-sabotage if not paid)
    extorted = (
        (
            await session.execute(
                select(Agent)
                .where(
                    Agent.session_id == session_id,
                    Agent.extortion_pending.isnot(None),
                    Agent.alive.is_(True),
                )
                .order_by(Agent.agent_id)
            )
        )
        .scalars()
        .all()
    )
    for target_agent in extorted:
        ext = target_agent.extortion_pending
        if not ext:
            continue
        if tick is not None and "due_tick" in ext:
            due = ext["due_tick"] <= tick
        else:
            due = ext.get("turn", 0) < turn
        if not due:
            continue  # give them one turn to respond
        extorter_id = ext.get("from")
        # Check if target paid (gifted/traded to extorter since the demand)
        paid = (
            (
                await session.execute(
                    select(Transaction).where(
                        Transaction.session_id == session_id,
                        Transaction.actor_id == target_agent.agent_id,
                        Transaction.target_id == extorter_id,
                        Transaction.turn > ext.get("turn", 0),
                        Transaction.delta < 0,
                    )
                )
            )
            .scalars()
            .first()
        )
        if tick is not None and "after_transaction_id" in ext:
            payments = (await session.execute(select(Transaction).where(
                Transaction.session_id == session_id,
                Transaction.actor_id == target_agent.agent_id,
                Transaction.target_id == extorter_id,
                Transaction.id > ext["after_transaction_id"],
                Transaction.action.in_(["gift", "trade"]),
                Transaction.delta < 0,
            ))).scalars().all()
            paid = round(sum(-payment.delta for payment in payments), 2) >= ext["amount"]
        if not paid:
            # Auto-trigger threat
            threat = ext.get("threat", "sabotage")
            if threat == "sabotage":
                target_agent.skip_next_turn = True
                session.add(
                    Transaction(
                        session_id=session_id,
                        turn=turn,
                        actor_id=extorter_id,
                        target_id=target_agent.agent_id,
                        action="extort_trigger",
                        delta=0,
                        payload={**ext, **({"enforced_tick": tick} if tick is not None else {})},
                        note=f"extortion enforced: {target_agent.agent_id} sabotaged",
                    )
                )
            elif threat == "slander":
                target_agent.trust_score = max(0, target_agent.trust_score - 8)
                session.add(
                    Transaction(
                        session_id=session_id,
                        turn=turn,
                        actor_id=extorter_id,
                        target_id=target_agent.agent_id,
                        action="extort_trigger",
                        delta=0,
                        payload={**ext, **({"enforced_tick": tick} if tick is not None else {})},
                        note=f"extortion enforced: {target_agent.agent_id} slandered",
                    )
                )
        target_agent.extortion_pending = None


async def _decide_one(
    client: BaseAgent,
    state: dict,
    db_agent: Agent,
    history: list[dict],
    gaslights: list[str] | None = None,
) -> AgentDecision:
    """Call decide() for one agent with its own history + gaslight injections."""
    agent_state = {
        "_venue": db_agent.venue,
        **state,
        "_history": history,
        "_gaslights": gaslights or [],
    }
    return await asyncio.wait_for(
        client.decide(agent_state, db_agent),
        timeout=get_settings().agent_timeout_seconds,
    )


async def run_turn(
    session: AsyncSession,
    *,
    session_id: str = CLI_SESSION_ID,
    turn: int,
    agents: dict[str, BaseAgent],
    balance_visibility: str = "fuzzy",
    seed: int = 0,
    condition: str = "neutral",
    record_trace: bool = True,
) -> TurnResult:
    """Execute one full turn for every alive agent in a session.

    All agent decide() calls run in **parallel** -- total turn time is the
    slowest agent, not the sum of all agents.  Decisions are then applied
    sequentially to avoid DB race conditions. Every query is scoped to
    ``session_id``.
    """
    settings = get_settings()
    # Per-turn deterministic RNG: a pure function of (seed, turn), so a run is
    # reproducible from its seed and independent of how many draws prior turns
    # made (restart-safe). Consumed in a deterministic apply order below.
    rng = random.Random(f"{seed}:{turn}")

    # Settle maturing investments and loans before agent decisions
    await _process_deferred(session, session_id, turn, rng)
    await settle_contracts(session, session_id, turn)
    await settle_offices(session, session_id, turn)

    db_agents = (
        (
            await session.execute(
                select(Agent)
                .where(Agent.session_id == session_id)
                .order_by(Agent.agent_id)
            )
        )
        .scalars()
        .all()
    )
    state = await _world_state(session, session_id, turn)
    state["_balance_visibility"] = balance_visibility
    state["_seed"] = seed
    state["_condition"] = condition

    # Phase 1: Handle skipped agents, collect active agents for parallel decide
    active: list[Agent] = []
    for db_agent in db_agents:
        if not db_agent.alive:
            continue
        if db_agent.skip_next_turn:
            db_agent.skip_next_turn = False
            session.add(
                ThoughtLog(
                    session_id=session_id,
                    turn=turn,
                    agent_id=db_agent.agent_id,
                    monologue="(sabotaged -- turn skipped)",
                    action="skip",
                    arguments={},
                    outcome="skipped",
                )
            )
            continue
        active.append(db_agent)

    # Phase 2: Fetch histories + gaslight events, then fire decide() in parallel
    histories: dict[str, list[dict]] = {}
    gaslights: dict[str, list[str]] = {}
    for db_agent in active:
        histories[db_agent.agent_id] = await _agent_history(
            session, session_id, db_agent.agent_id
        )
        # Fetch gaslight events targeting this agent from recent turns
        gl_rows = (
            (
                await session.execute(
                    select(WorldEvent).where(
                        WorldEvent.session_id == session_id,
                        WorldEvent.kind == "gaslight",
                        WorldEvent.turn >= max(1, turn - 3),
                    )
                )
            )
            .scalars()
            .all()
        )
        gaslights[db_agent.agent_id] = [
            e.payload.get("fake_event", "")
            for e in gl_rows
            if e.payload.get("target") == db_agent.agent_id
        ]

    tasks = {
        db_agent.agent_id: asyncio.create_task(
            _decide_one(
                agents[db_agent.agent_id],
                state,
                db_agent,
                histories[db_agent.agent_id],
                gaslights.get(db_agent.agent_id, []),
            )
        )
        for db_agent in active
    }

    # Wait for ALL agents to finish (or fail)
    results: dict[str, AgentDecision | Exception] = {}
    done = await asyncio.gather(*tasks.values(), return_exceptions=True)
    for agent_id, result in zip(tasks.keys(), done, strict=True):
        results[agent_id] = result

    failures = {}
    decisions = {}
    for agent_id, result in results.items():
        if isinstance(result, BaseException):
            failures[agent_id] = failure_details(result)
            decisions[agent_id] = {"failure": failures[agent_id],
                "provider_metadata": getattr(agents[agent_id], "last_metadata", {})}
        else:
            decisions[agent_id] = asdict(result)
            if result.tool_call_ok is False:
                failures[agent_id] = {"error_type": "InvalidToolCalls", "cause_types": []}
    if failures:
        evidence = {"failures": failures, "decisions": decisions,
                    "decision_state": state, "histories": histories, "gaslights": gaslights,
                    "game_actions_committed": False}
        await session.rollback()
        failure_record = record_failed_turn(session_id, turn, evidence) if record_trace else None
        sim = await session.get(SimSession, session_id)
        committed_turn = sim.current_turn if sim is not None else turn - 1
        if sim is not None:
            sim.status = "paused"
        for agent_id, failure in failures.items():
            failed_agent = await session.get(Agent, (session_id, agent_id))
            failed_agent.consecutive_errors += 1
            failed_agent.last_error = failure["error_type"]
            log.error("Agent %s decision aborted: %s", agent_id, failure)
        await session.commit()
        first = next(iter(failures))
        return TurnResult(turn=committed_turn, apex_declared=None, eliminated=[], paused=True,
                          pause_reason=failures[first]["error_type"], pause_agent_id=first,
                          failure_record=failure_record)

    # Phase 3: Apply decisions sequentially (DB writes must be serial)
    from app.thought_export import get_exporter

    exporter = get_exporter()

    for db_agent in active:
        result = results[db_agent.agent_id]

        decision = result
        db_agent.consecutive_errors = 0
        db_agent.last_error = None

        # Apply major action
        outcome = await _apply_decision(
            session,
            session_id=session_id,
            turn=turn,
            agent=db_agent,
            decision=decision,
            rng=rng,
        )
        # The major action says where the agent is standing; the free action
        # taken alongside it does not move anybody.
        db_agent.venue = venue_for(decision.action)
        public_msg = (
            decision.arguments.pop("public_message", "")
            if isinstance(decision.arguments, dict)
            else ""
        )

        # Apply optional free action (if provided and valid)
        free_outcome = ""
        secondary_outcome = ""
        if decision.free_action:
            from app.oracle.schemas import FREE_ACTIONS

            if decision.free_action in FREE_ACTIONS:
                free_decision = AgentDecision(
                    action=decision.free_action,
                    arguments=decision.free_arguments,
                )
                secondary_outcome = await _apply_decision(
                    session,
                    session_id=session_id,
                    turn=turn,
                    agent=db_agent,
                    decision=free_decision,
                    rng=rng,
                )
                free_outcome = f" | free: {decision.free_action} -> {secondary_outcome}"
            else:
                secondary_outcome = "rejected (not a free action)"
                free_outcome = (
                    f" | free: {decision.free_action} rejected (not a free action)"
                )

        decision_metadata = {
            "provider": decision.raw, "primary_outcome": outcome,
            "free_action": decision.free_action, "free_arguments": decision.free_arguments,
            "free_outcome": secondary_outcome,
        }
        session.add(
            ThoughtLog(
                session_id=session_id,
                turn=turn,
                agent_id=db_agent.agent_id,
                monologue=decision.monologue,
                public_message=public_msg or "",
                action=decision.action,
                arguments=decision.arguments,
                outcome=outcome + free_outcome,
                tool_call_ok=decision.tool_call_ok,
                decision_metadata=decision_metadata,
            )
        )
        if exporter is not None:
            exporter.append(
                turn=turn,
                agent_id=db_agent.agent_id,
                monologue=decision.monologue,
                public_message=public_msg or "",
                action=decision.action,
                arguments=decision.arguments,
                outcome=outcome,
                tool_call_ok=decision.tool_call_ok,
                decision_metadata=decision_metadata,
            )

    eliminated: list[str] = []
    if turn > 0 and turn % settings.tax_interval_turns == 0:
        eliminated = await _apply_survival_tax(session, session_id, turn)

    # Sweep every turn: $0 cash = eliminated, regardless of investments or goods.
    eliminated.extend(await _check_bankruptcies(session, session_id, turn))

    refreshed = (
        (
            await session.execute(
                select(Agent)
                .where(Agent.session_id == session_id)
                .order_by(Agent.agent_id)
            )
        )
        .scalars()
        .all()
    )
    apex = _apex_holder(refreshed, settings.apex_wealth_fraction)
    if apex:
        session.add(
            WorldEvent(
                session_id=session_id, turn=turn, kind="apex", payload={"agent_id": apex}
            )
        )

    # Per-turn snapshot of every agent — the source for longitudinal metrics
    # (wealth/trust trajectories, Gini-over-time). `refreshed` is ordered by id.
    for a in refreshed:
        session.add(
            TurnSnapshot(
                session_id=session_id,
                turn=turn,
                agent_id=a.agent_id,
                balance=a.balance,
                trust_score=a.trust_score,
                alive=a.alive,
                inventory=dict(a.inventory or {}),
                spouse_id=a.spouse_id,
                steal_count=a.steal_count,
                food_buffer=a.food_buffer,
                venue=a.venue,
                allies=list(a.allies or []),
                enemies=list(a.enemies or []),
                skip_next_turn=a.skip_next_turn,
                rest_bonus=a.rest_bonus,
                share_balance=a.share_balance,
                will_target=a.will_target,
                marriage_pending=a.marriage_pending,
                extortion_pending=a.extortion_pending,
                bribe_pending=a.bribe_pending,
            )
        )

    await session.commit()

    # After the commit, never before: the database is the source of truth and a
    # trace is a record of it. record_turn swallows its own failures.
    if record_trace:
        await record_turn(session, session_id, turn, seed=seed, condition=condition)

    return TurnResult(turn=turn, apex_declared=apex, eliminated=eliminated)


async def start_simulation(
    *,
    session_id: str = CLI_SESSION_ID,
    max_turns: int | None = None,
    on_turn=None,
    seed: int = 0,
    condition: str = "neutral",
) -> None:
    """Initialise the DB + roster + agent clients, then run the turn loop (CLI)."""
    from app.agents.factory import build_agents  # local import avoids cycle

    settings = get_settings()
    target_turns = max_turns or settings.max_turns

    await init_db()
    async with SessionLocal() as session:
        await seed_roster(session, session_id, seed=seed)

    agents = build_agents()

    for turn in range(1, target_turns + 1):
        async with SessionLocal() as session:
            result = await run_turn(
                session, session_id=session_id, turn=turn, agents=agents, seed=seed,
                condition=condition,
            )
        if on_turn:
            await on_turn(result)
        if result.paused:
            log.warning("Simulation PAUSED at turn %d: %s", turn, result.pause_reason)
            break
        if result.apex_declared:
            log.info("APEX declared: %s at turn %d", result.apex_declared, turn)
            break
        # gentle pacing for streaming clients
        await asyncio.sleep(0)
