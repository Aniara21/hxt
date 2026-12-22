"""The exit-5 split (the design rule).

Exit 5 (UNPROTECTED) used to mean two things in v1's `--watch`: a position with no live stop over all of it, and a
run that wound down while a stop still rested on the whole position (a protect step that did not end covered, so the
watch could not run, the rest of the order cancelled). A supervisor keying on the exit code could not tell them
apart. They now carry different codes: UNPROTECTED stays 5, and "covered but wound down" is COVERED_WOUND_DOWN (7).

The seam is v1's end(): the final read decides. A wind-down told "if this ends covered it is a degraded outcome"
returns 7 when the end is covered and 5 when it is bare. The split is v1 only. The pegged engine (experimental) is
left cautious at HELD_ALERT (5) for the analogous case: it would classify 7 from its ledger, not a live venue read
of the kept legs, so a 7 there could be a false "protected" (an outside review).
"""

from __future__ import annotations

from decimal import Decimal as D

from tests.v1fake import COIN, FakeV1, Scenario

from hxt import cli, v1
from hxt import orders as od
from hxt.peg import End

SL = od.Trigger(D(330), D(330))  # a market stop under the mark of 350
TP = od.Trigger(D(380), D(380))
WATCH = v1.Watch(every_s=5, max_minutes=1)


def _ids(tag: str):
    return od.new_cloid_factory(tag)


# --- v1: the end() seam ------------------------------------------------------------------------------------------


def test_the_new_code_is_a_distinct_value():
    assert v1.COVERED_WOUND_DOWN == 7
    assert len({v1.OK, v1.REFUSED, v1.UNPROTECTED, v1.UNKNOWN, v1.COVERED_WOUND_DOWN}) == 5


def test_end_keeps_the_new_code_when_covered_and_falls_to_5_when_bare():
    """end(code_if_covered=COVERED_WOUND_DOWN): 7 when the final read is covered, 5 when it is bare."""
    covered = FakeV1(Scenario("covered", prior=D(2), prior_stop=D(0)))
    run = v1._Run(covered, COIN)
    run.book()
    assert run.end(v1.COVERED_WOUND_DOWN).code == v1.COVERED_WOUND_DOWN

    bare = FakeV1(Scenario("bare", prior=D(2)))
    run = v1._Run(bare, COIN)
    run.book()
    assert run.end(v1.COVERED_WOUND_DOWN).code == v1.UNPROTECTED


# --- v1: the watch end to end ------------------------------------------------------------------------------------


def _protect_send_call(sc: Scenario) -> int:
    """The venue call number of the first position-stop send in a plain run of this scenario."""
    fake = FakeV1(sc)
    v1.order(
        fake, COIN, is_buy=True, size=D(2), limit_px=D(349), tif="Alo", sl=SL, tp=TP, builder=None,
        cloid=_ids("00000000000000c3"), watch=WATCH,
    )  # fmt: skip
    sends = sorted(fake.send_calls)
    for k, a in enumerate(fake.sent):
        if a.get("grouping") == "positionTpsl":
            return sends[k]
    raise AssertionError("no position stop was sent in the plain run")


def test_a_watch_that_winds_down_with_a_stop_resting_exits_7_not_5():
    """The entry fills in full; the watch's protect is lost and never lands, so the watch cannot go on and winds
    down; the wind-down's own stop lands, so a stop rests on the whole position at the end: COVERED_WOUND_DOWN."""
    sc = Scenario("watch_covered_wound_down", rest_fill_at={1: D(1)})
    call = _protect_send_call(sc)
    fake = FakeV1(sc, {call: "lost_dropped"})
    r = v1.order(
        fake, COIN, is_buy=True, size=D(2), limit_px=D(349), tif="Alo", sl=SL, tp=TP, builder=None,
        cloid=_ids("00000000000000c3"), watch=WATCH,
    )  # fmt: skip
    fake.after_exit()
    assert fake.covered(), "\n".join(r.lines)
    assert r.code == v1.COVERED_WOUND_DOWN, "\n".join(r.lines)


# --- the cli exit map --------------------------------------------------------------------------------------------


def test_the_exit_map_covers_every_end_and_7_is_v1_only():
    assert set(cli.EXIT) == set(End)
    assert cli.EXIT[End.HELD_ALERT] == 5  # the exposed end keeps 5
    assert 7 not in cli.EXIT.values()  # 7 is v1's `order --watch` code, returned directly, not a peg End
    assert len(set(cli.EXIT.values())) == len(cli.EXIT)  # no two ends share a code
    # peg is intentionally not split: see this module's docstring and peg.py's hold-and-alert branch
    assert not hasattr(End, "COVERED_WOUND_DOWN")
