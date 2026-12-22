"""Fault injection over the pegged engine. Every scenario is run once plain, then with every single fault at every
call index, then with pairs of faults on the scenarios where a bracket or a wind-down carries the money (every pair
when there are few, else a fixed-seed sample). After every step the invariants are checked against the simulated
venue's true state (faultsim.SimVenue), never against what the engine believes:

  (i)   entry exposure, filled plus still working, never exceeds the plan's size;
  (ii)  at most one bracket's legs are live at the end of a step;
  (iii) every order the venue received passed the guard, except a reduce-only position bracket after the market
        stopped, sent at most 1 + bracket_retries times for one true position;
  (iv)  a run that ends done, partial_bracketed or flattened leaves no live order but its kept bracket, and a live
        stop over the whole position;
  (v)   any other end names every live order it does not keep; when it leaves the position without a live stop,
        it has tried a bracket since the position last changed and says so in so many words (unless the engine's
        last position read failed: then it cannot know, and a bare "check the book" will do); and it alerts;
  (vi)  the run ends by its time limit plus its wind-down, with a bounded number of sends;
  (vii) while the run goes on, the position is never without a live stop over all of it for more than
        SETTLE_STEPS + 2 steps in a row.

A done end also needs the position at the plan's size, or a take-profit or stop that truly traded.

Run directly (`python -m pytest tests/test_fault_sweep.py -s`) it prints the counts."""

from __future__ import annotations

import itertools
import os
import random
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal as D

import pytest
from tests.faultsim import FAULTS, SimVenue

from hxt import orders as od
from hxt.peg import SETTLE_STEPS, End, HoldAndAlert, PeggedEntry, PegPlan

BRACKET = od.Bracket(tp=od.Trigger(D(200), D(200)), sl=od.Trigger(D(170), D(169)))
SIZE = D(2)
RETRIES = 2
STEPS = 14  # the time limit, in steps
MAX_SENDS = 40
#: Pairs per scenario: a fixed-seed sample by default; every pair with HXT_SWEEP_FULL=1 (about 100,000 runs).
PAIR_SAMPLE = None if os.environ.get("HXT_SWEEP_FULL") == "1" else 1500
SEED = 20261217

#: Words an end must use when it leaves a position without a live stop over all of it.
UNPROTECTED = (
    "without a bracket",
    "not confirmed",
    "may have no stop",
    "covers only",
    "held without",
    "no bracket for the difference",
)
#: Steps in a row a position may go without a live stop while the run goes on (the engine waits SETTLE_STEPS for
#: a position that lags a fired leg, then replaces the bracket).
BARE_STEPS = SETTLE_STEPS + 2


@dataclass(frozen=True)
class Scenario:
    name: str
    events: dict[int, Callable[[SimVenue], None]]  # before step n
    expire_at: int | None = None  # the time limit or Ctrl-C, before step n
    pairs: bool = False


def fill(v: SimVenue) -> None:
    v.fill_entry(half=False)


def half(v: SimVenue) -> None:
    v.fill_entry(half=True)


def reprice(v: SimVenue) -> None:
    v.move("186.25", bid="186.20", ask="186.30")


def tp_hit(v: SimVenue) -> None:
    v.move("200.5")


def sl_hit(v: SimVenue) -> None:
    v.move("169.5")


def halt(v: SimVenue) -> None:
    v.halted = True


def kill(v: SimVenue) -> None:
    v.kill_set = True


SCENARIOS = [
    Scenario("fill", {2: fill}),
    Scenario("partial_then_fill", {1: half, 3: fill}, pairs=True),
    Scenario("reprice_then_fill", {1: reprice, 4: fill}),
    Scenario("take_profit_hit", {1: half, 2: tp_hit}, pairs=True),
    Scenario("stop_hit", {1: half, 2: sl_hit}, pairs=True),
    Scenario("partial_reprice_then_tp", {1: half, 3: reprice, 5: tp_hit}, pairs=True),
    Scenario("expire_by_time", {1: half}, expire_at=4, pairs=True),
    Scenario("partial_rests_long", {1: half}, expire_at=12, pairs=True),
    Scenario("ctrl_c", {1: half}, expire_at=2, pairs=True),
    Scenario("status_stop", {1: half, 3: halt}, pairs=True),
    Scenario("kill_switch", {1: half, 3: kill}, pairs=True),
]


def run(sc: Scenario, faults: dict[int, str]) -> tuple[SimVenue, PeggedEntry | None, list[str]]:
    """One run; returns the venue, the engine and the invariants it broke (empty when none)."""
    v = SimVenue(faults)
    alerts: list[str] = []
    try:
        e = PeggedEntry(
            plan=PegPlan(coin="xyz:TSLA", is_buy=True, total_size=SIZE, bracket=BRACKET,
                         on_bracket_failure=HoldAndAlert(), bracket_retries=RETRIES),
            venue=v, builder=None, cloid=od.new_cloid_factory("00000000000000cc"), alert=alerts.append, kill=v.kill,
        )  # fmt: skip
    except Exception:
        return v, None, [] if not v.posts else ["sent before the engine started"]
    e.alerts = alerts  # type: ignore[attr-defined]
    broken: list[str] = []
    bare = 0
    for n in range(STEPS + 1):
        if sc.expire_at == n or n == STEPS:
            e.expire("the time limit passed" if n == STEPS or sc.name != "ctrl_c" else "interrupted")
        else:
            if n in sc.events:
                sc.events[n](v)
            e.step()
        broken += per_step(v)
        if e.end is not None:
            break
        bare = bare + 1 if not v.stop_covers() else 0
        if bare == BARE_STEPS + 1:
            broken.append(
                f"(vii) position {v.s.pos} without a live stop for {bare} steps while the run goes on"
            )
    broken += at_end(v, e)
    return v, e, broken


