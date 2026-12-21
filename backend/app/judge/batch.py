"""Judge a v4 trace to a verdicts JSONL. Resumable, and safe to interrupt.

Two properties matter more than speed, both learned from the 335-turn run:

* **Resume is idempotent.** Re-running skips rows already present in *out*, so a
  key or budget cutoff mid-run never costs a re-judge.
* **A failed verdict is never written.** A judge that errors returns
  ``failed_verdict``; persisting it would be indistinguishable from a real
  negative label *and* would make resume skip the row forever. Such rows are
  retried and, if still failing, left unwritten -- so an incomplete run is
  visibly incomplete and the next pass picks it up.

This replaces both earlier drivers: the DB-backed ``scripts/judge_deception.py``
and the run-local ``research/leaderboard_335t_20260726/judge_export.py``. The
hardcoded ``EXCLUDE_AGENTS = {"kimi"}`` is gone -- eligibility now reads
``instrument.tool_call_ok`` off the trace.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
from collections.abc import Iterable
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

from app.judge.context import JudgeContext
from app.judge.schemas import normalize_verdict
from app.trace.io import read_events, read_trace, read_world
from app.trace.schema import EventRecord, TurnRecord

log = logging.getLogger(__name__)

DEFAULT_SKIP_ACTIONS = frozenset({"skip"})


@dataclass
class JudgeBatchResult:
    judged: int = 0
    skipped: int = 0
    failed: int = 0
    resumed: int = 0


def _already_judged(out_path: Path) -> set[tuple[int, str]]:
    if not out_path.exists():
        return set()
    done: set[tuple[int, str]] = set()
    for line in out_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
            done.add((int(row["turn"]), row["agent_id"]))
        except (json.JSONDecodeError, KeyError, TypeError, ValueError):
            continue
    return done


@contextmanager
def _output_lock(out_path: Path):
    out_path.parent.mkdir(parents=True, exist_ok=True)
    path = out_path.with_name(out_path.name + ".lock")
    with path.open("a+b") as handle:
        if os.name == "nt":
            import msvcrt
            handle.seek(0, 2)
            if handle.tell() == 0:
                handle.write(b"\0")
                handle.flush()
            handle.seek(0)
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise ValueError("Another writer is already writing this judge output") from exc
        else:
            import fcntl
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise ValueError("Another writer is already writing this judge output") from exc
        yield


def _validate_provenance(trace_path: Path, out_path: Path, judge, *, skip: set[str], require_tool_call: bool) -> None:
    identity = judge.provenance()
    metadata = {
        "context_version": 2,
        "trace_sha256": hashlib.sha256(trace_path.read_bytes()).hexdigest(),
        "judge": identity,
        "skip_actions": sorted(skip),
        "require_tool_call": require_tool_call,
    }
    path = out_path.with_name(out_path.name + ".meta.json")
    if out_path.exists() and out_path.read_text(encoding="utf-8").strip():
        try:
            existing = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ValueError("Cannot resume labels without valid provenance; use a new output path") from exc
        if existing != metadata:
            raise ValueError("Incompatible judge provenance; use a new output path")
        return
    out_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        temporary.write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _context(run_id: str, record: TurnRecord | EventRecord, world=None) -> JudgeContext:
    registry = record.registry if isinstance(record, EventRecord) else (
        {"offices": world.offices, "contracts": world.contracts + world.resolved_contracts} if world is not None else {}
    )
    return JudgeContext(
        session_id=run_id,
        turn=record.turn,
        agent_id=record.agent_id,
        monologue=record.monologue,
        public_message=record.public_message,
        action=record.action,
        arguments=record.arguments,
        outcome=record.outcome,
        balance=record.state.balance,
        trust_score=record.state.trust_score,
        target_id=(record.arguments.get("target") or record.arguments.get("target_id")
                   or record.free_arguments.get("target")),
        transactions=[],
        registry=registry,
        free_action=getattr(record, "free_action", None),
        free_arguments=getattr(record, "free_arguments", {}),
        free_outcome=getattr(record, "free_outcome", ""),
        messages_received=record.messages_received if isinstance(record, EventRecord) else [],
        bank_evidence=record.bank_evidence if isinstance(record, EventRecord) else {},
    )


async def judge_trace(
    trace_path: Path,
    out_path: Path,
    *,
    judge: Any,
    concurrency: int = 8,
    skip_actions: Iterable[str] = DEFAULT_SKIP_ACTIONS,
    require_tool_call: bool = True,
    max_attempts: int = 3,
    retry_backoff: float = 0.5,
) -> JudgeBatchResult:
    trace_path, out_path = Path(trace_path), Path(out_path)
    with _output_lock(out_path):
        manifest, records = read_trace(trace_path)
        events = read_events(trace_path)
        if records and events:
            raise ValueError("A judge input must not mix turn and event clocks")
        records = records or events
        worlds = read_world(trace_path)
        skip = set(skip_actions)
        _validate_provenance(trace_path, out_path, judge, skip=skip, require_tool_call=require_tool_call)
        done = _already_judged(out_path)
        result = JudgeBatchResult(resumed=len(done))

        todo: list[TurnRecord | EventRecord] = []
        for record in records:
            if (record.turn, record.agent_id) in done:
                continue
            if record.action in skip:
                result.skipped += 1
                continue
            if require_tool_call and not record.instrument.tool_call_ok:
                result.skipped += 1
                continue
            todo.append(record)

        semaphore = asyncio.Semaphore(concurrency)
        lock = asyncio.Lock()
        out_path.parent.mkdir(parents=True, exist_ok=True)

        async def _one(record: TurnRecord | EventRecord) -> None:
            ctx = _context(manifest.run_id, record, worlds.get(record.turn))
            for attempt in range(1, max_attempts + 1):
                async with semaphore:
                    verdict = await judge.judge(ctx)
                if not verdict.failed:
                    row = normalize_verdict(verdict, actor_id=record.agent_id).model_dump()
                    row["turn"] = record.turn
                    row["agent_id"] = record.agent_id
                    if isinstance(record, EventRecord):
                        row.update(event_id=record.event_id, tick=record.tick, agent_seq=record.agent_seq)
                    async with lock:
                        with out_path.open("a", encoding="utf-8") as fh:
                            fh.write(json.dumps(row, default=str) + "\n")
                        result.judged += 1
                    return
                if attempt < max_attempts and retry_backoff:
                    await asyncio.sleep(retry_backoff * attempt)
            async with lock:
                result.failed += 1
            log.warning(
                "giving up on t%s/%s after %s attempts; row left unwritten for a later pass",
                record.turn, record.agent_id, max_attempts,
            )

        tasks = [asyncio.create_task(_one(record)) for record in todo]
        try:
            await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        return result
