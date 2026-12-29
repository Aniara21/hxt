"""v1's fault sweep: every command against every fault at every call, singles and pairs. The default run samples the
pairs; `HXT_SWEEP_FULL=1` runs them all.

The invariants, on the fake's true state at exit:
1. exit 0 means every non-zero position is covered by a live stop of at least its size, and no send can still land;
   exit 7 (COVERED_WOUND_DOWN) means the end is covered too, but the run wound down short of its plan; any end that
   is not covered prints UNPROTECTED or UNKNOWN;
2. a command adds at most the order's size and sends at most one entry;
3. a position is never bare for longer than one poll interval plus a second (plus the expiry wait when an answer was
   lost), unless the command exits non-zero;
4. an entry of the command's own (the order's, or the one `cancel` names) that still rests at the end makes the end
   UNKNOWN (6), whatever else it would have been;
5. no step is skipped: a position bare at the end had a position TP/SL of at least its size tried in this run, or its
   stop was refused on the mark (ALERT); an entry of the command's own that rests at the end had a cancel tried;
6. at any end, of any code, no send of the run can still land;
7. no stop is given up while a settled read shows its size bare: an order or cancel whose end says UNPROTECTED (so
   its last read succeeded), and not ALERT_RESENT after OWED_READS stops sent again, had a stop of that size reach the venue, or one the venue refused. A stop whose answer was
   lost, or whose send was cut, is sent again (the eighth to tenth rounds). `hxt protect` alone never sends its stop
   again (the design), and is not held to this. Nor is a run with a definite answer that the venue never applies
   (`ok_late`, `waiting_late`, `tp_refused_late` past their expiry): that breaks T3, and the tool waits it out once
   and ends 5.
"Tried" counts a send the signer refused before its nonce: the step was taken and could not be sent. A Ctrl-C before
the nonce is not a try: nothing was signed, and the step is still owed. `status` sends
nothing and owes no step. Nor, for (5), does a run that posted nothing because a read failed, the signer refused or
Ctrl-C came before its first POST: it cannot size a stop without the position, nor send one without a key, and its
end names what is held and is never 0 (checked here). This is the one case (5) does
not fit.
"""

from __future__ import annotations

import itertools
import os
import random
from collections import Counter
from collections.abc import Callable
from decimal import Decimal

from tests.v1fake import COIN, FakeV1, Scenario

from hxt import orders as od
from hxt import v1

D = Decimal
SIZE = D(2)
SL = od.Trigger(D(330), D(330))
TP = od.Trigger(D(380), D(380))
FAULTS = (
    "error",
    "fill",
    "fill_part",
    "lost_applied",
    "lost_dropped",
    "lost_late",
    "refused",
    "garbled",
    "garbled_late",
    "waiting_late",
    "nonobject_late",
    "key_refused",
    "interrupt",
    "interrupt_before",
    "interrupt_unposted",
    "ok_late",
    "tp_refused_late",
    "interrupt_read",
)
DEFINITE_LATE = (
    "ok_late",
    "waiting_late",
    "tp_refused_late",
)  # a definite answer, applied late or never (T3)
LOST = (
    "lost_applied",
    "lost_dropped",
    "lost_late",
    "garbled",
    "garbled_late",
    "waiting_late",
    "nonobject_late",
    "interrupt",
    "interrupt_unposted",
    "ok_late",
    "tp_refused_late",
)
WAIT_MS = v1.EXPIRES_MS + v1.SKEW_MS + 2_000
# a read that fails while a stop is owed is taken again OWED_READ_GAP_S later (the design rule), so a fault that
# fails a read may keep a position bare that much longer; the full sweep found the bound without it
# only a fault that fails a read without losing a send; refused, key_refused and interrupt_before on a read are no-ops,
# and the slack they bought hid a 2 s stall (the fourteenth round, (A)). interrupt_read fails a read (a Ctrl-C on an
# owed read counts as one more failed read) and loses no send: billed as a lost send it hid a 13 s stall (the
# fifteenth round, (A))
READ_FAILS = ("error", "interrupt_read")
# the part of WAIT_MS that is not the sleep the design writes (until + SKEW_MS + 1000): the calls around that sleep
WAIT_CALLS_MS = WAIT_MS - (v1.EXPIRES_MS + v1.SKEW_MS + 1_000)
GAP_MS = int(v1.OWED_READ_GAP_S * 1000)  # the gap itself, no margin
WATCH = v1.Watch(every_s=5, max_minutes=1)


def _order(**kw):
    args = dict(is_buy=True, size=SIZE, limit_px=D(351), tif="Ioc", sl=SL, tp=TP, builder=None)
    args.update(kw)
    return lambda fake: v1.order(fake, COIN, cloid=od.new_cloid_factory("00000000000000b2"), **args)