def per_step(v: SimVenue) -> list[str]:
    out = []
    if v.max_exposure > SIZE:
        out.append(f"(i) entry exposure {v.max_exposure} above {SIZE}")
    if len(v.live_bracket_posts()) > 1:
        out.append(f"(ii) {len(v.live_bracket_posts())} brackets live")
    return out


def at_end(v: SimVenue, e: PeggedEntry) -> list[str]:
    out = []
    if e.end is None:
        out.append("(vi) no end after the time limit")
        return out
    if len(v.posts) > MAX_SENDS:
        out.append(f"(vi) {len(v.posts)} sends")
    stopped_brackets = Counter(p.pos for p in v.posts if p.after_stop and p.action["type"] == "order")
    if any(n > 1 + RETRIES for n in stopped_brackets.values()):
        out.append(f"(iii) brackets after the stop per position: {dict(stopped_brackets)}")
    kept = set(e._bracket[0]) if e._bracket else set()
    said = " ".join(e.log[-1:] + e.alerts[-1:])
    unnamed = [o.cloid for o in v.live() if o.cloid not in kept and o.cloid not in said]
    clean = e.end in (End.DONE, End.PARTIAL_BRACKETED, End.FLATTENED)
    if clean:
        if [o for o in v.live() if o.cloid not in kept]:
            out.append(f"(iv) {e.end.value} with live orders it does not keep: {unnamed or 'named'}")
        if not v.stop_covers():
            out.append(f"(iv) {e.end.value} with position {v.s.pos} and no live stop over it")
    else:
        if unnamed:
            out.append(f"(v) {e.end.value} with live orders it does not name: {unnamed}")
        named = any(w in said for w in UNPROTECTED) or (v.blind_at_end() and "check the book" in said)
        if not v.stop_covers() and not v.blind_at_end() and not v.bracket_tried_since_the_position_changed():
            out.append(f"(v) {e.end.value} with position {v.s.pos} and no bracket tried for it")
        if not v.stop_covers() and not named:
            out.append(f"(v) {e.end.value} with position {v.s.pos} unprotected and not said: {said[:200]}")
        if not e.alerts:
            out.append(f"(v) {e.end.value} without an alert")
    if e.end is End.DONE and v.s.pos != SIZE and not (v.s.pos < SIZE and v.fired()):
        out.append(f"(iv) done with position {v.s.pos} and no take-profit or stop that traded")
    return out


def cases(sc: Scenario, calls: int, rng: random.Random) -> list[dict[int, str]]:
    faulty = [f for f in FAULTS if f != "plain"]
    singles = [{k: f} for k in range(calls + 2) for f in faulty]
    if not sc.pairs:
        return singles
    pairs = [
        {k1: f1, k2: f2}
        for k1, k2 in itertools.combinations(range(calls + 2), 2)
        for f1 in faulty
        for f2 in faulty
    ]
    if PAIR_SAMPLE is not None and len(pairs) > PAIR_SAMPLE:
        pairs = rng.sample(pairs, PAIR_SAMPLE)
    return singles + pairs


def sweep() -> tuple[Counter, list[tuple[str, dict[int, str], list[str]]]]:
    rng = random.Random(SEED)
    counts: Counter = Counter()
    failures = []
    for sc in SCENARIOS:
        v, _, broken = run(sc, {})
        counts[(sc.name, "plain")] += 1
        if broken:
            failures.append((sc.name, {}, broken))
        for faults in cases(sc, len(v.calls), rng):
            _, _, broken = run(sc, faults)
            counts[(sc.name, "single" if len(faults) == 1 else "pair")] += 1
            if broken:
                failures.append((sc.name, faults, broken))
    return counts, failures


@pytest.mark.parametrize("sc", SCENARIOS, ids=[s.name for s in SCENARIOS])
def test_each_scenario_holds_the_invariants_without_faults(sc):
    _, e, broken = run(sc, {})
    assert e is not None and e.end is not None and broken == [], broken


def test_no_single_or_sampled_pair_of_faults_breaks_an_invariant(capsys):
    counts, failures = sweep()
    total = sum(counts.values())
    by_kind = Counter(k for (_, k) in counts.elements())
    kinds = Counter(b.split(")")[0] + ")" for _, _, bs in failures for b in bs)
    failed_by = Counter({0: "plain", 1: "single"}.get(len(f), "pair") for _, f, _ in failures)
    with capsys.disabled():
        print(
            f"\nfault sweep: {total} runs ({dict(by_kind)}), {len(failures)} broke an invariant ({dict(failed_by)}): {dict(kinds)}"
        )
    shown = "\n".join(f"{name} {faults}: {broken}" for name, faults, broken in failures[:15])
    assert not failures, f"{len(failures)} of {total} runs broke an invariant:\n{shown}"
