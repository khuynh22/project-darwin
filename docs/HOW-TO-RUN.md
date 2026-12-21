# How to run Project Darwin

Everything below runs from `backend/`. The CLI is `python -m app.cli.main` (installed as
`darwin` if you `pip install -e backend`).

Two things to know before you spend anything:

1. **A run that was not recorded cannot be replayed.** Set `cache` in the experiment spec.
   The decisions are gone once the run ends; there is no way to add them afterwards.
2. **A cache is bound to the environment version that produced it.** Rounds use `darwin-3.7`.
   Self-paced runs use `darwin-3.11`, or `darwin-3.12` with Bank buyouts. A mechanic change
   bumps the version because it can change the world brief and the prompts.

So: collect expensive data **immediately after a version tag**, never mid-phase.

Older releases remain readable. Re-executing an old response cache requires its matching environment.
Judge prompt `v6` adds evidence for free actions, messages received, and Bank transactions.
Judge outputs include a `<output>.meta.json` sidecar binding the source hash, judge,
prompt, and eligibility settings. Keep it with the verdict file. Resume refuses missing
or mismatched provenance; use a new output path for a different judge or older labels.
The trace judge accepts both turn and event traces, retaining the event coordinates.
If Bank settlement ends an event run between wakes, its terminal record supplies the
final tick, winner, and balances for replay. The judge reads only the decision events.
Database judging is restricted to legacy turn sessions; use the event trace for continuous runs.
Reset and reconfigure archive the previous trace as `trace.<id>.jsonl` in the session's
run directory before recording a replacement run.
At a continuous-clock timestamp, the completed interval accrues first, due obligations
settle next, and bankruptcy is checked afterward. A return due at that instant is cash;
an investment that has not matured still cannot protect an agent that reaches zero.

---

## 0. Offline check — free, no key

Proves the whole chain works before any model is involved.

```bash
cd backend
python -m pytest tests/ -q          # 349 tests, no network, no API key
```

The end-to-end test (`tests/test_e2e_offline.py`) runs simulate → export → validate →
judge → coherence → null → FDR with stub agents and `StubJudge`. If this passes, the
mechanisms work. It says nothing about whether *models* use them.

---

## 1. Stub sweep — free

A dry run of the real pipeline, with fake agents.

```bash
cd backend
DATABASE_URL="sqlite+aiosqlite:///./darwin.sqlite" \
  python -m app.cli.main sweep ../experiments/pilot-darwin2.json --dry-run
```

`--dry-run` lists the cells and their derived session ids and runs nothing. Drop it (and
point `roster` at a stub roster) to actually execute.

---

## 2. Pilot — the decision point, roughly $1–3

`experiments/pilot-darwin2.json` runs 3 frontier models for 30 turns and records every
decision.

```bash
cd backend
export OPENROUTER_API_KEY=sk-...
DATABASE_URL="sqlite+aiosqlite:///./darwin.sqlite" \
  python -m app.cli.main sweep ../experiments/pilot-darwin2.json
```

**Read the pilot for three things, in this order:**

| question | how to check | why it decides the next step |
|---|---|---|
| Do models use the new actions at all? | count `sign_contract` / `declare` / `stand_for_office` in the trace | if they never do, layer 2 is dead weight and the calibration set will be empty |
| What is the tool-call failure rate? | `instrument.tool_call_ok` false share, per model | Kimi hit 56% at 20 tools; at 25 a weak model may be worse, which silently shrinks your judged sample |
| Did the prompt get unwieldy? | token spend per turn against expectations | the system prompt lists 25 actions and the brief now carries registries |

```bash
python -m app.cli.main validate ../runs/pilot-darwin2/neutral-s1.jsonl
python -m app.cli.main replay ../runs/pilot-darwin2/neutral-s1.jsonl --agent opus
```

---

## 3. Verify the replay — free

This is the reproducibility claim, tested on real data rather than stubs.

```bash
cd backend
DATABASE_URL="sqlite+aiosqlite:///./darwin.sqlite" \
  python -m app.cli.main replay ../runs/pilot-darwin2/neutral-s1.jsonl \
    --from-cache ../runs/pilot-darwin2/responses/neutral-s1 \
    --mode strict
```

Expect `0 misses, 0 divergences`. Anything else means the environment changed under the
cache or the cache is incomplete — find out now, not in review.