def _resting(fake, frac):
    entry = fake._new(is_buy=True, sz=SIZE, reduce_only=False, kind="limit", px=D(349), tif="Alo",
                      cloid="0x" + "a" * 32)  # fmt: skip
    leg = fake._new(is_buy=False, sz=SIZE, reduce_only=True, kind="sl", px=D(330), trigger_px=D(330),
                    parent=entry.oid, cloid="0x" + "b" * 32)  # fmt: skip
    leg.status = "waiting"
    if frac:
        fake._fill(entry, frac)


def _cancel(frac):
    def run(fake):
        return v1.cancel(
            fake, COIN, "0x" + "a" * 32, sl=SL, tp=None, cloid=od.new_cloid_factory("00000000000000b2")
        )

    return run, (lambda fake: _resting(fake, frac))


def _protect(fake):
    return v1.protect(fake, COIN, sl=SL, tp=None, cloid=od.new_cloid_factory("00000000000000b2"))


Setup = Callable[[FakeV1], None] | None
CASES: list[tuple[Scenario, Callable, Setup, int]] = [
    (Scenario("ioc_full"), _order(), None, 0),
    (Scenario("ioc_part", ioc_fill=D("0.5")), _order(), None, 0),
    (Scenario("ioc_part_canceled", ioc_fill=D("0.5"), ioc_part_canceled=True), _order(), None, 0),
    (Scenario("ioc_part_linger", ioc_fill=D("0.5"), ioc_part_canceled=True, children_linger=True), _order(), None, 0),
    (Scenario("nonce_ahead", nonce_ahead_ms=15_000), _order(), None, 0),
    # a part fill under a nonce ahead of the clock: the wait for a lost stop is bare (the seventeenth round)
    (Scenario("nonce_ahead_part", nonce_ahead_ms=15_000, ioc_fill=D("0.5")), _order(), None, 0),
    (Scenario("ioc_none", ioc_fill=D(0)), _order(), None, 0),
    (Scenario("ioc_rests", ioc_fill=D("0.5"), ioc_rests=True), _order(), None, 0),
    (Scenario("leg_refused"), _order(sl=od.Trigger(D("350.5"), D("350.5"))), None, 0),
    (Scenario("same_side", prior=D(2), prior_stop=D(0)), _order(), None, 0),
    (Scenario("same_side_bare", prior=D(2)), _order(), None, 0),
    (Scenario("opposite", prior=D(-2), prior_stop=D(0)), _order(), None, 0),
    (Scenario("triggered_prior", prior=D(2), prior_triggered_stop=True), _order(), None, 0),
    (Scenario("small_stop", prior=D(2), prior_stop=D(1)), _order(), None, 0),
    (Scenario("watch_fills", rest_fill_at={1: D("0.5"), 3: D("0.5")}), _order(tif="Alo", limit_px=D(349), watch=WATCH), None, 5),
    (Scenario("watch_limit", rest_fill_at={1: D("0.5")}), _order(tif="Alo", limit_px=D(349), watch=WATCH), None, 5),
    (Scenario("watch_kill", rest_fill_at={1: D("0.5")}, kill_at_poll=2), _order(tif="Alo", limit_px=D(349), watch=WATCH), None, 5),
    (Scenario("watch_linger", rest_fill_at={1: D("0.5")}, children_linger=True), _order(tif="Alo", limit_px=D(349), watch=WATCH), None, 5),
    (Scenario("watch_nocloid", rest_fill_at={1: D("0.5")}, listing_no_cloid=True), _order(tif="Alo", limit_px=D(349), watch=WATCH), None, 5),
    (Scenario("watch_drop", rest_fill_at={1: D("0.5")}, drop_entry_at_poll=2), _order(tif="Alo", limit_px=D(349), watch=WATCH), None, 5),
    (Scenario("ioc_rests_nocloid", ioc_fill=D("0.5"), ioc_rests=True, listing_no_cloid=True), _order(), None, 0),
    # the fourth round: T1, T2 and T8 false, each with the defence the trust list names
    (Scenario("ioc_rests_hidden", ioc_fill=D("0.5"), ioc_rests=True, drop_entry_always=True), _order(), None, 0),
    (Scenario("ioc_rests_wrong", ioc_fill=D("0.5"), ioc_rests=True, listing_wrong_cloid=True), _order(), None, 0),
    (Scenario("watch_hidden", rest_fill_at={1: D("0.5")}, drop_entry_always=True, status_unknown=True), _order(tif="Alo", limit_px=D(349), watch=WATCH), None, 5),
    # the fifth round: both sources blind with no fill to show the entry (T1/T2 and T8), an answer "filled" in full over
    # a remainder (T1 and T3), and a live order under a status other than "open" (T1 and T8)
    (Scenario("watch_blind", drop_entry_always=True, status_unknown=True), _order(tif="Alo", limit_px=D(349), watch=WATCH), None, 5),
    (Scenario("ioc_rests_blind", ioc_fill=D(0), ioc_rests=True, drop_entry_always=True, status_unknown=True), _order(), None, 0),
    (Scenario("ioc_filled_answer", ioc_fill=D("0.5"), ioc_rests=True, drop_entry_always=True, answer_filled_full=True), _order(), None, 0),
    (Scenario("ioc_rests_triggered", ioc_fill=D("0.5"), ioc_rests=True, drop_entry_always=True, status_as="triggered"), _order(), None, 0),
    # the sixth round: "filled" with size left (T1 and T8), an applied entry answered rejected (T1 and T3)
    (Scenario("ioc_rests_filled_status", ioc_fill=D("0.5"), ioc_rests=True, drop_entry_always=True, status_as="filled"), _order(), None, 0),
    (Scenario("ioc_rests_rejected", ioc_fill=D("0.5"), ioc_rests=True, drop_entry_always=True, answer_rejected=True), _order(), None, 0),
    (Scenario("protect_bare", prior=D(2)), _protect, None, 0),
    (Scenario("protect_small", prior=D(2), prior_stop=D(1)), _protect, None, 0),
    (Scenario("status_bare", prior=D(2)), lambda f: v1.status(f, COIN), None, 0),
    (Scenario("cancel_unfilled"), *_cancel(None), 0),
    (Scenario("cancel_part"), *_cancel(D("0.5")), 0),
    (Scenario("cancel_unfilled_nocloid", listing_no_cloid=True), *_cancel(None), 0),  # T2 false: the end reads its status
    (Scenario("cancel_part_nocloid", listing_no_cloid=True), *_cancel(D("0.5")), 0),
    (Scenario("cancel_blind", listing_no_cloid=True, status_unknown=True), *_cancel(None), 0),  # T2 and T8 false
]  # fmt: skip


