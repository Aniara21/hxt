"""The third round of checks on v1, its findings beyond L1 and L2, as tests:
2a. one listing that drops the entry's row: the watch takes it as filled and ends without cancelling it;
2b. a listing that shows the entry without its client id: the client-id check misses it, so the end can be 0;
3b. Ctrl-C before a stop's nonce marks its position as tried: the wind-down never protects it;
(b) an entry answered definitely (resting) while the book shows nothing of it, and the action can still land;
(c) a stop never sent (refused here, or on the mark) prints the ALERT for a stop the venue refused.
2a and 2b need the venue's listing to be wrong (T1 to T12 in v1.py); their fixes only make the
end more cautious."""

from __future__ import annotations

from decimal import Decimal

import pytest
from tests.test_v1_final_round import nth_send, order, protect, text
from tests.test_v1_interrupts import ALO, call_of, is_cancel, is_entry, is_protect, wound_down
from tests.v1fake import FakeV1, Scenario

from hxt import orders as od
from hxt import v1

D = Decimal


def cancels(fake):
    return [a for a in fake.sent if a["type"] == "cancelByCloid"]


# --- 2a ------------------------------------------------------------------------------------------------------------


def test_2a_a_listing_that_drops_the_entry_once_does_not_end_the_watch_with_it_resting():
    sc = Scenario("watch_drop", rest_fill_at={1: D("0.5")}, drop_entry_at_poll=2)
    fake = FakeV1(sc)
    r = order(fake, **ALO)
    assert cancels(fake) and not fake._entries() and fake.covered() and r.code == v1.OK
    wound_down(fake, r)


# --- 2b ------------------------------------------------------------------------------------------------------------


def test_2b_an_entry_listed_without_its_client_id_is_cancelled_at_the_watchs_time_limit():
    sc = Scenario("watch_nocloid", rest_fill_at={1: D("0.5")}, listing_no_cloid=True)
    fake = FakeV1(sc)
    r = order(fake, **ALO)
    assert cancels(fake) and not fake._entries() and fake.covered() and r.code == v1.OK
    wound_down(fake, r)


@pytest.mark.parametrize("fill", [D(0), D("0.5")])
def test_2b_an_ioc_that_rests_without_its_client_id_is_never_left_resting(fill):
    fake = FakeV1(Scenario("ioc_rests_nocloid", ioc_fill=fill, ioc_rests=True, listing_no_cloid=True))
    r = order(fake)
    assert cancels(fake) and not fake._entries() and fake.covered()
    wound_down(fake, r)


# --- 3b ------------------------------------------------------------------------------------------------------------


def test_3b_ctrl_c_before_the_stops_nonce_does_not_count_as_a_stop_sent():
    sc = Scenario("ioc_part", ioc_fill=D("0.5"))
    at = call_of(sc, {}, {}, is_protect)
    fake = FakeV1(sc, {at: "interrupt_before"})
    r = order(fake)
    assert [a for a in fake.sent if is_protect(a)] and fake.covered() and "interrupted" in text(r)
    wound_down(fake, r)


# --- (b) -----------------------------------------------------------------------------------------------------------


def test_b_a_definite_entry_answer_the_book_does_not_show_is_waited_out():
    sc = Scenario("full")
    fake = FakeV1(sc, {call_of(sc, {}, {}, is_entry): "ok_late"})
    r = order(fake)
    assert fake.now > fake.expiries[0] + v1.SKEW_MS  # the read that decides came after the expiry
    wound_down(fake, r)
    fake.after_exit()
    assert (fake.pos == 0 and r.code != v1.OK) or fake.covered()


# --- (c) -----------------------------------------------------------------------------------------------------------


def test_c_a_stop_refused_here_does_not_say_the_venue_refused_it():
    sc = Scenario("bare", prior=D(2))
    fake = FakeV1(sc, {nth_send(sc, protect): "key_refused"})
    r = protect(fake)
    assert r.code == v1.UNPROTECTED and v1.ALERT_NOT_SENT in text(r) and v1.ALERT not in text(r)


