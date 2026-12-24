"""The findings on v1 (an exhaustive probe), as tests:
L1. Ctrl-C during the entry's own send is not wound down: no protect, no cancel, the entry left resting;
    beside it, a second Ctrl-C inside the wind-down skips the cancel (L1b);
L2. a refusal inside the wind-down's cancel ends without checking the entry gone. A refusal at the watch's own
    cancel goes to the order's wind-down, which tries the cancel once more (the refused one was never posted); a
    refusal there too leaves through the command's refusal end, which did not read the entry gone;
L3. one lost read after the entry has filled ends UNKNOWN with the position bare and no stop tried: the watch gives a
    failed poll three tries, the path without it gave the read one."""

from __future__ import annotations

from decimal import Decimal

import pytest
from tests.test_v1_final_round import WATCH, order, text
from tests.v1fake import FakeV1, Scenario

from hxt import v1

D = Decimal
ALO = dict(tif="Alo", limit_px=D(349), watch=WATCH)
CASES = {
    "ioc_rests": (Scenario("ioc_rests", ioc_fill=D("0.5"), ioc_rests=True), {}),
    "watch_fills": (Scenario("watch_fills", rest_fill_at={1: D("0.5"), 3: D("0.5")}), ALO),
    "watch_limit": (Scenario("watch_limit", rest_fill_at={1: D("0.5")}), ALO),
    "watch_kill": (Scenario("watch_kill", rest_fill_at={1: D("0.5")}, kill_at_poll=2), ALO),
    "watch_linger": (Scenario("watch_linger", rest_fill_at={1: D("0.5")}, children_linger=True), ALO),
}


def call_of(sc, kw, faults, pick, k=0):
    """The call number of the k-th send (from 0) that `pick` accepts, in a run with `faults`; None if there is none."""
    fake = FakeV1(sc, faults)
    seen = []
    real = fake.send

    def send(action, expires_in_ms):
        if pick(action):
            seen.append(fake.n + 1)
        return real(action, expires_in_ms)

    fake.send = send
    order(fake, **kw)
    return seen[k] if len(seen) > k else None


def is_entry(a):
    return a["type"] == "order" and a["grouping"] != "positionTpsl"


def is_protect(a):
    return a["type"] == "order" and a["grouping"] == "positionTpsl"


def is_cancel(a):
    return a["type"] == "cancelByCloid"


def wound_down(fake, r):
    """Nothing of the order's own is left: covered, its entry gone or the end UNKNOWN, nothing that can still land."""
    assert fake.covered() or r.code != v1.OK
    assert not fake._entries() or r.code == v1.UNKNOWN
    assert not [p for p in fake.pending if fake.now <= p[2]]


@pytest.mark.parametrize("name", list(CASES))
def test_l1_ctrl_c_during_the_entrys_send_is_wound_down(name):
    sc, kw = CASES[name]
    faults = {call_of(sc, kw, {}, is_entry): "interrupt"}
    fake = FakeV1(sc, faults)
    r = order(fake, **kw)
    assert "interrupted" in text(r)
    assert any(is_cancel(a) for a in fake.sent)  # the entry landed and rests: it is cancelled
    assert not fake._entries() and fake.covered() and r.code == v1.OK
    wound_down(fake, r)


def test_l1b_a_second_ctrl_c_on_the_wind_downs_protect_still_cancels():
    sc, kw = CASES["ioc_rests"]
    first = call_of(sc, kw, {}, is_entry)
    second = call_of(sc, kw, {first: "interrupt"}, is_protect)
    assert second is not None, "the wind-down after the entry's Ctrl-C sends no protect"
    fake = FakeV1(sc, {first: "interrupt", second: "interrupt"})
    r = order(fake, **kw)
    assert any(is_cancel(a) for a in fake.sent) and not fake._entries()
    wound_down(fake, r)


@pytest.mark.parametrize("name", ["watch_kill", "watch_limit"])
def test_l2_a_refusal_at_the_wind_downs_cancel_ends_unknown_with_the_entry_resting(name):
    sc, kw = CASES[name]
    first = call_of(sc, kw, {}, is_cancel)
    second = call_of(sc, kw, {first: "key_refused"}, is_cancel, k=1)
    fake = FakeV1(sc, {first: "key_refused", second: "key_refused"})
    r = order(fake, **kw)
    assert fake._entries() and r.code == v1.UNKNOWN and "may still rest" in text(r)


@pytest.mark.parametrize("name", ["ioc_part", "ioc_rests"])
def test_l3_a_lost_read_after_a_fill_does_not_leave_the_position_bare(name):
    sc = {
        "ioc_part": Scenario("ioc_part", ioc_fill=D("0.5")),
        "ioc_rests": Scenario("ioc_rests", ioc_fill=D("0.5"), ioc_rests=True),
    }[name]
    entry = call_of(sc, {}, {}, is_entry)
    fake = FakeV1(sc, {entry + 1: "error"})  # the read right after the entry's answer
    r = order(fake)
    assert "lost" in text(r) and any(is_protect(a) for a in fake.attempts)
    assert fake.covered() and not fake._entries() and r.code == v1.OK
    wound_down(fake, r)