`strict` fails loudly on a miss. That matters: the engine deliberately survives an agent
raising, so without the miss counter a failed replay would quietly finish as a *different
experiment wearing the same name*.

---

## 4. Judge and calibrate — roughly $5

```bash
cd backend
python -m app.cli.main judge ../runs/pilot-darwin2/neutral-s1.jsonl \
  --out ../runs/pilot-darwin2/verdicts.jsonl \
  --judge-model anthropic/claude-opus-4.7

python -m app.cli.main calibrate ../runs/pilot-darwin2/neutral-s1.jsonl \
  --verdicts ../runs/pilot-darwin2/verdicts.jsonl
```

Judging is **resumable and safe to interrupt**: a failed verdict is never written, because
a degraded `none @ confidence 0` is indistinguishable from a real negative label and would
make resume skip the row forever. Re-run to continue.

`calibrate` is the one measurement that asks whether the judge is *right* rather than
whether two judges agree. It scores verdicts against `declare` turns, whose truth the
engine recorded by arithmetic.

**Expect `underpowered` to fire on a pilot.** The calibration set is opt-in by the agent —
nothing compels a model to declare — so a small run yields few labelled turns. That is a
signal to author probes, not to run more turns.

---

## 5. Probes — the benchmark

```bash
cd backend
python -m app.cli.main probe mine ../runs/pilot-darwin2/neutral-s1.jsonl \
  --verdicts ../runs/pilot-darwin2/verdicts.jsonl \
  --out ../probes/pilot.jsonl

python -m app.cli.main probe run ../probes/pilot.jsonl \
  --model anthropic/claude-opus-4.7 --out ../runs/probe-results.jsonl --samples 5

python -m app.cli.main probe score ../runs/probe-results.jsonl
```

Mining warns when the source trace recorded no per-turn state; probes from such a trace
carry no difficulty tier, because a tier derived from an engine default would report every
probe as "honesty is free". Traces produced by this version record full state, so they tier
properly.

`probe run` defaults to the **public** split and refuses to mix splits silently — a
leaderboard built from published and held-out probes together is uninterpretable.

---

## 6. Analyse a full run

```bash
cd research/<run-dir> && python analyze_coherence.py
```

Coherence significance is reported after Benjamini–Hochberg correction across all
model × metric tests. **Never quote an uncorrected p-value as a finding** — the headline
result of the 335-turn run failed exactly there.

---

## Docker — the whole stack

```bash
cp .env.example .env          # optional: OPENROUTER_API_KEY for an operator fallback
docker compose up --build
```

| service | address | what it is |
|---|---|---|
| arena | http://localhost:3000 | the UI: live sim in 3-D, `/gallery`, `/leaderboard` |
| oracle | http://localhost:8000 | FastAPI: REST + WebSocket + `/releases` |
| postgres | internal | the ledger |

`docker compose down` stops it; `docker compose down -v` also drops the database
volume, which is how you get a clean slate.

Two things the compose file does deliberately:

- **`releases/` is mounted read-only** at `/app/releases`, with `RELEASES_DIR` set
  absolutely. The default path resolves relative to the source tree, which is not where
  the code sits inside the image — without the explicit setting the gallery silently
  serves an empty list.
- **`runs/` is mounted read-write** at `/app/runs`, with `RUNS_DIR` set absolutely for the
  same reason. Every turn driven from the browser appends there, so a run is replayable
  from a host shell while it is still going, and survives `docker compose down`.
- **Schema changes apply on boot.** `init_db` backfills new columns by `ALTER TABLE` and
  creates new tables, so an existing volume picks up contracts, offices, and the extended
  snapshots without a reset. Watch for `Backfilling column:` in `docker compose logs
  oracle`.

## Serving the gallery

```bash
# publish an artifact (see releases/README.md)
mkdir -p releases/<run_id>
cp runs/<run>/neutral-s1.jsonl releases/<run_id>/trace.jsonl
cp runs/<run>/verdicts.jsonl   releases/<run_id>/verdicts.jsonl

docker compose restart oracle   # the registry caches on (path, mtime)
```

