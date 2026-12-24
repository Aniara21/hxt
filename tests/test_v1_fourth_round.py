"""The fourth round of checks on v1, its findings as tests. Each names the
trust-list assumption it needs broken (T1 to T12 in v1.py), or "inside the list"."""

from __future__ import annotations

from decimal import Decimal

import pytest
from tests.test_v1_final_round import SL, order, text
from tests.test_v1_interrupts import call_of, is_cancel, is_entry, is_protect
from tests.v1fake import FakeV1, Scenario

from hxt import orders as od
from hxt import v1

COIN = "xyz:TSLA"
HALF = Decimal("0.5")


def _can_land(fake):
    return [p for p in fake.pending if fake.now <= p[2]]


# --- A, A', C2: order without --watch skips the cancel on a listing that does not show the entry (T1, T2) --------


@pytest.mark.parametrize(
    "flags",
    [
        {"drop_entry_always": True},  # A: T1 false on every read
        {"listing_wrong_cloid": True},  # C2 needs a lost answer too; with an oid known the oid matches
    ],
)
def test_a_an_ioc_whose_remainder_rests_unlisted_is_cancelled(flags):
    sc = Scenario("ioc_rests_hidden", ioc_fill=HALF, ioc_rests=True, **flags)
    fake = FakeV1(sc)
    r = order(fake)
    assert any(is_cancel(a) for a in fake.sent) and not fake._entries(), text(r)


def test_c2_a_lost_entry_answer_and_a_listing_under_another_client_id_is_cancelled():
    sc = Scenario("ioc_rests_wrong", ioc_fill=HALF, ioc_rests=True, listing_wrong_cloid=True)
    at = call_of(sc, {}, {}, is_entry)
    fake = FakeV1(sc, {at: "lost_applied"})
    r = order(fake)
    assert any(is_cancel(a) for a in fake.sent) and not fake._entries(), text(r)


def test_unknown_oid_for_a_hidden_entry_counts_as_open():
    sc = Scenario(
        "ioc_rests_unknown", ioc_fill=HALF, ioc_rests=True, drop_entry_always=True, status_unknown=True
    )
    fake = FakeV1(sc)
    r = order(fake)
    assert any(is_cancel(a) for a in fake.sent) and not fake._entries(), text(r)


def test_a_watch_whose_listing_never_shows_the_entry_cancels_it():
    sc = Scenario("watch_hidden", rest_fill_at={1: HALF}, drop_entry_always=True, status_unknown=True)
    fake = FakeV1(sc)
    r = order(fake, tif="Alo", limit_px=Decimal(349), watch=v1.Watch(every_s=5, max_minutes=1))
    assert any(is_cancel(a) for a in fake.sent) and not fake._entries(), text(r)


# --- D: a stop leg refused and another accepted in one answer (inside the list) ----------------------------------


def test_d_an_accepted_stop_beside_a_refused_leg_is_waited_out():
    sc = Scenario("ioc_part", ioc_fill=HALF)
    at = call_of(sc, {}, {}, is_protect)
    fake = FakeV1(sc, {at: "tp_refused_late"})
    r = order(fake)
    assert not _can_land(fake), text(r)


# --- a cancel answered success, then every read fails (inside the list) ------------------------------------------


def test_a_cancel_answered_success_is_waited_out_when_the_reads_fail():
    from tests import test_v1_sweep as sw

    sc = Scenario("cancel_unfilled")
    run, setup = sw._cancel(None)
    probe = FakeV1(sc)
    setup(probe)
    seen, real = [], probe.send

    def send(action, expires_in_ms):
        if is_cancel(action):
            seen.append(probe.n + 1)
        return real(action, expires_in_ms)

    probe.send = send
    run(probe)
    at = seen[0]
    fake = FakeV1(sc, {at: "ok_late", **{k: "error" for k in range(at + 1, at + 12)}})
    setup(fake)
    r = run(fake)
    assert r.code == v1.UNKNOWN and not _can_land(fake), text(r)


# --- a second Ctrl-C during the command's own Ctrl-C end (inside the list) ----------------------------------------


def _no_raise(f):
    try:
        return f()
    except KeyboardInterrupt:
        pytest.fail("a second Ctrl-C escaped the command: no exit code")


def test_a_second_ctrl_c_during_the_ctrl_c_end_still_ends_with_a_code():
    sc = Scenario("ioc_full")
    at = call_of(sc, {}, {}, is_entry)
    fake = FakeV1(sc, {at: "interrupt_before", at + 1: "interrupt_read"})
    r = _no_raise(lambda: order(fake))
    assert r.code == v1.UNKNOWN, text(r)


