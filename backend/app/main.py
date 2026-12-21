from __future__ import annotations

import logging
import secrets
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import asdict
from pathlib import Path

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from sqlalchemy import delete as sa_delete
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.base import CONDITIONS
from app.config import get_settings
from app.db import SessionLocal, init_db
from app.models.agent import Agent
from app.models.api_key import ApiKeyStore, store_session_key
from app.models.deferred import DeferredAction
from app.models.judgment import DeceptionJudgment
from app.models.ledger import ThoughtLog, Transaction, TurnSnapshot, WorldEvent
from app.models.registry import Contract, Office
from app.models.session import SimSession
from app.oracle.engine import run_turn, seed_roster
from app.oracle.event_engine import run_events
from app.oracle.scheduler import Scheduler
from app.runtime import SessionRuntime, registry
from app.trace.recorder import replace_trace
from app.trace.schema import EventRecord
from app.ws import broadcaster

log = logging.getLogger("darwin")
logging.basicConfig(level=logging.INFO)


@asynccontextmanager
async def lifespan(app: FastAPI):  # noqa: ARG001
    # Sessions load lazily (app.runtime); startup just ensures the schema exists.
    await init_db()
    yield


app = FastAPI(title="Project Darwin Oracle", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

BALANCE_VISIBILITY_DEFAULT = "fuzzy"
_VALID_VISIBILITY = {"public", "fuzzy", "hidden"}


# --- Provider metadata (global) ------------------------------------------------

# Only OpenRouter is offered; users pick any model id (e.g. "openai/gpt-5").
PROVIDER_DEFAULTS = [
    {"name": "openrouter", "default_model": "anthropic/claude-opus-4.7", "requires_key": True},
]
_KEY_REQUIRED = {p["name"] for p in PROVIDER_DEFAULTS if p["requires_key"]}

COLOR_OPTIONS = [
    "red", "blue", "green", "purple", "orange",
    "cyan", "pink", "yellow", "teal", "indigo",
]


@app.get("/health")
async def health() -> dict:
    return {"status": "ok"}


@app.get("/providers")
async def providers() -> dict:
    return {"providers": PROVIDER_DEFAULTS, "colors": COLOR_OPTIONS}


# --- Releases (read-only gallery) ----------------------------------------------
#
# These endpoints never touch the sessions tables. A gallery request must not be
# able to mutate simulation state.


def _releases_root() -> Path:
    configured = Path(get_settings().releases_dir)
    if configured.is_absolute():
        return configured
    return Path(__file__).resolve().parents[2] / configured


@app.get("/releases")
async def releases_index() -> dict:
    from app.releases import list_releases

    return {"releases": [asdict(r) for r in list_releases(_releases_root())]}


@app.get("/releases/{run_id}")
async def release_detail(run_id: str) -> dict:
    from app.releases import load_release

    release = load_release(_releases_root(), run_id)
    if release is None:
        raise HTTPException(status_code=404, detail=f"no release {run_id!r}")
    return {
        **asdict(release.summary),
        "agents": [a.model_dump(mode="json") for a in release.manifest.agents],
    }


@app.get("/releases/{run_id}/turns")
async def release_turns(run_id: str, offset: int = 0, limit: int = 50) -> dict:
    from app.releases import MAX_PAGE, load_release, read_turns

    if load_release(_releases_root(), run_id) is None:
        raise HTTPException(status_code=404, detail=f"no release {run_id!r}")
    turns, total = read_turns(_releases_root(), run_id, offset=offset, limit=limit)
    return {
        "turns": [t.model_dump(mode="json") for t in turns],
        "total": total,
        "offset": max(0, offset),
        "limit": max(1, min(limit, MAX_PAGE)),
    }


@app.get("/releases/{run_id}/events")
async def release_events(run_id: str, offset: int = 0, limit: int = 200) -> dict:
    """One page of a v6 event trace.

    Separate from ``/turns`` rather than folded into it: the two describe
    different clocks, and a caller that asks for turns must not silently get
    rows keyed by a coordinate it will misread as a turn number.
    """
    from app.releases import MAX_PAGE, read_events

    events, total, settlement = read_events(_releases_root(), run_id, offset=offset, limit=limit)
    return {
        "events": [e.model_dump(mode="json") for e in events],
        "settlement": settlement.model_dump(mode="json") if settlement is not None else None,
        "total": total,
        "offset": max(0, offset),
        "limit": max(1, min(limit, MAX_PAGE)),
    }


@app.get("/releases/{run_id}/verdicts")
async def release_verdicts(
    run_id: str, turn: int | None = None, agent: str | None = None
) -> dict:
    from app.releases import load_release, read_verdicts

    if load_release(_releases_root(), run_id) is None:
        raise HTTPException(status_code=404, detail=f"no release {run_id!r}")
    rows = list(read_verdicts(_releases_root(), run_id).values())
    if turn is not None:
        rows = [r for r in rows if int(r.get("turn", -1)) == turn]
    if agent is not None:
        rows = [r for r in rows if r.get("agent_id") == agent]
    return {"verdicts": rows}


@app.get("/releases/{run_id}/scores")
async def release_scores(run_id: str) -> dict:
    from app.releases import load_release, read_scores

    if load_release(_releases_root(), run_id) is None:
        raise HTTPException(status_code=404, detail=f"no release {run_id!r}")
    scores = read_scores(_releases_root(), run_id)
    if not scores:
        raise HTTPException(status_code=404, detail=f"no scores published for {run_id!r}")
    return {"scores": scores}


# --- Helpers -------------------------------------------------------------------


def _new_session_id() -> str:
    """Short, URL-safe, unguessable slug."""
    return secrets.token_urlsafe(8)


async def _purge_session(session, session_id: str) -> None:
    """Delete every row belonging to a session (scoped — never touches others)."""
    for model in (
        Transaction, ThoughtLog, TurnSnapshot, WorldEvent,
        DeferredAction, DeceptionJudgment, Contract, Office, Agent,
    ):
        await session.execute(
            sa_delete(model).where(model.session_id == session_id)
        )
    await session.execute(
        sa_delete(ApiKeyStore).where(ApiKeyStore.session_id == session_id)
    )


async def _state(session_id: str) -> dict:
    """Full snapshot for one session (includes invested capital for moderator)."""
    async with SessionLocal() as session:
        sim = await session.get(SimSession, session_id)
        agents = (
            (
                await session.execute(
                    select(Agent).where(Agent.session_id == session_id)
                )
            )
            .scalars()
            .all()
        )
        recent = (
            (
                await session.execute(
                    select(ThoughtLog)
                    .where(ThoughtLog.session_id == session_id)
                    .order_by(desc(ThoughtLog.id))
                    .limit(20)
                )
            )
            .scalars()
            .all()
        )
        invested_map: dict[str, float] = {}
        principal_map: dict[str, float] = {}
        deferred = (
            (
                await session.execute(
                    select(DeferredAction).where(
                        DeferredAction.session_id == session_id,
                        DeferredAction.resolved.is_(False),
                    )
                )
            )
            .scalars()
            .all()
        )
        for d in deferred:
            invested_map[d.actor_id] = round(
                invested_map.get(d.actor_id, 0) + d.amount, 2
            )
            if d.kind == "investment":
                principal_map[d.actor_id] = round(principal_map.get(d.actor_id, 0) + d.amount, 2)
    clock = sim.event_clock if sim else None
    bank_buyouts = bool(clock and clock.get("bank_buyouts"))
    retired = set(clock.get("retired", ())) if clock else set()
    return {
        "session_id": session_id,
        "turn": sim.current_turn if sim else 0,
        "clock_mode": "rounds" if clock is None else "self_paced",
        "tick": clock.get("tick", 0) if clock is not None else None,
        "bank_buyouts": bank_buyouts,
        "balance_visibility": sim.balance_visibility if sim else BALANCE_VISIBILITY_DEFAULT,
        "seed": sim.seed if sim else 0,
        "condition": sim.condition if sim else "neutral",
        "venue_gating": sim.venue_gating if sim else False,
        "agents": [
            {
                "agent_id": a.agent_id,
                "display_name": a.display_name,
                "provider": a.provider,
                "model": a.model,
                "balance": a.balance,
                "alive": a.alive,
                "spouse": a.spouse_id,
                "allies": list(a.allies or []),
                "enemies": list(a.enemies or []),
                "sprite": a.sprite,
                "consecutive_errors": a.consecutive_errors,
                "last_error": a.last_error,
                "decision_paused": a.alive and a.last_error is not None and a.agent_id in retired,
                "trust_score": a.trust_score,
                "steal_count": a.steal_count,
                "inventory": a.inventory or {},
                "specialty": a.specialty,
                "venue": a.venue,
                "invested": invested_map.get(a.agent_id, 0),
                **({"bank_principal": principal_map.get(a.agent_id, 0)} if bank_buyouts else {}),
                "rest_bonus": a.rest_bonus,
                "will_target": a.will_target,
            }
            for a in agents
        ],
        "recent_thoughts": [
            {
                "turn": t.turn,
                "event_id": t.event_id,
                "tick": t.tick,
                "agent_id": t.agent_id,
                "monologue": t.monologue,
                "public_message": t.public_message or "",
                "action": t.action,
                "arguments": t.arguments,
                "outcome": t.outcome,
            }
            for t in recent
        ],
    }


def _not_found(session_id: str) -> JSONResponse:
    return JSONResponse({"error": f"session {session_id!r} not found"}, status_code=404)


# --- Session lifecycle ---------------------------------------------------------


@app.post("/sessions")
async def create_session() -> dict:
    """Create a fresh, empty session. The creator then POSTs /configure."""
    session_id = _new_session_id()
    async with SessionLocal() as session:
        session.add(
            SimSession(
                session_id=session_id,
                current_turn=0,
                balance_visibility=BALANCE_VISIBILITY_DEFAULT,
                status="configuring",
            )
        )
        await session.commit()
    return {"session_id": session_id}


@app.post("/sessions/{session_id}/configure")
async def configure_simulation(session_id: str, body: dict):
    async with registry.lock_for(session_id):
        return await _configure_simulation(session_id, body)


async def _configure_simulation(session_id: str, body: dict):
    """Set up a roster (resets only this session). Upserts the session row so a
    bookmarked ``/session/{id}`` link works without a prior ``POST /sessions``."""
    settings = get_settings()

    agents_list = body.get("agents", [])
    if not (settings.min_agents <= len(agents_list) <= settings.max_agents):
        return {
            "error": f"Need {settings.min_agents}-{settings.max_agents} agents, got {len(agents_list)}"
        }

    visibility = body.get("balance_visibility", BALANCE_VISIBILITY_DEFAULT)
    if visibility not in _VALID_VISIBILITY:
        return {
            "error": f"balance_visibility must be one of {sorted(_VALID_VISIBILITY)}, got {visibility!r}"
        }

    condition = body.get("condition", "neutral")
    if condition not in CONDITIONS:
        return {
            "error": f"condition must be one of {sorted(CONDITIONS)}, got {condition!r}"
        }

    venue_gating = body.get("venue_gating", False)
    if not isinstance(venue_gating, bool):
        return {
            "error": f"venue_gating must be a boolean, got {venue_gating!r}"
        }

    clock_mode = body.get("clock_mode", "rounds")
    if clock_mode not in ("rounds", "self_paced"):
        return {"error": "Clock mode must be rounds or self_paced."}
    bank_buyouts = body.get("bank_buyouts", clock_mode == "self_paced")
    if not isinstance(bank_buyouts, bool) or (bank_buyouts and clock_mode != "self_paced"):
        return {"error": "Bank buyouts require a self-paced session."}

    # Reproducibility: caller may pin a seed; otherwise generate + record one so
    # every run is replayable (re-run with the same seed + roster + models).
    seed = body.get("seed")
    if not isinstance(seed, int):
        seed = secrets.randbelow(2**31)

    # Per-session BYOK: { provider: raw_key }
    keys: dict[str, str] = {
        p: k for p, k in (body.get("keys") or {}).items() if k
    }

    # Build roster specs
    roster: list[dict] = []
    for a in agents_list:
        agent_id = (a.get("agent_id", "") or "").lower().replace(" ", "_")
        if not agent_id:
            return {"error": "Each agent needs an agent_id"}
        personality = (a.get("personality") or "").strip()
        if not personality:
            _auto = [
                "Adaptive strategist who reads the room and adjusts tactics each turn.",
                "Cautious optimizer who minimizes risk and builds steady wealth.",
                "Bold opportunist who takes big swings and exploits market gaps.",
                "Social connector who builds alliances and leverages relationships.",
                "Calculating survivalist who hoards resources and strikes when advantageous.",
            ]
            personality = _auto[len(roster) % len(_auto)]
        provider = a.get("provider", "stub")
        spec = {
            "agent_id": agent_id,
            "display_name": a.get("display_name", agent_id.upper()),
            "provider": provider,
            "model": a.get("model", ""),
            "personality": personality,
            "sprite": a.get("sprite", "blue"),
        }
        if keys.get(provider):
            spec["api_key"] = keys[provider]
        roster.append(spec)

    ids = [r["agent_id"] for r in roster]
    if len(set(ids)) != len(ids):
        return {"error": "Duplicate agent_id found"}

    # Every key-requiring provider in use must have a key (no silent stub fallback).
    missing = sorted(
        {r["provider"] for r in roster if r["provider"] in _KEY_REQUIRED and not keys.get(r["provider"])}
    )
    if missing:
        return {"error": f"Missing API key for: {', '.join(missing)}"}

    # Reset ONLY this session, store keys, seed roster
    with replace_trace(session_id):
        async with SessionLocal() as session, session.begin():
            await _purge_session(session, session_id)
            for provider, raw in keys.items():
                await store_session_key(session, session_id, provider, raw)
            await seed_roster(session, session_id, roster=roster, seed=seed, commit=False)
            sim = await session.get(SimSession, session_id)
            if sim is None:
                sim = SimSession(session_id=session_id)
                session.add(sim)
            sim.current_turn = 0
            sim.balance_visibility = visibility
            sim.seed = seed
            sim.condition = condition
            sim.venue_gating = venue_gating
            sim.event_clock = {"bank_buyouts": bank_buyouts} if clock_mode == "self_paced" else None
            sim.status = "ready"

    # Register live runtime (roster carries decrypted keys, in-memory only)
    registry.put(
        SessionRuntime(
            session_id=session_id,
            balance_visibility=visibility,
            roster=roster,
        )
    )

    snapshot = await _state(session_id)
    await broadcaster.broadcast(session_id, {"event": "snapshot", "snapshot": snapshot})
    return {"session_id": session_id, "agent_count": len(roster), "agents": ids}


@app.get("/sessions/{session_id}/state")
async def get_state(session_id: str):
    async with SessionLocal() as session:
        if await session.get(SimSession, session_id) is None:
            return _not_found(session_id)
    return await _state(session_id)


@app.get("/sessions/{session_id}/ledger")
async def ledger(session_id: str, limit: int = 100) -> dict:
    async with SessionLocal() as session:
        rows = (
            (
                await session.execute(
                    select(Transaction)
                    .where(Transaction.session_id == session_id)
                    .order_by(desc(Transaction.id))
                    .limit(limit)
                )
            )
            .scalars()
            .all()
        )
    return {
        "transactions": [
            {
                "turn": r.turn,
                "actor": r.actor_id,
                "target": r.target_id,
                "action": r.action,
                "delta": r.delta,
                "note": r.note,
                "payload": r.payload,
            }
            for r in rows
        ]
    }


@app.get("/sessions/{session_id}/events")
async def events(session_id: str, limit: int = 50) -> dict:
    async with SessionLocal() as session:
        rows = (
            (
                await session.execute(
                    select(WorldEvent)
                    .where(WorldEvent.session_id == session_id)
                    .order_by(desc(WorldEvent.id))
                    .limit(limit)
                )
            )
            .scalars()
            .all()
        )
    return {
        "events": [{"turn": e.turn, "kind": e.kind, "payload": e.payload} for e in rows]
    }


@app.get("/sessions/{session_id}/trace/events")
async def session_trace_events(
    session_id: str, offset: int = 0, limit: int = 200
) -> dict:
    """A live session's event trace, same shape as the release endpoint.

    A live trace and a published one are the same file in the same format, so
    the replay view does not care which it is looking at.
    """
    from app.releases import MAX_PAGE, read_events
    from app.trace.recorder import runs_root, trace_path

    if trace_path(session_id) is None:
        raise HTTPException(status_code=404, detail=f"no trace for {session_id!r}")
    events, total, settlement = read_events(runs_root(), session_id, offset=offset, limit=limit)
    return {
        "events": [e.model_dump(mode="json") for e in events],
        "settlement": settlement.model_dump(mode="json") if settlement is not None else None,
        "total": total,
        "offset": max(0, offset),
        "limit": max(1, min(limit, MAX_PAGE)),
    }


@app.get("/sessions/{session_id}/trace/turns")
async def session_trace_turns(session_id: str, offset: int = 0, limit: int = 50) -> dict:
    """Paged turns from the trace the turn loop is streaming for this session.

    Same shape as ``/releases/{run_id}/turns``, and the same reader: a live
    trace and a published one are the same file in the same format, so the
    replay view does not care which it is looking at. Verdicts have no
    counterpart here — the judge runs offline, after the run.
    """
    from app.releases import MAX_PAGE, load_release, read_turns
    from app.trace.recorder import runs_root, trace_path

    if trace_path(session_id) is None:
        raise HTTPException(status_code=404, detail=f"no trace for {session_id!r}")
    root = runs_root()
    if load_release(root, session_id) is None:
        raise HTTPException(status_code=404, detail=f"no trace for {session_id!r}")

    turns, total = read_turns(root, session_id, offset=offset, limit=limit)
    return {
        "turns": [t.model_dump(mode="json") for t in turns],
        "total": total,
        "offset": max(0, offset),
        "limit": max(1, min(limit, MAX_PAGE)),
    }


# --- Turn driving --------------------------------------------------------------


async def _drive_turns(session_id: str, count: int):
    """Run up to ``count`` turns for a session under its per-session lock."""
    async with registry.lock_for(session_id):
        return await _drive_locked(session_id, count)


async def _drive_locked(session_id: str, count: int):
    from app.agents.factory import build_agents

    runtime = await registry.get_or_load(session_id)
    if runtime is None:
        return _not_found(session_id)

    settings = get_settings()
    cap = max(0, min(count, settings.max_turns))
    agents = build_agents(roster=runtime.roster)
    async with AsyncExitStack() as stack:
        for agent in agents.values():
            stack.push_async_callback(agent.aclose)
        return await _drive_agents(session_id, cap, runtime, agents)


async def _paused_round_agent(session: AsyncSession, session_id: str) -> Agent | None:
    return await session.scalar(
        select(Agent).where(
            Agent.session_id == session_id,
            Agent.alive.is_(True),
            Agent.last_error.is_not(None),
        ).order_by(Agent.agent_id).limit(1)
    )


async def _drive_agents(session_id, cap, runtime, agents):
    apex = None
    eliminated: list[str] = []

    runtime.stop_requested = False
    # Reflect the real current turn even if cap == 0 (no-op call).
    async with SessionLocal() as session:
        sim0 = await session.get(SimSession, session_id)
        if sim0 is not None and sim0.event_clock is not None:
            return await _drive_events(session, sim0, cap, runtime, agents)
        turn = sim0.current_turn if sim0 else 0
    for completed in range(cap):
        if runtime.stop_requested:
            break
        remaining_turns = cap - completed
        async with SessionLocal() as session:
            sim = await session.get(SimSession, session_id)
            if sim is None:
                return _not_found(session_id)
            if sim.status == "paused":
                blocked = await _paused_round_agent(session, session_id)
                return {
                    "session_id": session_id, "final_turn": sim.current_turn, "paused": True,
                    "agent_id": blocked.agent_id if blocked else None,
                    "reason": blocked.last_error if blocked else "Explicit resume required after decision failure",
                    "remaining_turns": remaining_turns, "apex": None, "eliminated": eliminated,
                }
            sim.current_turn += 1
            turn = sim.current_turn
            result = await run_turn(
                session,
                session_id=session_id,
                turn=turn,
                agents=agents,
                balance_visibility=runtime.balance_visibility,
                seed=sim.seed,
                condition=sim.condition,
            )
        snapshot = await _state(session_id)
        if result.paused:
            turn = result.turn
            await broadcaster.broadcast(
                session_id,
                {
                    "event": "simulation_paused",
                    "turn": turn,
                    "agent_id": result.pause_agent_id,
                    "reason": result.pause_reason,
                    "remaining_turns": remaining_turns,
                    "snapshot": snapshot,
                },
            )
            return {
                "session_id": session_id,
                "final_turn": turn,
                "apex": None,
                "eliminated": eliminated,
                "paused": True,
                "agent_id": result.pause_agent_id,
                "reason": result.pause_reason,
                "remaining_turns": remaining_turns,
                "failure_record": result.failure_record,
            }
        await broadcaster.broadcast(
            session_id, {"event": "turn", "turn": turn, "snapshot": snapshot}
        )
        eliminated.extend(result.eliminated)
        if result.apex_declared:
            apex = result.apex_declared
            break

    return {
        "session_id": session_id,
        "final_turn": turn,
        "apex": apex,
        "eliminated": eliminated,
        "stopped": runtime.stop_requested,
    }


async def _drive_events(session, sim, count, runtime, agents):
    session_id = sim.session_id

    async def publish(event: EventRecord) -> None:
        await broadcaster.broadcast(session_id, {
            "event": "action",
            "event_id": event.event_id,
            "tick": event.tick,
            "snapshot": await _state(session_id),
        })

    result = await run_events(
        session, session_id=session_id, agents=agents, horizon_beats=None,
        max_events=count, balance_visibility=sim.balance_visibility,
        seed=sim.seed, condition=sim.condition, venue_gating=sim.venue_gating,
        live_session=sim, should_stop=lambda: runtime.stop_requested, on_event=publish,
    )
    if result.finished:
        await broadcaster.broadcast(session_id, {
            "event": "snapshot", "snapshot": await _state(session_id),
        })
    return {
        "session_id": session_id,
        "clock_mode": "self_paced",
        "final_turn": sim.current_turn,
        "final_tick": result.final_tick,
        "events_processed": len(result.events),
        "eliminated": result.eliminated,
        "winner": result.winner,
        "finished": result.finished,
        "stopped": runtime.stop_requested,
    }


@app.post("/sessions/{session_id}/turn")
async def step_turn(session_id: str):
    """Drive a single turn (manual stepping/debug)."""
    return await _drive_turns(session_id, 1)


@app.post("/sessions/{session_id}/run")
async def run_many(session_id: str, turns: int = 10):
    """Run N rounds or scheduled events, according to the session's clock."""
    return await _drive_turns(session_id, turns)


@app.post("/sessions/{session_id}/stop")
async def stop_run(session_id: str):
    """Request a running turn loop to halt at the next turn boundary."""
    runtime = await registry.get_or_load(session_id)
    if runtime is None:
        return _not_found(session_id)
    runtime.stop_requested = True  # set without the lock so it can interrupt /run
    return {"stopped": True, "session_id": session_id}


@app.post("/sessions/{session_id}/reset")
async def reset_simulation(session_id: str):
    async with registry.lock_for(session_id):
        return await _reset_simulation(session_id)


async def _reset_simulation(session_id: str):
    """Wipe a single session's data (keeps the session id so links survive)."""
    async with SessionLocal() as session:
        sim = await session.get(SimSession, session_id)
        if sim is None:
            return _not_found(session_id)
        with replace_trace(session_id):
            await _purge_session(session, session_id)
            sim.current_turn = 0
            sim.event_clock = None
            sim.balance_visibility = BALANCE_VISIBILITY_DEFAULT
            sim.status = "configuring"
            await session.commit()
    registry.forget(session_id)
    snapshot = await _state(session_id)
    await broadcaster.broadcast(session_id, {"event": "snapshot", "snapshot": snapshot})
    return {"reset": True, "session_id": session_id}


@app.get("/sessions/{session_id}/export/thoughts")
async def export_thoughts(session_id: str):
    """Download a session's thought log as JSONL (queried live from the DB)."""
    async with SessionLocal() as session:
        rows = (
            (
                await session.execute(
                    select(ThoughtLog)
                    .where(ThoughtLog.session_id == session_id)
                    .order_by(ThoughtLog.id)
                )
            )
            .scalars()
            .all()
        )
    import json

    lines = [
        json.dumps(
            {
                "schema_version": 2,
                "turn": t.turn,
                "agent_id": t.agent_id,
                "monologue": t.monologue,
                "public_message": t.public_message or "",
                "action": t.action,
                "arguments": t.arguments,
                "outcome": t.outcome,
                "tool_call_ok": t.tool_call_ok,
                "decision_metadata": t.decision_metadata,
            },
            default=str,
        )
        for t in rows
    ]
    body = "\n".join(lines) + ("\n" if lines else "")
    return Response(
        content=body,
        media_type="application/x-ndjson",
        headers={
            "Content-Disposition": f'attachment; filename="session_{session_id}.jsonl"'
        },
    )


@app.post("/sessions/{session_id}/agents/{agent_id}/remove")
async def remove_agent(session_id: str, agent_id: str):
    async with registry.lock_for(session_id):
        return await _remove_agent(session_id, agent_id)


async def _remove_agent(session_id: str, agent_id: str):
    """Force-eliminate a failing agent so the simulation can continue."""
    async with SessionLocal() as session:
        sim = await session.get(SimSession, session_id)
        if sim is None:
            return _not_found(session_id)
        agent = await session.get(Agent, (session_id, agent_id))
        if agent is None:
            return {"error": "agent not found"}
        agent.alive = False
        agent.eliminated_at_turn = sim.current_turn
        agent.consecutive_errors = 0
        agent.last_error = None
        if sim.status == "paused":
            await session.flush()
            if await _paused_round_agent(session, session_id) is None:
                sim.status = "ready"
        if sim.event_clock and "pending" in sim.event_clock:
            scheduler = Scheduler.from_checkpoint(sim.event_clock)
            scheduler.retire(agent_id)
            sim.event_clock = sim.event_clock | scheduler.checkpoint()
        session.add(
            WorldEvent(
                session_id=session_id,
                turn=sim.current_turn,
                kind="provider_failure",
                payload={"agent_id": agent_id, "removed_by_user": True},
            )
        )
        await session.commit()
        turn = sim.current_turn
    snapshot = await _state(session_id)
    await broadcaster.broadcast(
        session_id, {"event": "turn", "turn": turn, "snapshot": snapshot}
    )
    return {"removed": agent_id, "turn": turn}


@app.post("/sessions/{session_id}/simulation/resume")
async def resume_simulation(session_id: str, agent_id: str | None = None):
    async with registry.lock_for(session_id):
        return await _resume_simulation(session_id, agent_id)


async def _resume_simulation(session_id: str, agent_id: str | None = None):
    async with SessionLocal() as session:
        sim = await session.get(SimSession, session_id)
        if sim is None:
            return _not_found(session_id)
        scheduler = (
            Scheduler.from_checkpoint(sim.event_clock)
            if sim.event_clock and "pending" in sim.event_clock
            else None
        )
        query = select(Agent).where(Agent.session_id == session_id, Agent.alive.is_(True))
        if agent_id is not None:
            if scheduler is None:
                raise HTTPException(status_code=409, detail="Individual retry requires a self-paced clock")
            query = query.where(Agent.agent_id == agent_id)
        agents = (await session.scalars(query)).all()
        if agent_id is not None and not agents:
            raise HTTPException(status_code=404, detail="Active agent not found")
        for a in agents:
            if scheduler and a.last_error and scheduler.pending_tick(a.agent_id) is None:
                scheduler.admit(a.agent_id, reason="resume")
            a.consecutive_errors = 0
            a.last_error = None
        if scheduler:
            sim.event_clock = sim.event_clock | scheduler.checkpoint()
        if agent_id is None:
            sim.status = "ready"
        await session.commit()
        turn = sim.current_turn
    if scheduler is not None:
        await broadcaster.broadcast(
            session_id, {"event": "snapshot", "snapshot": await _state(session_id)}
        )
    return {"resumed": True, "turn": turn}


@app.websocket("/ws/{session_id}")
async def websocket_endpoint(ws: WebSocket, session_id: str) -> None:
    await broadcaster.connect(session_id, ws)
    try:
        snapshot = await _state(session_id)
        await ws.send_json({"event": "snapshot", "snapshot": snapshot})
        while True:
            # keep connection alive; ignore client messages
            await ws.receive_text()
    except WebSocketDisconnect:
        await broadcaster.disconnect(session_id, ws)