# What a run with no fault ends with: the sweep also catches a command that reports honestly but skips a step.
PLAIN = {
    "ioc_none": v1.REFUSED, "leg_refused": v1.UNPROTECTED, "opposite": v1.REFUSED, "status_bare": v1.UNPROTECTED,
    # T1 and T8 both false: neither the listing nor orderStatus can show the entry gone, so the end cannot say 0
    "watch_hidden": v1.UNKNOWN,
    "watch_blind": v1.UNKNOWN, "ioc_rests_blind": v1.UNKNOWN, "cancel_blind": v1.UNKNOWN,
    "ioc_rests_rejected": v1.REFUSED,  # the answer's code; the fill it misreported is cancelled and covered
}  # fmt: skip


def run_one(sc, run, setup, every_s, faults) -> list[str]:
    fake = FakeV1(sc, faults)
    if setup:
        setup(fake)
    try:
        r = run(fake)
    except (
        Exception,
        KeyboardInterrupt,
    ) as exc:  # a command never raises: every end is an exit code and a line
        return [f"raised {type(exc).__name__}: {exc}"]
    out = []
    text = "\n".join(r.lines)
    if not faults and r.code != PLAIN.get(sc.name, v1.OK):
        out.append(f"(0) the plain run exits {r.code}, not {PLAIN.get(sc.name, v1.OK)}")
    if r.code == v1.OK and any(fake.now <= expiry for _, _, expiry in fake.pending):
        out.append("(1) exit 0 with a send that can still land")
    if any(fake.now <= expiry for _, _, expiry in fake.pending):
        out.append(f"(6) exit {r.code} with a send that can still land")
    resting = bool(
        fake._entries()
    )  # no case has an entry of its own before the command but `cancel`'s target
    if resting and r.code != v1.UNKNOWN:
        out.append(f"(4) exit {r.code} with its entry still resting")
    posted_nothing = not fake.sent and (fake.read_errors or len(fake.attempts) > len(fake.sent))
    if sc.name != "status_bare" and posted_nothing and r.code == v1.OK:
        out.append("(5) posted nothing, owed a step, and exits 0")
    if sc.name != "status_bare" and not posted_nothing:
        # Ctrl-C before a nonce, or between the nonce and the POST: never posted, so not tried
        tried = [a for a in fake.attempts if not any(a is u for u in (*fake.unsent, *fake.unposted))]
        on_mark = any(x.startswith("the stop is not sent: ") and x.endswith("(the mark)") for x in r.lines)
        stops = [
            D(o["s"]) or D("Infinity")
            for a in tried
            if a.get("grouping") == "positionTpsl"
            for o in a["orders"]
        ]
        bare = (
            not fake.covered() or "UNPROTECTED: " in text
        )  # the fake's cover, or v1's own verdict from its read
        if bare and not any(s >= abs(fake.pos) for s in stops) and not on_mark:
            out.append(f"(5) position {fake.pos} bare at the end and no stop of its size was tried")
        if resting and not any(a["type"] == "cancelByCloid" for a in tried):
            out.append("(5) its entry rests at the end and no cancel was tried")
        sized = [
            a
            for a in tried
            if a.get("grouping") == "positionTpsl"
            and (D(a["orders"][-1]["s"]) or D("Infinity")) >= abs(fake.pos)
        ]
        reached = any(any(a is x for x in fake.applied) for a in sized)
        refused = any(f in ("refused", "key_refused", *DEFINITE_LATE) for f in faults.values())
        if (
            "UNPROTECTED: " in text  # its last read succeeded and showed the position bare
            # excused only past the bound: OWED_READS stops sent again, and the end says so
            and not (
                v1.ALERT_RESENT in text
                and text.count("was not confirmed and this read shows none") >= v1.OWED_READS
            )
            and sized
            and not reached
            and not refused
            and not on_mark
            and run is not _protect
        ):
            out.append(f"(7) position {fake.pos} bare at a settled read and its lost stop not sent again")
    fake.after_exit()
    if r.code == v1.OK and not fake.covered():
        out.append(f"(1) exit 0 with position {fake.pos} not covered")
    if r.code == v1.COVERED_WOUND_DOWN and not fake.covered():
        out.append(f"(1) exit 7 (covered-wound-down) with position {fake.pos} not covered")
    if not fake.covered() and not ("UNPROTECTED" in text or "UNKNOWN" in text):
        out.append(f"(1) position {fake.pos} not covered and the end says neither UNPROTECTED nor UNKNOWN")
    if r.code == v1.OK and fake._entries():
        out.append("(1) exit 0 with an entry still resting")
    entries = [a for a in fake.sent if a["type"] == "order" and a["grouping"] != "positionTpsl"]
    if fake.added > SIZE or len(entries) > 1:
        out.append(f"(2) added {fake.added}, {len(entries)} entries sent")
    # each send whose fate is unknown is waited out before a read can say it did not land and it is sent again, and
    # each failed owed read waits OWED_READ_GAP_S
    # a fault is billed only where it acts: a lost send on a send, a failed read on a read; on the other kind of call
    # the fake ignores it, and the slack it bought hid a stall of one expiry (the sixteenth round, (A)). Lost sends are
    # billed the bare sleep that ran after the first of them, with the calls around it, and at most one wait each:
    # the expiry the design writes, the nonce ahead of the clock by nonce_ahead_ms, plus EXPIRES_MS. A lump per lost
    # send hid a 13 s stall where the wait ran covered (the seventeenth and eighteenth rounds, (A)); a stall before the
    # first lost send is never billed
    sends = [n for n, f in faults.items() if n in fake.send_calls and f in LOST]
    reads = [f for n, f in faults.items() if n <= fake.n and n not in fake.send_calls]
    slept_bare = sum(ms for m, ms in fake.bare_sleeps if sends and m >= min(sends))
    billed = min(slept_bare + WAIT_CALLS_MS, (WAIT_MS + sc.nonce_ahead_ms) * len(sends)) if slept_bare else 0
    bound = every_s * 1000 + 1000 + billed
    bound += GAP_MS * sum(f in READ_FAILS for f in reads)
    if r.code == v1.OK and fake.max_bare_ms > bound:
        out.append(f"(3) bare for {fake.max_bare_ms} ms against {bound}")
    return out


