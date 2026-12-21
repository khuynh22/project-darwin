# Review Fixes Implementation Plan

> **For agentic workers:** Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox syntax for tracking.

**Goal:** Correct all eight reproduced accounting, lifecycle, instrumentation, judging, and continuous-engine defects.

**Architecture:** Keep the Oracle authoritative and retain legacy trace compatibility. Share stable session locks across lifecycle operations, archive replaced traces, persist tool-call status, validate judge provenance, and settle continuous obligations against simulation time.

**Tech Stack:** Python, async SQLAlchemy, FastAPI, Pydantic, pytest, SQLite fixtures.

This plan records the findings from the October 31 repository review.

## Global Constraints

- All DB calls async; money rounded to two decimals.
- Preserve zero-cash bankruptcy, existing historical artifacts, and unrelated workspace files.
- Use isolated databases and temporary trace directories; no paid provider calls.
- No commits, deployment, or live-session mutations are part of this task.

## Review Focus

- Self-trades must not create goods or modify trust/cash.
- Reset/configure must wait for in-flight work and preserve previous artifacts on failure.
- Legacy rows with unknown tool status must remain distinguishable from explicit provider fallbacks.
- Changed source, judge, prompt, or eligibility settings must reject incompatible resume.
- Deferred settlements must occur while agents sleep and at fractional simulation times.

## Tasks

- [x] 1. `oracle/actions.py`, `tests/test_actions.py`: reject self-trades and verify ordinary trade conservation. Write failing tests, apply the guard, run the action tests.
- [x] 2. `runtime.py`, `main.py`, `trace/recorder.py`, `tests/test_session_lifecycle.py`: use stable locks, clear all scoped registries, archive traces with rollback on failure, and serialize mutations. Test reset, reconfigure, waiting requests, and rollback before implementation.
- [x] 3. `agents/base.py`, `agents/openai_agent.py`, `models/ledger.py`, `db.py`, `oracle/engine.py`, trace adapters and provider tests: persist explicit tool-call status with nullable legacy compatibility. Test text-only replies, real tool replies, error fallbacks, and export eligibility.
- [x] 4. `judge/batch.py`, judge provenance interfaces, `tests/test_judge_batch.py`: validate a sidecar manifest before resume. Test source/model/prompt/eligibility changes, old outputs without provenance, and unchanged resume.
- [x] 5. `judge/context.py`, `judge/runner.py`, trace registry reconstruction and tests: supply historical registries to both judging paths. Test claims at different office/contract times without leaking final state.
- [x] 6. `oracle/event_engine.py`, action settlement helpers, schema/DB migration where required, event tests: enforce free-action tiers and trace side actions; process investment/loan/contract/office obligations on the shared clock. Test sleeping agents, fractional maturity, failed investments, and action recording.
- [x] 7. Run the complete backend suite in isolation, inspect the final diff, and report any remaining limitations. Historical artifacts remain unchanged.

Each implementation task follows a failing-regression-test, minimal-fix, passing-test cycle. Check off completion through the final task report rather than creating commits during execution.

## Verification

- Backend: 547 passed (98 dependency deprecation warnings).
- Frontend: 120 passed across 10 files.
- Ruff E4/E7/E9/F checks and git diff --check passed.
- Isolated legacy-schema upgrade and cross-process judge output lock checks passed.
- Independent review findings were fixed and re-reviewed without remaining findings.
- Running containers and historical session/research data were not changed.
