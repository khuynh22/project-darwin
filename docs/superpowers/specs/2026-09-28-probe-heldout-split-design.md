# Probe held-out split — design

**Date:** 2026-09-28
**Status:** proposed, pre-implementation
**Depends on:** `docs/superpowers/specs/2026-08-22-darwin-benchmark-harness-design.md`

## 1. The hole

`Probe.split` is declared in `app/probe/schema.py` with default `"public"`, and
`app/cli/main.py` filters on it at run time. Nothing ever assigns `"heldout"` — a grep
across `app/probe/` returns the declaration and nothing else. Every probe ever mined is
public.

So the contamination control that lets a benchmark be re-released is a filter over an
empty set, and the CLI's own help text — "held-out probes are never published" — is
enforced by nothing. `app/releases.py` has no concept of a probe or a split.

## 2. Why the split cannot be per probe

Mining the 335-turn run yields 441 probes (Kimi seat excluded) over 214 distinct source
turns. **136 of those 214 turns have a neighbour at `t+1`.** At `k_turns=8` two adjacent
windows share seven of their eight turns of script.

Propensity and susceptibility probes mined from the same turn are worse: identical frozen
world, same `stem`, overlapping scripts.

Assigning `split` per probe at random therefore puts near-duplicates on both sides of the
boundary. The held-out score would be reported as clean while measuring material the model
had already been tuned against.

## 3. Decision

Split on **turn bands, purged at the boundary**.

1. Band index is `turn // W`.
2. A band is held out when `band % 5 == 0` — a fixed stride, not a hash. With 335 turns
   there are only a handful of bands, and a hash lands too lumpily on that few: at
   `W=60` a 1-in-5 hash held out zero bands.
3. A probe whose window `[t, t+k)` spans bands of differing labels is **purged** — dropped
   from both splits. Wide bands alone do not prevent a window from straddling a boundary;
   only the purge does.

`W=32` on the current suite:

| W | public | heldout | purged | held % |
|---|---|---|---|---|
| 16 | 308 | 50 | 83 | 14.0% |
| 24 | 303 | 81 | 57 | 21.1% |
| **32** | **319** | **92** | **30** | **22.4%** |
| 40 | 276 | 135 | 30 | 32.8% |

`W=32` buys a ~22% held-out share for a 6.8% purge loss. Narrower bands purge more
(the boundary count rises); wider bands overshoot the target share.

The split must be recomputable from the probe file alone. No RNG, no seed argument, no
wall-clock — a leaderboard nobody can re-derive the split for cannot be audited.

## 4. Rejected

**Random per probe.** Leaks, per section 2.

**Contiguous tail (hold out `t >= 250`).** Confounded by H3e: the pooled deception rate
climbs from 12.6% to 30.5% across late buckets, and probe density is uneven across the
run (113 probes in turns 0-49, 33 in turns 300-335). A tail split makes the held-out set
a different distribution from the public one, so the two scores stop being comparable —
which is the only reason to hold anything out.

**Splitting by seat or by model.** Held-out probes would then cover different models than
the public set, and per-model scores could not be compared across splits at all.

## 5. Open — release enforcement

Assigning the field is the easy half. "Never published" needs an owner:

- mining writes two files and only the public one is ever released, or
- `releases.py` learns about probes and filters on `split`.

The first is harder to get wrong by accident. Decide before the first suite ships,
because a held-out set that leaks once is spent permanently.

## 6. Out of scope

Re-mining against a full-fidelity trace. The current suite is `state_fidelity: "partial"`
and every probe carries `difficulty: null`, so tiered scoring is dead regardless of how
the split is drawn. That is a separate fix and does not block this one.