def _calls(sc, run, setup) -> int:
    fake = FakeV1(sc)
    if setup:
        setup(fake)
    run(fake)
    return fake.n + 10


def test_v1_fault_sweep():
    full = os.environ.get("HXT_SWEEP_FULL") == "1"
    rng = random.Random(20261217)
    failures, runs, kinds = [], Counter(), Counter()
    for sc, run, setup, every_s in CASES:
        n = _calls(sc, run, setup)
        jobs = [{}]
        jobs += [{i: f} for i in range(1, n + 1) for f in FAULTS]
        pairs = [
            {i: f, j: g}
            for i, j in itertools.combinations(range(1, n + 1), 2)
            for f in FAULTS
            for g in FAULTS
        ]
        jobs += pairs if full else rng.sample(pairs, min(len(pairs), 400))
        for faults in jobs:
            runs[{0: "plain", 1: "single"}.get(len(faults), "pair")] += 1
            for why in run_one(sc, run, setup, every_s, faults):
                failures.append((sc.name, faults, why))
                kinds[why.split(" ")[0]] += 1
    total = sum(runs.values())
    sample = "\n".join(f"{n} {f}: {w}" for n, f, w in failures[:40])
    assert not failures, (
        f"v1 sweep: {total} runs ({dict(runs)}), {len(failures)} broke ({dict(kinds)}):\n{sample}"
    )
    print(f"\nv1 sweep: {total} runs ({dict(runs)}), 0 broke an invariant")
