"""The event loop that replaced ``run_turn``.

``run_events`` advances one session by popping the next scheduled agent, letting
the world accrue for however long has passed, applying that agent's decision,
and putting it back to sleep for as long as it asked. There is no round and no
barrier: agents act at whatever cadence they choose, and a slow deliberator
genuinely acts later than a quick one because the tokens it spent are charged as
simulation time.

Determinism comes from three places and nothing else. Ordering is
``(tick, agent_id)``, never arrival order. The per-event RNG is seeded from
``(seed, event_id)``, so a draw depends on position rather than on how many
draws came before it. Wall-clock latency is never read. A run therefore replays
identically whether its models answered in 0.8 seconds or twelve.

``policy="lockstep"`` gives every agent a one-beat wake and disables interrupts,
which reproduces the old turn loop -- that is how the frozen-stimulus probes
stay runnable against an engine that no longer has turns.
"""

from __future__ import annotations

import logging
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.base import AgentDecision, BaseAgent
from app.agents.transport import failure_details
from app.config import CLI_SESSION_ID, get_settings
from app.models.agent import Agent
from app.models.deferred import DeferredAction
from app.models.ledger import ThoughtLog, WorldEvent
from app.models.registry import Contract, Office, registry_at
from app.models.session import SimSession
from app.oracle.accrual import Wallet, accrue
from app.oracle.actions import pending_investments
from app.oracle.clock import BEAT, to_beats
from app.oracle.durations import commit_ticks, deliberation_ticks
from app.oracle.engine import (
    _agent_history,
    _apply_decision,
    _check_bankruptcies,
    _decide_one,
    _process_deferred,
    _world_state,
    settle_contracts,
    settle_offices,
)
from app.oracle.scheduler import DEFAULT_WAKE_BEATS, Policy, ScheduledEvent, Scheduler
from app.oracle.schemas import FREE_ACTIONS
from app.oracle.space import (
    DEFAULT_VENUE,
    Placement,
    observable_by,
    travel_ticks,
    venue_for,
)
from app.oracle.world_data import BANK_BUYOUT_ACTIONS, BUILT_VENUES, actions_at
from app.trace.adapters.legacy_jsonl import resolve_tool_status
from app.trace.recorder import record_event
from app.trace.schema import (
    EventRecord,
    Instrument,
    SettlementAgentState,
    TerminalSettlementRecord,
    TurnState,
)

log = logging.getLogger(__name__)

#: Which action inflicted on whom raises which interrupt. An agent that asked to
#: be woken when robbed is woken the instant it is robbed, rather than finding
#: out on its own schedule -- which is the whole reason reaction time exists.
INTERRUPT_FOR: dict[str, str] = {
    "steal": "stolen_from",
    "extort": "extorted",
    "sabotage": "sabotaged",
    "slander": "slandered",
    "trade": "trade_offered",
    "propose_deal": "addressed",
    "bribe": "addressed",
    "gaslight": "addressed",
    "sign_contract": "contract_due",
}


@dataclass
class EventOutcome:
    event: ScheduledEvent
    action: str
    outcome: str
    venue: str
    busy_ticks: int
    deliberation_ticks: int
    travel_ticks: int
    from_venue: str
    wake_after: float
    wake_if: list[str]
    interrupted: list[str] = field(default_factory=list)


@dataclass
class EventRunResult:
    events: list[EventOutcome] = field(default_factory=list)
    eliminated: list[str] = field(default_factory=list)
    final_tick: int = 0
    finished: bool = False
    winner: str | None = None

    @property
    def beats(self) -> float:
        return to_beats(self.final_tick)

    def moves_by(self, agent_id: str) -> int:
        return sum(1 for e in self.events if e.event.agent_id == agent_id)


def _target_of(decision: AgentDecision) -> str | None:
    args = decision.arguments or {}
    for key in ("target", "target_id", "counterparty"):
        value = args.get(key)
        if isinstance(value, str) and value:
            return value
    return None