def test_a_second_ctrl_c_during_protects_end_waits_out_its_stop():
    sc = Scenario("bare", prior=Decimal(2))

    def run(fake):
        return v1.protect(fake, COIN, sl=SL, tp=None, cloid=od.new_cloid_factory("00000000000000d5"))

    probe = FakeV1(sc)
    real, seen = probe.send, []

    def send(action, expires_in_ms):
        seen.append(probe.n + 1)
        return real(action, expires_in_ms)

    probe.send = send
    run(probe)
    at = seen[0]
    fake = FakeV1(sc, {at: "interrupt", at + 1: "interrupt_read"})
    r = _no_raise(lambda: run(fake))
    assert r.code == v1.UNKNOWN and not _can_land(fake), text(r)


# --- weak tests the read named ------------------------------------------------------------------------------------


def test_a_stop_through_the_mark_says_it_was_never_sent():
    fake = FakeV1(Scenario("bare", prior=Decimal(2)))
    r = v1.protect(
        fake,
        COIN,
        sl=od.Trigger(Decimal(355), Decimal(355)),
        tp=None,
        cloid=od.new_cloid_factory("00000000000000d5"),
    )
    assert v1.ALERT_NOT_SENT in text(r) and v1.ALERT not in text(r)


# --- found by the full sweep (3,489,731 runs, 6 broken) -----------------------------------------------


def test_a_fill_while_the_end_asks_the_targets_status_still_gets_its_stop():
    from tests import test_v1_sweep as sw

    sc = Scenario("cancel_unfilled_nocloid", listing_no_cloid=True)
    run, setup = sw._cancel(None)
    fake = FakeV1(sc, {7: "lost_dropped", 14: "fill_part"})
    setup(fake)
    r = run(fake)
    assert sw.run_one(sc, run, setup, 0, {7: "lost_dropped", 14: "fill_part"}) == [], text(r)


# --- found by the full sweep (5,208,268 runs, 43 broken) -----------------------------------------------


def test_a_failed_read_after_an_accepted_cancel_does_not_hold_back_the_stop():
    """Inside the list: a fill up to an accepted cancel, then a failed read. The cancel's wait belongs to the end's
    verdict, not to the next step: the stop goes out at once."""
    from tests import test_v1_sweep as sw

    sc = Scenario("cancel_unfilled")
    run, setup = sw._cancel(None)
    faults = {7: "fill_part", 8: "error"}
    fake = FakeV1(sc, faults)
    setup(fake)
    r = run(fake)
    assert fake.max_bare_ms <= 1_000, text(r)
    assert sw.run_one(sc, run, setup, 0, faults) == [], text(r)


def test_a_fill_proves_an_entry_landed_that_neither_the_listing_nor_its_status_shows():
    """T1 and T8 both false: Ctrl-C during the entry's send, then neither source ever shows it. The position it
    added shows it landed, so unknown to the venue is not gone and the end cannot say 0."""
    from tests import test_v1_sweep as sw

    sc = Scenario("watch_hidden", rest_fill_at={1: HALF}, drop_entry_always=True, status_unknown=True)
    kw = {"tif": "Alo", "limit_px": Decimal(349), "watch": v1.Watch(every_s=5, max_minutes=1)}
    faults = {6: "interrupt", 12: "lost_dropped"}
    fake = FakeV1(sc, faults)
    r = order(fake, **kw)
    assert r.code == v1.UNKNOWN, text(r)
    case = next(c for c in sw.CASES if c[0].name == "watch_hidden")
    assert sw.run_one(*case, faults) == [], text(r)


def test_a_lost_entry_listed_without_its_client_id_is_not_reported_as_never_placed():
    """The planted bug "the entry matched by client id only" survived the full sweep and every unit test, since
    the orderStatus read still cancels the entry. Here orderStatus is blind (T8 false) and the answer lost: only the
    listing's order without a client id shows the entry landed, and the end must not say the venue holds nothing."""
    sc = Scenario(
        "ioc_rests_nocloid", ioc_fill=Decimal(0), ioc_rests=True, listing_no_cloid=True, status_unknown=True
    )
    fake = FakeV1(sc, {call_of(sc, {}, {}, is_entry): "lost_applied"})
    r = order(fake)
    assert "shows nothing from it" not in text(r), text(r)
    assert any(is_cancel(a) for a in fake.sent) and not fake._entries(), text(r)