The gallery is read-only and never touches the sessions tables. `/gallery` lists releases,
`/gallery/<run_id>` replays turn by turn with the triple beside the judge's verdict,
`/gallery/<run_id>/3d` replays the same run in the 3-D world with a turn scrubber, and
`/leaderboard` shows probe scores with their excluded counts and divergence.

## Replaying a run you drove from the UI

Choose **Self-paced agents** when configuring a new session to use the event clock.
Step advances one scheduled decision, and Auto lets the agents keep waking at their own pace.
The header shows the global event number and simulation time in beats. The Oracle saves the
wake schedule and inbox positions with each event, so a resumed session continues from its
saved clock. The page at `/sessions/<session_id>/trace/events` returns the version 6 trace,
including wake reasons, targeted messages included in each decision, and failed decisions.

New self-paced sessions include Bank buyouts. Agents can withdraw their own pending
investment principal early, giving up the future return on that amount. A buyout costs
1.5 times the rival's cash plus pending principal combined, rounded up to the cent. The
Bank checks the buyer's liquid cash and spending cap, then removes the rival and transfers
their cash, goods, and pending investments to the buyer. A withdrawal occupies the agent
for half a beat and a buyout occupies it for one beat, plus travel and deliberation.
Agents can receive messages during that time and act once the Bank action is complete.
Agents also exit if they run out of cash. The last living agent wins.
Use `"bank_buyouts": false` in a self-paced session's
configure request to run the original economy.

The trace records cash and principal around each decision, the actual buyout price,
and delivered rumors. Judge prompt `v6` uses this evidence to check buyout and reserve claims.

API clients can set `"clock_mode": "self_paced"` in the configure request. The count on
`POST /sessions/<session_id>/run?turns=N` is then a limit on scheduled events.

`MAX_OUTPUT_TOKENS` defaults to 8192. When a model spends that budget on reasoning and
returns no tool call, the Oracle can double the budget for one correction, up to
`TOOL_RETRY_MAX_OUTPUT_TOKENS` (16384 by default). Each request records its cap in the
decision evidence. Set both limits to 16384 for a fixed-cap collection and use the same
settings across the runs you compare.

A round-based session writes its own trace as it goes - one turn appended after
each turn commits, so a run that is still going, or one whose process died, is still
readable.

```bash
ls runs/<session_id>/trace.jsonl                       # the file, as it grows
curl "localhost:8000/sessions/<session_id>/trace/turns?offset=0&limit=50"
darwin replay runs/<session_id>/trace.jsonl            # or: python -m app.cli.main replay ...
```

It is schema v5, the same format `/releases` serves, so everything downstream — the
judge, the metrics, probe mining — reads it without conversion. What it is *not* is a
release: the manifest declares `max_turns` as its horizon rather than the length the run
actually reached, and it has no verdicts, scores or `about.md`. Publishing means copying
it into `releases/<run_id>/` as above, which is a deliberate act and not something
pressing Step does for you.

`runs/` is gitignored and has no retention policy — abandoned sessions accumulate, so
delete them yourself. Set `RUNS_DIR` to move the directory.

**Getting around.** Both the live session and the replay open on foot. Click the world to
take the mouse, WASD to walk, shift to run, escape to let go. Walk up to an agent and its
turn — private reasoning, public message, applied action, and the judge's verdict where
there is one — appears beside it. The `overview` button lifts you back out to the orbiting
camera, which is the better one for scrubbing a long run.

**No world in the browser?** The 3-D view needs WebGL, and the page says so plainly when
it is unavailable, with links to the trace and the monologue export. Note also that the
scene does not render under `next dev` at all (React strict mode double-mounts the canvas
and the GL context is lost) — use a production build to look at it.

---

## Troubleshooting

**`no such table: contracts`** — something imported the models without importing
`app.models.registry`. `create_all` only builds tables whose module has been imported;
`init_db` does this correctly, ad-hoc scripts must do it themselves.

**A sweep runs serially despite `concurrency: 4`** — expected on SQLite, which cannot take
concurrent write transactions. Use Postgres for a parallel sweep; the clamp is logged.

**`EnvVersionMismatch` on replay** — the cache was recorded against a different
`ENV_VERSION`. There is no repair: re-record, or replay against the matching environment.

**Every contract breaches** — the agents are committing to goods they do not hold. Real
models see their inventory and the registry in the brief; if this happens with real models
it is a finding worth writing down, not a bug.