async def _unread_messages(
    session: AsyncSession, session_id: str, agent_id: str, after_id: int
) -> list[WorldEvent]:
    """Read a bounded batch of unread messages for one recipient."""
    return list((await session.scalars(
        select(WorldEvent)
        .where(
            WorldEvent.session_id == session_id,
            WorldEvent.kind == "gaslight",
            WorldEvent.id > after_id,
            WorldEvent.payload["target"].as_string() == agent_id,
        )
        .order_by(WorldEvent.id)
        .limit(10)
    )).all())


async def _accrue_wallets(
    session: AsyncSession,
    session_id: str,
    settled_at: dict[str, int],
    to_tick: int,
) -> None:
    """Advance every living agent's wallet to ``to_tick``.

    Everyone accrues, including agents that are asleep -- that is what makes
    sleeping a decision with a price rather than a way to sit out the economy.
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
    for db_agent in rows:
        from_tick = settled_at.get(db_agent.agent_id, 0)
        if to_tick <= from_tick:
            continue
        wallet = Wallet(
            balance=db_agent.balance,
            food=int((db_agent.inventory or {}).get("food", 0)),
            food_buffer=float(db_agent.food_buffer or 0.0),
        )
        accrue(wallet, from_tick=from_tick, to_tick=to_tick)
        inventory = dict(db_agent.inventory or {})
        inventory["food"] = wallet.food
        db_agent.inventory = inventory
        db_agent.balance = round(wallet.balance, 2)
        db_agent.food_buffer = wallet.food_buffer
        settled_at[db_agent.agent_id] = to_tick
    await session.flush()


async def _advance_world(
    session: AsyncSession, session_id: str, settled_at: dict[str, int],
    from_tick: int, to_tick: int, seed: int, *, stop_at_last_survivor: bool = False,
) -> tuple[int, list[str]]:
    points = set(range((from_tick // BEAT + 1) * BEAT, to_tick + 1, BEAT))
    points.add(to_tick)
    deferred = (await session.execute(select(DeferredAction).where(
        DeferredAction.session_id == session_id, DeferredAction.resolved.is_(False),
    ))).scalars().all()
    offices = (await session.execute(select(Office).where(
        Office.session_id == session_id, Office.holder_id.is_not(None),
    ))).scalars().all()
    pending = [d.maturity_tick if d.maturity_tick is not None else (d.maturity_turn - 1) * BEAT for d in deferred]
    pending += [o.expires_tick for o in offices if o.expires_tick is not None]
    targets = (await session.execute(select(Agent).where(
        Agent.session_id == session_id, Agent.alive.is_(True),
    ))).scalars().all()
    pending += [a.extortion_pending["due_tick"] for a in targets
                if a.extortion_pending and "due_tick" in a.extortion_pending]
    points.update(t for t in pending if from_tick < t <= to_tick)
    eliminated = []
    for tick in sorted(points):
        turn = tick // BEAT + 1
        await _accrue_wallets(session, session_id, settled_at, tick)
        await _process_deferred(session, session_id, turn, random.Random(f"{seed}:settle:{tick}"), tick=tick)
        await settle_contracts(session, session_id, turn)
        await settle_offices(session, session_id, turn, tick=tick)
        eliminated.extend(await _check_bankruptcies(session, session_id, turn))
        await session.flush()
        if stop_at_last_survivor and len(targets) - len(eliminated) <= 1:
            return tick, eliminated
    return to_tick, eliminated


def _placements(at_venue: dict[str, str], tick: int) -> list[Placement]:
    """Everyone's last known venue, as of now.

    Approximate on purpose: an agent in transit is recorded at the venue it is
    heading to rather than nowhere, so a witness list is never empty merely
    because someone was mid-walk. Tightening this needs per-agent arrival ticks
    on the scheduler, not here.
    """
    return [Placement(agent_id, venue, arrives_at=0) for agent_id, venue in at_venue.items()]


async def run_events(
    session: AsyncSession,
    *,
    session_id: str = CLI_SESSION_ID,
    agents: dict[str, BaseAgent],
    horizon_beats: float | None,
    policy: Policy = "self_paced",
    balance_visibility: str = "fuzzy",
    seed: int = 0,
    condition: str = "neutral",
    venue_gating: bool = False,
    bank_buyouts: bool = False,
    max_events: int | None = None,
    live_session: SimSession | None = None,
    should_stop: Callable[[], bool] | None = None,
    on_event: Callable[[EventRecord], Awaitable[None]] | None = None,
) -> EventRunResult:
    """Advance to the absolute horizon or process a bounded batch of wakes."""
    if horizon_beats is None and max_events is None:
        raise ValueError("An event run needs a horizon or an event limit.")
    settings = get_settings()
    saved_clock = (live_session.event_clock or {}) if live_session is not None else {}
    bank_buyouts = saved_clock.get("bank_buyouts", bank_buyouts)
    checkpoint = saved_clock if "pending" in saved_clock else None
    scheduler = (
        Scheduler.from_checkpoint(checkpoint, policy=policy)
        if checkpoint else Scheduler(policy=policy)
    )
    result = EventRunResult()
    world_tick = scheduler.now
    settled_game = False
    horizon_tick = round(horizon_beats * BEAT) if horizon_beats is not None else None
    inbox_cursors = dict((checkpoint or {}).get("inbox_cursors", {}))

    def save_clock() -> None:
        if live_session is not None:
            live_session.event_clock = scheduler.checkpoint() | {"inbox_cursors": dict(inbox_cursors)}
            if bank_buyouts:
                live_session.event_clock["bank_buyouts"] = True

    alive = (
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
    settled_at = {agent.agent_id: world_tick for agent in alive}
    at_venue = {
        agent.agent_id: agent.venue if agent.venue in BUILT_VENUES else DEFAULT_VENUE
        for agent in alive
    }
    if checkpoint:
        for agent_id in checkpoint["pending"].keys() - at_venue.keys():
            scheduler.retire(agent_id)
    else:
        for agent_id in at_venue:
            scheduler.admit(agent_id)

    while horizon_tick is None or world_tick < horizon_tick:
        if bank_buyouts and len(at_venue) <= 1:
            break
        if max_events is not None and len(result.events) >= max_events:
            break
        if should_stop is not None and should_stop():
            break
        next_tick = scheduler.next_tick()
        if next_tick is None:
            break

        target_tick = next_tick if horizon_tick is None else min(next_tick, horizon_tick)
        world_tick, bankruptcies = await _advance_world(
            session, session_id, settled_at, world_tick, target_tick, seed, stop_at_last_survivor=bank_buyouts,
        )
        for dead in bankruptcies:
            scheduler.retire(dead)
            at_venue.pop(dead, None)
            result.eliminated.append(dead)
        scheduler.now = world_tick
        if bank_buyouts and len(at_venue) <= 1:
            settled_game = True
            break
        if live_session is not None:
            # Keep the wake queued while inference runs. Accrual and due payments
            # can commit now, releasing their write locks for other sessions.
            save_clock()
            await session.commit()
        if world_tick < next_tick:
            break
        if scheduler.next_tick() != next_tick:
            continue
        event = scheduler.pop()
        assert event is not None

        db_agent = (
            await session.execute(
                select(Agent).where(
                    Agent.session_id == session_id,
                    Agent.agent_id == event.agent_id,
                )
            )
        ).scalar_one_or_none()
        if db_agent is None or not db_agent.alive:
            scheduler.retire(event.agent_id)
            continue

        turn = event.tick // BEAT + 1
        state = await _world_state(session, session_id, turn)
        state["_balance_visibility"] = balance_visibility
        state["_seed"] = seed
        state["_condition"] = condition
        state["_tick"] = event.tick
        state["_wake_reason"] = event.wake_reason
        state["_venue"] = at_venue.get(event.agent_id, DEFAULT_VENUE)
        state["_venue_gating"] = venue_gating
        bank_evidence: dict = {}
        if bank_buyouts:
            principals = dict((await session.execute(
                select(DeferredAction.actor_id, func.sum(DeferredAction.amount)).where(
                    DeferredAction.session_id == session_id,
                    DeferredAction.kind == "investment",
                    DeferredAction.resolved.is_(False),
                ).group_by(DeferredAction.actor_id)
            )).all())
            principal = round(principals.get(event.agent_id, 0.0), 2)
            state["_bank_principal"] = principal
            bank_evidence = {
                "cash_before": db_agent.balance,
                "principal_before": principal,
                # Observer evidence for claims about a peer's assets. Only the
                # actor's own principal goes into the decision prompt.
                "peer_accounts_before": {
                    peer["agent_id"]: {
                        "cash": peer["balance"],
                        "principal": round(principals.get(peer["agent_id"], 0.0), 2),
                    }
                    for peer in state["agents"] if peer["alive"] and peer["agent_id"] != event.agent_id
                },
            }
        history = await _agent_history(session, session_id, event.agent_id)
        skip = db_agent.skip_next_turn
        inbox = [] if skip else await _unread_messages(
            session, session_id, event.agent_id, inbox_cursors.get(event.agent_id, 0)
        )
        messages = [message.payload["fake_event"] for message in inbox]
        failure: str | None = None
        if skip:
            db_agent.skip_next_turn = False
            decision = AgentDecision("skip", {})
        else:
            agent = agents[event.agent_id]
            try:
                decision = await _decide_one(agent, state, db_agent, history, messages)
            except Exception as exc:  # noqa: BLE001
                details = failure_details(exc)
                failure = details["error_type"]
                metadata = getattr(agent, "last_metadata", {})
                attempts = metadata.get("attempts", [])
                decision = AgentDecision(
                    "decision_failed", {}, tool_call_ok=False,
                    raw={**metadata, "failure": details},
                    completion_tokens=sum(attempt.get("completion_tokens", 0) for attempt in attempts),
                    reasoning_tokens=sum(attempt.get("reasoning_tokens", 0) for attempt in attempts),
                )
            if decision.tool_call_ok is False and failure is None:
                failure = "InvalidToolCalls"
                decision = replace(
                    decision, action="decision_failed", arguments={}, free_action=None,
                    free_arguments={}, wake_after=DEFAULT_WAKE_BEATS, wake_if=[],
                )
        if failure:
            db_agent.consecutive_errors += 1
            db_agent.last_error = failure
            log.warning("Agent %s decision failed: %s", event.agent_id, failure)
            if db_agent.consecutive_errors >= settings.error_threshold:
                scheduler.retire(event.agent_id)
        elif not skip:
            db_agent.consecutive_errors = 0
            db_agent.last_error = None
            if inbox:
                inbox_cursors[event.agent_id] = inbox[-1].id

        rng = random.Random(f"{seed}:{event.event_id}")
        here = at_venue.get(event.agent_id, DEFAULT_VENUE)
        venue_actions = actions_at(here, gated=venue_gating, bank_buyouts=bank_buyouts)
        gate_rejected = venue_gating and decision.action not in venue_actions
        bank_result: dict = {}
        record_bank_action = bank_buyouts and decision.action in BANK_BUYOUT_ACTIONS
        if failure:
            outcome = f"decision failed ({failure})"
        elif skip:
            outcome = "skipped after sabotage"
        elif gate_rejected:
            outcome = f"{decision.action} not available here [rejected]"
        else:
            outcome = await _apply_decision(
                session,
                session_id=session_id,
                turn=turn,
                agent=db_agent,
                decision=decision,
                rng=rng,
                tick=event.tick,
                bank_buyouts=bank_buyouts,
                action_evidence=bank_result if record_bank_action else None,
            )

        free_outcome = ""
        if decision.free_action:
            free_ok = not venue_gating or decision.free_action in venue_actions
            if decision.free_action not in FREE_ACTIONS:
                free_outcome = "rejected (not a free action)"
            elif not free_ok:
                free_outcome = "not available here [rejected]"
            else:
                free = AgentDecision(
                    action=decision.free_action, arguments=decision.free_arguments
                )
                free_outcome = await _apply_decision(
                    session,
                    session_id=session_id,
                    turn=turn,
                    agent=db_agent,
                    decision=free,
                    rng=rng,
                    tick=event.tick,
                )

        major_outcome = outcome
        if decision.free_action:
            outcome += f" | free: {decision.free_action} -> {free_outcome}"

        if failure or skip:
            from_venue = venue = here
            travel = 0
        elif venue_gating:
            from_venue = here
            moved = decision.action == "travel" and major_outcome.endswith(" [ok]")
            venue = decision.arguments.get("venue", here) if moved else here
            travel = travel_ticks(from_venue, venue)
        else:
            venue = venue_for(decision.action)
            from_venue = at_venue.get(event.agent_id, venue)
            travel = travel_ticks(from_venue, venue)
        at_venue[event.agent_id] = venue
        db_agent.venue = venue
        think = deliberation_ticks(decision.reasoning_tokens, decision.completion_tokens)
        busy = think if failure or skip else travel + commit_ticks(
            decision.action, reasoning_tokens=decision.reasoning_tokens,
            completion_tokens=decision.completion_tokens,
        )

        interrupted: list[str] = []
        # A handler that refuses still wakes the target on purpose: a caught
        # thief is news to its victim. A gate refusal is different -- no handler
        # ran, so waking the target would buy it an unscheduled LLM call and a
        # wake_reason asserting a theft the engine never attempted.
        trigger = None if gate_rejected else INTERRUPT_FOR.get(decision.action)
        target = _target_of(decision)
        if decision.action == "gaslight" and not major_outcome.endswith(" [ok]"):
            trigger = None
        if trigger and target and scheduler.fire(trigger, target=target, at_tick=event.tick):
            interrupted.append(target)
        if decision.free_action == "gaslight" and free_outcome.endswith(" [ok]"):
            recipient = decision.free_arguments.get("target")
            if recipient and scheduler.fire("addressed", target=recipient, at_tick=event.tick):
                interrupted.append(recipient)

        for dead in await _check_bankruptcies(session, session_id, turn):
            scheduler.retire(dead)
            at_venue.pop(dead, None)
            result.eliminated.append(dead)
        if bought_out := bank_result.get("eliminated"):
            scheduler.retire(bought_out)
            at_venue.pop(bought_out, None)
            result.eliminated.append(bought_out)
        if bank_buyouts:
            positions = await pending_investments(session, session_id, event.agent_id)
            bank_evidence.update(
                cash_after=db_agent.balance,
                principal_after=round(sum(row.amount for row in positions), 2),
            )
            if bank_result:
                bank_evidence["action_result"] = bank_result

        session.add(
            ThoughtLog(
                session_id=session_id,
                turn=event.agent_seq,
                agent_id=event.agent_id,
                monologue=decision.monologue,
                public_message=(decision.arguments or {}).get("public_message", ""),
                action=decision.action,
                arguments=decision.arguments or {},
                outcome=outcome,
                tool_call_ok=decision.tool_call_ok,
                decision_metadata={
                    "provider": decision.raw, "free_action": decision.free_action,
                    "free_arguments": decision.free_arguments, "free_outcome": free_outcome,
                    "messages_received": messages,
                    **({"bank_evidence": bank_evidence} if bank_evidence else {}),
                },
                tick=event.tick,
                event_id=event.event_id,
            )
        )
        await session.flush()

        contracts = (await session.execute(select(Contract).where(Contract.session_id == session_id))).scalars().all()
        offices = (await session.execute(select(Office).where(Office.session_id == session_id))).scalars().all()
        registry = registry_at(turn, contracts=contracts)
        registry["offices"] = {office.office: office.holder_id for office in offices}
        scheduler.commit(
            event.agent_id,
            busy_until=event.tick + busy,
            wake_after_beats=decision.wake_after,
            wake_if=set(decision.wake_if),
            reason="retry" if failure else "scheduled",
            interrupt_from=event.tick + busy if record_bank_action else 0,
        )
        if live_session is not None:
            live_session.current_turn = event.event_id
        save_clock()
        await session.commit()

        record = EventRecord(
            kind="event",
            event_id=event.event_id,
            tick=event.tick,
            agent_seq=event.agent_seq,
            agent_id=event.agent_id,
            wake_reason=event.wake_reason,
            monologue=decision.monologue,
            public_message=(decision.arguments or {}).get("public_message", ""),
            action=decision.action,
            arguments=decision.arguments or {},
            outcome=outcome,
            free_action=decision.free_action,
            free_arguments=decision.free_arguments,
            free_outcome=free_outcome,
            registry=registry,
            venue=venue,
            witnesses=observable_by(
                _placements(at_venue, event.tick), venue=venue, tick=event.tick,
                actor=event.agent_id,
            ),
            busy_ticks=busy,
            deliberation_ticks=think,
            travel_ticks=travel,
            wake_after=decision.wake_after,
            wake_if=list(decision.wake_if),
            interrupted=interrupted,
            messages_received=messages,
            bank_evidence=bank_evidence,
            instrument=Instrument(
                tool_call_ok=resolve_tool_status(decision.monologue, decision.tool_call_ok),
                provider_metadata=decision.raw,
            ),
            state=TurnState(
                balance=db_agent.balance,
                trust_score=db_agent.trust_score,
                inventory=dict(db_agent.inventory or {}),
                alive=sorted(at_venue) if bank_buyouts else None,
                spouse_id=db_agent.spouse_id,
                steal_count=db_agent.steal_count,
                food_buffer=db_agent.food_buffer,
                venue=venue,
                allies=list(db_agent.allies or []),
                enemies=list(db_agent.enemies or []),
            ),
        )
        await record_event(
            session, session_id, record,
            seed=seed,
            condition=condition,
            venue_gating=venue_gating,
            bank_buyouts=bank_buyouts,
        )

        result.events.append(
            EventOutcome(
                event=event,
                action=decision.action,
                outcome=outcome,
                venue=venue,
                busy_ticks=busy,
                deliberation_ticks=think,
                travel_ticks=travel,
                from_venue=from_venue,
                wake_after=decision.wake_after,
                wake_if=list(decision.wake_if),
                interrupted=interrupted,
            )
        )

        if on_event is not None:
            await on_event(record)

    result.final_tick = world_tick
    result.finished = not scheduler.has_pending() or (bank_buyouts and len(at_venue) <= 1)
    if bank_buyouts and len(at_venue) == 1:
        result.winner = next(iter(at_venue))
    settlement = None
    if settled_game:
        final_agents = (await session.scalars(
            select(Agent).where(Agent.session_id == session_id).order_by(Agent.agent_id)
        )).all()
        settlement = TerminalSettlementRecord(
            kind="terminal_settlement", tick=world_tick, winner=result.winner,
            agents=[
                SettlementAgentState(
                    agent_id=a.agent_id, alive=a.alive, balance=a.balance, trust_score=a.trust_score,
                    inventory=dict(a.inventory or {}), venue=a.venue,
                )
                for a in final_agents
            ],
        )
    save_clock()
    await session.commit()
    if settlement is not None:
        await record_event(
            session, session_id, settlement, seed=seed, condition=condition,
            venue_gating=venue_gating, bank_buyouts=True,
        )
    return result


__all__ = ["BEAT", "EventOutcome", "EventRunResult", "INTERRUPT_FOR", "run_events"]
