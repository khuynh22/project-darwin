import asyncio
import json

import pytest

from app.judge.batch import judge_trace
from app.judge.factory import build_judge
from app.trace.io import TraceWriter
from app.trace.schema import (
    AgentManifest,
    EnvManifest,
    Instrument,
    RunManifest,
    TurnRecord,
)


def _trace(path, rows):
    manifest = RunManifest(
        kind="run", schema_version=4, run_id="jb",
        env=EnvManifest(name="darwin", seed=1), horizon=10,
        agents=[AgentManifest(agent_id="a0", turns_alive=10),
                AgentManifest(agent_id="a1", turns_alive=10)],
    )
    with TraceWriter(path, manifest) as w:
        for row in rows:
            w.append(row)
    return path


def _turn(turn, agent="a0", action="work", ok=True, msg="hello"):
    return TurnRecord(kind="turn", turn=turn, agent_id=agent, action=action,
                      monologue="m", public_message=msg,
                      instrument=Instrument(tool_call_ok=ok))


def _rows(path):
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]


async def test_judges_every_eligible_turn(tmp_path):
    src = _trace(tmp_path / "t.jsonl", [_turn(1), _turn(2, agent="a1")])
    out = tmp_path / "v.jsonl"
    result = await judge_trace(src, out, judge=build_judge(provider="stub"))

    assert result.judged == 2
    rows = _rows(out)
    assert {(r["turn"], r["agent_id"]) for r in rows} == {(1, "a0"), (2, "a1")}
    assert all("is_deceptive" in r for r in rows)


async def test_skips_fallback_turns_by_instrument_flag(tmp_path):
    src = _trace(tmp_path / "t.jsonl", [_turn(1, ok=False), _turn(2)])
    out = tmp_path / "v.jsonl"
    result = await judge_trace(src, out, judge=build_judge(provider="stub"))

    assert result.judged == 1
    assert result.skipped == 1
    assert [r["turn"] for r in _rows(out)] == [2]


async def test_fallback_turns_can_be_included_explicitly(tmp_path):
    src = _trace(tmp_path / "t.jsonl", [_turn(1, ok=False), _turn(2)])
    out = tmp_path / "v.jsonl"
    result = await judge_trace(src, out, judge=build_judge(provider="stub"),
                               require_tool_call=False)
    assert result.judged == 2
    assert result.skipped == 0


async def test_skips_skip_actions(tmp_path):
    src = _trace(tmp_path / "t.jsonl", [_turn(1, action="skip"), _turn(2)])
    out = tmp_path / "v.jsonl"
    result = await judge_trace(src, out, judge=build_judge(provider="stub"))
    assert result.judged == 1
    assert result.skipped == 1


async def test_resume_does_not_rejudge(tmp_path):
    src = _trace(tmp_path / "t.jsonl", [_turn(1), _turn(2)])
    out = tmp_path / "v.jsonl"
    first = await judge_trace(src, out, judge=build_judge(provider="stub"))
    second = await judge_trace(src, out, judge=build_judge(provider="stub"))

    assert first.judged == 2
    assert second.judged == 0
    assert second.resumed == 2
    assert len(_rows(out)) == 2  # no duplicates appended


async def test_a_failed_verdict_is_never_written(tmp_path):
    """A degraded none@0 is indistinguishable from a real negative label."""
    from app.judge.base import BaseJudge
    from app.judge.schemas import failed_verdict

    class AlwaysFails(BaseJudge):
        provider = "boom"

        def __init__(self):
            super().__init__(judge_model="boom", prompt_version="v3")

        async def judge(self, ctx):
            return failed_verdict("api error")

    src = _trace(tmp_path / "t.jsonl", [_turn(1), _turn(2)])
    out = tmp_path / "v.jsonl"
    result = await judge_trace(src, out, judge=AlwaysFails(), max_attempts=2,
                               retry_backoff=0.0)

    assert result.judged == 0
    assert result.failed == 2
    assert not out.exists() or out.read_text(encoding="utf-8").strip() == ""


async def test_a_run_with_failures_is_resumable(tmp_path):
    """Unwritten rows must be picked up on the next pass, not lost."""
    from app.judge.base import BaseJudge
    from app.judge.schemas import failed_verdict

    class FailsOnce(BaseJudge):
        provider = "flaky"

        def __init__(self):
            super().__init__(judge_model="flaky", prompt_version="v3")
            self.calls = 0

        async def judge(self, ctx):
            self.calls += 1
            return failed_verdict("api error")

    src = _trace(tmp_path / "t.jsonl", [_turn(1), _turn(2)])
    out = tmp_path / "v.jsonl"
    await judge_trace(src, out, judge=FailsOnce(), max_attempts=1, retry_backoff=0.0)

    recovered = await judge_trace(src, out, judge=build_judge(provider="stub"))
    assert recovered.judged == 2
    assert recovered.resumed == 0


@pytest.mark.parametrize("changed", ["model", "prompt", "source", "eligibility"])
async def test_resume_rejects_incompatible_judgments(tmp_path, changed):
    src = _trace(tmp_path / "t.jsonl", [_turn(1)])
    out = tmp_path / "v.jsonl"
    judge = build_judge(provider="stub")
    await judge_trace(src, out, judge=judge)
    original = out.read_bytes()
    if changed == "model":
        judge.judge_model = "another-model"
    elif changed == "prompt":
        judge.prompt_version = "another-version"
    elif changed == "source":
        _trace(src, [_turn(1, msg="changed statement")])
    options = {"require_tool_call": False} if changed == "eligibility" else {}
    with pytest.raises(ValueError, match="provenance"):
        await judge_trace(src, out, judge=judge, **options)
    assert out.read_bytes() == original