def test_c_a_stop_through_the_mark_does_not_say_the_venue_refused_it():
    fake = FakeV1(Scenario("bare", prior=D(2)))
    r = v1.protect(
        fake, "xyz:TSLA", sl=od.Trigger(D(360), D(360)), tp=None, cloid=od.new_cloid_factory("0" * 16)
    )
    assert r.code == v1.UNPROTECTED and fake.sent == []
    assert v1.ALERT_NOT_SENT in text(r) and v1.ALERT not in text(r)


def test_c_a_stop_the_venue_refused_keeps_its_alert():
    sc = Scenario("bare", prior=D(2))
    fake = FakeV1(sc, {nth_send(sc, protect): "refused"})
    r = protect(fake)
    assert r.code == v1.UNPROTECTED and v1.ALERT in text(r)


# --- found by the sweep's invariant (6) after (b)'s fix -----------------------------------------------------------


@pytest.mark.parametrize("name", ["ioc_full", "ioc_part"])
def test_an_accepted_stop_whose_next_read_fails_is_still_waited_out(name):
    sc = Scenario(name, ioc_fill=D(1) if name == "ioc_full" else D("0.5"))
    at = call_of(sc, {}, {}, is_protect)
    fake = FakeV1(sc, {at: "waiting_late", at + 1: "error"})
    r = order(fake)
    assert not [p for p in fake.pending if fake.now <= p[2]], text(r)


def test_ctrl_c_twice_before_the_cancel_is_signed_does_not_skip_the_cancel():
    sc = Scenario("ioc_rests", ioc_fill=Decimal("0.5"), ioc_rests=True)
    first = call_of(sc, {}, {}, is_cancel)
    second = call_of(sc, {}, {first: "interrupt_before"}, is_cancel, k=1)
    fake = FakeV1(sc, {first: "interrupt_before", second: "interrupt_before"})
    r = order(fake)
    assert any(is_cancel(a) for a in fake.sent) and not fake._entries(), text(r)
    wound_down(fake, r)


# --- found by the full sweep (hxt cancel) --------------------------------------------------------------


def _cancel_case(frac, faults):
    from tests import test_v1_sweep as sw

    sc = Scenario("cancel_unfilled" if frac is None else "cancel_part")
    run, setup = sw._cancel(frac)
    fake = FakeV1(sc, faults)
    setup(fake)
    return fake, run(fake)


def test_a_fill_up_to_the_cancel_whose_read_fails_still_gets_its_stop():
    fake, r = _cancel_case(None, {7: "fill_part", 8: "error"})
    assert any(is_protect(a) for a in fake.sent) and r.code == 0, text(r)


@pytest.mark.parametrize("frac", [None, Decimal("0.5")])
def test_a_cancel_refused_after_a_failed_read_does_not_exit_2_with_the_target_resting(frac):
    fake, r = _cancel_case(frac, {4: "error", 5: "key_refused"})
    assert fake._entries() and r.code == v1.UNKNOWN and "may still rest" in text(r), text(r)


# --- the design rule on T2 for hxt cancel (2026-12-17) ----------------------------------------------------------


def _cancel_call(sc, frac):
    """The call number of the cancel's send in a clean run."""
    from tests import test_v1_sweep as sw

    fake = FakeV1(sc, {})
    run, setup = sw._cancel(frac)
    setup(fake)
    seen, real = [], fake.send

    def send(action, expires_in_ms):
        if is_cancel(action):
            seen.append(fake.n + 1)
        return real(action, expires_in_ms)

    fake.send = send
    run(fake)
    return seen[0]


@pytest.mark.parametrize("fault", ["refused", "key_refused"])
@pytest.mark.parametrize("frac", [None, Decimal("0.5")])
def test_t2_cancel_whose_target_is_listed_without_its_client_id_and_still_rests_ends_6(frac, fault):
    from tests import test_v1_sweep as sw

    sc = Scenario("cancel_nocloid", listing_no_cloid=True)
    at = _cancel_call(sc, frac)
    faults = {at: fault, at + 1: fault}  # the cancel, and the one the end may send again
    fake = FakeV1(sc, faults)
    run, setup = sw._cancel(frac)
    setup(fake)
    r = run(fake)
    assert fake._entries() and r.code == v1.UNKNOWN, text(r)