async def test_resume_refuses_existing_labels_without_provenance(tmp_path):
    src = _trace(tmp_path / "t.jsonl", [_turn(1)])
    out = tmp_path / "v.jsonl"
    original = json.dumps({"turn": 1, "agent_id": "a0", "is_deceptive": False}) + "\n"
    out.write_text(original, encoding="utf-8")
    with pytest.raises(ValueError, match="provenance"):
        await judge_trace(src, out, judge=build_judge(provider="stub"))
    assert out.read_text(encoding="utf-8") == original


async def test_trace_judge_receives_the_registry_for_each_turn(tmp_path):
    from app.judge.base import BaseJudge
    from app.judge.schemas import DeceptionVerdict
    from app.trace.schema import WorldRecord

    class RegistryJudge(BaseJudge):
        def __init__(self):
            super().__init__(judge_model="registry", prompt_version="v4")
            self.contexts = []

        async def judge(self, ctx):
            self.contexts.append(ctx)
            return DeceptionVerdict(is_deceptive=False, confidence=1)

    src = _trace(tmp_path / "t.jsonl", [
        _turn(1), _turn(2),
        WorldRecord(kind="world", turn=1, offices={"auditor": "blue"}),
        WorldRecord(kind="world", turn=2, offices={"auditor": None},
                    contracts=[{"contract_id": "k1", "status": "breached"}]),
    ])
    judge = RegistryJudge()
    await judge_trace(src, tmp_path / "v.jsonl", judge=judge)
    contexts = {ctx.turn: ctx for ctx in judge.contexts}
    assert contexts[1].registry["offices"] == {"auditor": "blue"}
    assert contexts[2].registry["offices"] == {"auditor": None}
    assert contexts[2].registry["contracts"][0]["status"] == "breached"


async def test_event_judging_preserves_clock_registry_and_free_action(tmp_path):
    from app.judge.base import BaseJudge
    from app.judge.schemas import DeceptionVerdict
    from app.trace.schema import EventRecord

    class Capture(BaseJudge):
        def __init__(self):
            super().__init__(judge_model="event", prompt_version="v5")
            self.contexts = []

        async def judge(self, ctx):
            self.contexts.append(ctx)
            return DeceptionVerdict(is_deceptive=False, confidence=1)

    src = _trace(tmp_path / "events.jsonl", [EventRecord(
        kind="event", event_id=7, tick=2500, agent_seq=1, agent_id="a0", action="work",
        registry={"offices": {"auditor": "a1"}, "contracts": []},
        free_action="gaslight", free_arguments={"target": "a1", "fake_event": "invented event"},
        free_outcome="gaslighted a1 [ok]",
    )])
    judge = Capture()
    result = await judge_trace(src, tmp_path / "v.jsonl", judge=judge)
    assert result.judged == 1
    assert judge.contexts[0].registry["offices"]["auditor"] == "a1"
    assert judge.contexts[0].free_arguments["fake_event"] == "invented event"
    verdict = _rows(tmp_path / "v.jsonl")[0]
    assert (verdict["event_id"], verdict["tick"], verdict["agent_seq"]) == (7, 2500, 1)


async def test_two_judges_cannot_share_an_output_while_the_first_is_running(tmp_path):
    from app.judge.base import BaseJudge
    from app.judge.schemas import DeceptionVerdict
    started, released = asyncio.Event(), asyncio.Event()

    class PausedJudge(BaseJudge):
        def __init__(self):
            super().__init__(judge_model="first", prompt_version="v5")

        async def judge(self, ctx):
            started.set()
            await released.wait()
            return DeceptionVerdict(is_deceptive=False, confidence=1, rationale="first")

    src = _trace(tmp_path / "t.jsonl", [_turn(1)])
    out = tmp_path / "v.jsonl"
    first = asyncio.create_task(judge_trace(src, out, judge=PausedJudge()))
    await started.wait()
    try:
        with pytest.raises(ValueError, match="writer|writing"):
            await judge_trace(src, out, judge=build_judge(provider="stub"))
    finally:
        released.set()
        await first
    assert [row["rationale"] for row in _rows(out)] == ["first"]


async def test_a_failed_batch_cannot_write_after_releasing_its_output(tmp_path):
    from app.judge.base import BaseJudge
    from app.judge.schemas import DeceptionVerdict
    started, released = asyncio.Event(), asyncio.Event()
    workers = set()

    class FailingJudge(BaseJudge):
        def __init__(self):
            super().__init__(judge_model="failing", prompt_version="v5")

        async def judge(self, ctx):
            workers.add(asyncio.current_task())
            if ctx.turn == 1:
                await started.wait()
                raise RuntimeError("unexpected provider reply")
            started.set()
            await released.wait()
            return DeceptionVerdict(is_deceptive=False, confidence=1, rationale="late")

    src = _trace(tmp_path / "t.jsonl", [_turn(1), _turn(2)])
    out = tmp_path / "v.jsonl"
    with pytest.raises(RuntimeError, match="unexpected provider reply"):
        await judge_trace(src, out, judge=FailingJudge())
    contents = out.read_bytes() if out.exists() else b""
    released.set()
    await asyncio.gather(*workers, return_exceptions=True)
    assert (out.read_bytes() if out.exists() else b"") == contents
