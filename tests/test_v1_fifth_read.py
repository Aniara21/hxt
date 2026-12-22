"""The fifth outside read of v1, its findings as tests. The read found nothing of its class with every trust-list
assumption true (T1 to T12 in v1.py); each test here names the assumptions it needs broken.
Each fix is cheap and can only make the end more cautious."""

from __future__ import annotations

from decimal import Decimal

import pytest
from tests.test_v1_final_read import order, text
from tests.test_v1_interrupts import call_of, is_cancel, is_entry, is_protect
from tests.v1fake import FakeV1, Scenario

from hxt import v1

HALF = Decimal("0.5")
WATCH = {"tif": "Alo", "limit_px": Decimal(349), "watch": v1.Watch(every_s=5, max_minutes=1)}
BLIND = {
    "drop_entry_always": True,
    "status_unknown": True,
}  # neither the listing nor orderStatus shows the entry


def _blind_lost_entry(sc, kw):
    """Ctrl-C during the entry's send (applied), then the wind-down's cancel lost and never applied."""
    at = call_of(sc, kw, {}, is_entry)
    cancel = call_of(sc, kw, {at: "interrupt"}, is_cancel)
    return {at: "interrupt", cancel: "lost_dropped"}


# --- 1a, 1b: the end called an entry never seen gone on unknownOid (T1 and T8 false) ------------------------------


@pytest.mark.parametrize(
    ("sc", "kw"),
    [
        (Scenario("watch_blind", **BLIND), WATCH),
        (Scenario("ioc_rests_blind", ioc_fill=Decimal(0), ioc_rests=True, **BLIND), {}),
    ],
    ids=["watch", "ioc"],
)
def test_1a_an_entry_posted_blind_and_never_filled_is_not_called_gone(sc, kw):
    faults = _blind_lost_entry(sc, kw)
    fake = FakeV1(sc, faults)
    r = order(fake, **kw)
    assert r.code == v1.UNKNOWN, text(r)  # orderStatus does not know it: never called gone
    # the wind-down's cancel went out and was lost; after its expiry the entry still listed, so it is sent again
    assert len([a for a in fake.sent if is_cancel(a)]) == 2 and not fake._entries(), text(r)


def test_1b_a_fill_first_seen_by_the_ends_own_read_does_not_let_it_say_0():
    sc = Scenario("watch_blind", **BLIND)
    faults = _blind_lost_entry(sc, WATCH)
    probe = FakeV1(sc, faults)
    order(probe, **WATCH)
    for k in range(
        max(faults) + 1, probe.n + 1
    ):  # a part fill at every call after the cancel, the end's included
        fake = FakeV1(sc, {**faults, k: "fill_part"})
        r = order(fake, **WATCH)
        assert not (fake._entries() and r.code != v1.UNKNOWN), f"fill at call {k}\n{text(r)}"
        assert fake.covered() or any(is_protect(a) for a in fake.sent), f"fill at call {k}\n{text(r)}"


# --- 1c: `hxt cancel`, the listing without the target's client id and orderStatus blind (T2 and T8 false) ----------


@pytest.mark.parametrize("fault", ["refused", "lost_dropped"])
def test_1c_a_cancel_target_neither_source_shows_is_not_called_gone(fault):
    from tests import test_v1_sweep as sw

    sc = Scenario("cancel_blind", listing_no_cloid=True, status_unknown=True)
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
    fake = FakeV1(sc, {seen[0]: fault})
    setup(fake)
    r = run(fake)
    assert r.code == v1.UNKNOWN, text(r)  # orderStatus does not know it: never called gone
    # a refused cancel leaves it resting; a lost one is sent again once a read after its expiry still lists it
    assert bool(fake._entries()) == (fault == "refused"), text(r)


# --- 2: an answer "filled" at full size while a remainder rests skipped orderStatus (T1 and T3 false) ---------------


def test_2_a_filled_answer_does_not_skip_the_status_read_before_the_cancel():
    sc = Scenario(
        "ioc_filled_answer", ioc_fill=HALF, ioc_rests=True, drop_entry_always=True, answer_filled_full=True
    )
    fake = FakeV1(sc)
    r = order(fake)
    assert any(is_cancel(a) for a in fake.sent) and not fake._entries(), text(r)


# --- a status other than "open" for a live order (T8 false): only a known terminal status is gone ------------------


@pytest.mark.parametrize("status", ["triggered", "aStatusThisToolDoesNotKnow"])
def test_a_status_not_known_as_terminal_counts_as_open(status):
    sc = Scenario("ioc_rests_status", ioc_fill=HALF, ioc_rests=True, drop_entry_always=True, status_as=status)
    fake = FakeV1(sc)
    r = order(fake)
    assert any(is_cancel(a) for a in fake.sent) and not fake._entries(), text(r)


@pytest.mark.parametrize("sz", ["-1", "0.5"])
def test_15_filled_with_any_size_but_zero_counts_as_open(sz):
    """Needs T1 and T8 broken (the fifteenth read): the listing hides the resting entry and `orderStatus` names it
    filled with a size that is not zero, here negative. Filled leaves no size, so the end does not believe it, and
    cancels the entry; a negative size used to pass as gone."""

    class _FilledWithSize(FakeV1):
        def order_state(self, cloid):
            st = super().order_state(cloid)
            if st is not None and st.status == "open":
                return ex.OrderState(status="filled", remaining_sz=Decimal(sz), orig_sz=st.orig_sz)
            return st

    from hxt import exchange as ex

    sc = Scenario("ioc_rests_status", ioc_fill=HALF, ioc_rests=True, drop_entry_always=True)
    fake = _FilledWithSize(sc)
    r = order(fake)
    assert any(is_cancel(a) for a in fake.sent) and not fake._entries(), text(r)


@pytest.mark.parametrize(
    "status", ["filled", "canceled", "marginCanceled", "perpMarginRejected", "scheduledCancel"]
)
def test_a_known_terminal_status_is_gone(status):
    from hxt.v1 import _gone

    assert _gone(status)


# --- a weak test the read named: the bare-time bound alone passes when the stop is skipped -------------------------


def test_the_stop_after_a_failed_read_and_an_accepted_cancel_is_sent():
    from tests import test_v1_sweep as sw

    sc = Scenario("cancel_unfilled")
    run, setup = sw._cancel(None)
    fake = FakeV1(sc, {7: "fill_part", 8: "error"})
    setup(fake)
    r = run(fake)
    assert any(is_protect(a) for a in fake.sent) and fake.covered(), text(r)


# --- the sixth outside read --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "flags", [{"drop_entry_always": True}, {"listing_wrong_cloid": True}], ids=["T1", "T2"]
)
def test_6a_a_filled_status_over_a_resting_remainder_counts_as_open(flags):
    """T1 or T2 false, and T8 false: orderStatus says "filled" while a remainder rests. Filled with size left is not
    gone."""
    sc = Scenario("ioc_rests_filled_status", ioc_fill=HALF, ioc_rests=True, status_as="filled", **flags)
    faults = {call_of(sc, {}, {}, is_entry): "lost_applied"} if "listing_wrong_cloid" in flags else {}
    fake = FakeV1(sc, faults)
    r = order(fake)
    assert any(is_cancel(a) for a in fake.sent) and not fake._entries(), text(r)


@pytest.mark.parametrize(
    "flags", [{"drop_entry_always": True}, {"listing_wrong_cloid": True}], ids=["T1", "T2"]
)
def test_6b_an_entry_answered_rejected_is_still_asked_before_its_cancel_is_skipped(flags):
    """T3 false per order (applied, answered with an error), with T1 or T2 false: only a whole-action refusal skips
    the entry's orderStatus."""
    sc = Scenario("ioc_rests_rejected", ioc_fill=HALF, ioc_rests=True, answer_rejected=True, **flags)
    fake = FakeV1(sc)
    r = order(fake)
    assert any(is_cancel(a) for a in fake.sent) and not fake._entries(), text(r)


def test_6_risk_six_failed_reads_after_a_fill_still_try_its_stop():
    """Inside the list: a part fill answered definitely, then six reads in a row fail. The run must still try a stop
    for what the fill left, not end 6 with the position bare and no stop tried."""
    from tests import test_v1_sweep as sw

    sc = Scenario("ioc_part", ioc_fill=HALF)
    at = call_of(sc, {}, {}, is_entry)
    faults = {k: "error" for k in range(at + 1, at + 7)}
    fake = FakeV1(sc, faults)
    r = order(fake)
    assert any(is_protect(a) for a in fake.sent), text(r)
    case = next(c for c in sw.CASES if c[0].name == "ioc_part")
    assert sw.run_one(*case, faults) == [], text(r)


def test_6_risk_when_every_read_fails_the_end_is_loud():
    """The design rule: no stop is sized without a read. When the end's extra reads fail too, the end is 6 and
    says that a fill may be bare."""
    sc = Scenario("ioc_part", ioc_fill=HALF)
    at = call_of(sc, {}, {}, is_entry)
    fake = FakeV1(sc, {k: "error" for k in range(at + 1, at + 40)})
    r = order(fake)
    assert r.code == v1.UNKNOWN and v1.ALERT_UNSIZED in text(r), text(r)
    assert not any(is_protect(a) for a in fake.sent), text(r)  # nothing sent on a size no read gave


# --- the seventh outside read ------------------------------------------------------------------------------------


def _part_fill_then(faults_after, **sc_kw):
    from tests import test_v1_sweep as sw

    sc = Scenario("ioc_part", ioc_fill=HALF, **sc_kw)
    at = call_of(Scenario("ioc_part", ioc_fill=HALF), {}, {}, is_entry)
    faults = {at + 1 + i: f for i, f in enumerate(faults_after)}
    fake = FakeV1(sc, faults)
    r = order(fake)
    case = next(c for c in sw.CASES if c[0].name == "ioc_part")
    return fake, r, (sw.run_one(*case, faults) if not sc_kw else None)


def test_7_ctrl_c_on_the_owed_reads_does_not_skip_the_stop():
    """Inside the list: Ctrl-C on the end's read while a stop is owed counts as one more failed read, not the end."""
    fake, r, swept = _part_fill_then(["interrupt_read"] * 6)
    assert any(is_protect(a) for a in fake.sent) and fake.covered(), text(r)
    assert swept == [], text(r)


def test_7_ctrl_c_in_the_gap_between_owed_reads_does_not_skip_the_stop():
    fake, r, _ = _part_fill_then(["error"] * 6, interrupt_at_sleep=1)
    assert any(is_protect(a) for a in fake.sent) and fake.covered(), text(r)


def test_7_every_owed_read_is_taken():
    """Pins the ruling's five extra reads: ten failures after the fill still end with its stop, and the loud end names
    the fifth retry."""
    fake, r, _ = _part_fill_then(["error"] * 10)
    assert any(is_protect(a) for a in fake.sent), text(r)
    fake, r, _ = _part_fill_then(["error"] * 40)
    assert "(5 of 5)" in text(r) and v1.ALERT_UNSIZED in text(r), text(r)


# --- the eighth outside read -------------------------------------------------------------------------------------


def test_8_a_second_fill_during_an_outage_ends_loud():
    """Inside the list: a watch fills 0.5 and protects it, fills to 1.5, then every read fails. The end cannot size a
    stop for 1.5 and must say so, not end 6 quietly because a stop of an older size was tried."""
    sc = Scenario("watch_two_fills", rest_fill_at={1: HALF, 2: Decimal("0.25")})
    first, second = (call_of(sc, WATCH, {}, is_protect, k) for k in (0, 1))
    bare = 0
    # every outage start between the two fills' protects; the confirm read moves the call numbers, so none is pinned
    for start in range(first + 1, second + 1):
        fake = FakeV1(sc, {k: "error" for k in range(start, start + 20)})
        r = order(fake, **WATCH)
        assert fake.covered() or v1.ALERT_UNSIZED in text(r), (start, text(r))
        bare += not fake.covered()
    assert bare, "no outage start left the second fill bare: the test no longer reaches its case"


@pytest.mark.parametrize("pick", [is_protect, is_cancel], ids=["stop", "cancel"])
def test_8_a_send_cut_between_its_nonce_and_its_post_is_sent_again_once_it_has_expired(pick):
    """Inside the list: Ctrl-C after the nonce and before the POST. After the send's expiry a read that shows it did
    not land (T3, T6, T11) is followed by the send again: a stop for what is held, a cancel for the listed entry."""
    sc = Scenario("ioc_rests", ioc_fill=HALF, ioc_rests=True)
    at = call_of(sc, {}, {}, pick)
    fake = FakeV1(sc, {at: "interrupt_unposted"})
    r = order(fake)
    assert fake.covered() and not fake._entries(), text(r)
    assert len([a for a in fake.sent if pick(a)]) == 1, text(
        r
    )  # posted once: the cut send never reached the venue


# --- the ninth outside read --------------------------------------------------------------------------------------


@pytest.mark.parametrize("then", ["error", "interrupt_read"])
def test_9_a_cut_cancel_whose_confirming_read_fails_is_still_sent_again(then):
    """Inside the list: the cancel is cut between its nonce and its POST, and the read that would confirm it fails.
    Unread counts as open, as in the wind-down: once the cut send has expired the cancel is sent again."""
    sc = Scenario("ioc_rests", ioc_fill=HALF, ioc_rests=True)
    at = call_of(sc, {}, {}, is_cancel)
    fake = FakeV1(sc, {at: "interrupt_unposted", at + 1: then})
    r = order(fake)
    assert not fake._entries() and len([a for a in fake.sent if is_cancel(a)]) == 1, text(r)


@pytest.mark.parametrize("fault", ["interrupt_unposted", "lost_dropped"])
def test_9_hxt_cancel_whose_confirming_read_fails_still_sends_it_again(fault):
    from tests import test_v1_sweep as sw

    sc = Scenario("cancel_part", ioc_fill=HALF, ioc_rests=True)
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
    fake = FakeV1(sc, {seen[0]: fault, seen[0] + 1: "error"})
    setup(fake)
    r = run(fake)
    assert not fake._entries(), text(r)


@pytest.mark.parametrize("fault", ["lost_dropped", "garbled_late", "nonobject_late"])
def test_9_a_lost_stop_with_no_wind_down_is_sent_again_when_the_end_reads_it_bare(fault):
    """Inside the list: an IOC fills part and the venue cancels the rest, so nothing rests and no wind-down runs. Its
    stop's answer is lost and the stop never lands; the end's read, after the stop's expiry, shows the size bare."""
    sc = Scenario("ioc_part", ioc_fill=HALF)
    at = call_of(sc, {}, {}, is_protect)
    fake = FakeV1(sc, {at: fault})
    r = order(fake)
    assert fake.covered(), text(r)


# --- the tenth outside read --------------------------------------------------------------------------------------


@pytest.mark.parametrize("second", ["lost_dropped", "interrupt_unposted", "garbled_late"])
@pytest.mark.parametrize("name", ["ioc_part", "ioc_full"])
def test_10_a_stop_lost_twice_is_sent_a_third_time(name, second):
    """Inside the list: the stop's answer is lost, the end's settled read shows the size bare and sends it again, and
    that send is lost or cut too. Each settled read that still shows the size bare sends it again, as a cancel is."""
    sc = Scenario(name, ioc_fill=HALF) if name == "ioc_part" else Scenario(name)
    first = call_of(sc, {}, {}, is_protect)
    again = call_of(sc, {}, {first: "lost_dropped"}, is_protect, k=1)
    assert again is not None
    fake = FakeV1(sc, {first: "lost_dropped", again: second})
    r = order(fake)
    landed = [a for a in fake.applied if is_protect(a)]
    assert landed and r.code == v1.OK, text(r)


# --- the eleventh outside read ------------------------------------------------------------------------------------


def _every(pick, fault, upto):
    """A fake whose first `upto` sends that `pick` accepts all meet `fault`; later ones go through."""

    def make(sc):
        fake = FakeV1(sc)
        real, n = fake.send, [0]

        def send(action, expires_in_ms):
            if pick(action) and n[0] < upto:
                n[0] += 1
                fake.faults[fake.n + 1] = fault
            return real(action, expires_in_ms)

        fake.send = send
        return fake

    return make


def test_11_the_end_sends_a_lost_stop_again_up_to_owed_reads_times_then_says_so():
    """The ruling's bound, as for failed reads: the first send and OWED_READS more. With OWED_READS lost the last one
    lands; with every one lost the end is loud about the stop it gave up on, not only UNPROTECTED."""
    sc = Scenario("ioc_part", ioc_fill=HALF)
    fake = _every(is_protect, "lost_dropped", v1.OWED_READS)(sc)
    r = order(fake)
    assert fake.covered() and r.code == v1.OK, text(r)
    fake = _every(is_protect, "lost_dropped", 1 + v1.OWED_READS)(sc)
    r = order(fake)
    assert r.code == v1.UNPROTECTED and v1.ALERT_RESENT in text(r), text(r)


def test_11_a_cancel_lost_every_time_ends_loud():
    sc = Scenario("ioc_rests", ioc_fill=HALF, ioc_rests=True)
    fake = _every(is_cancel, "interrupt_unposted", 99)(sc)
    r = order(fake)
    assert fake._entries() and r.code == v1.UNKNOWN and v1.ALERT_RESENT in text(r), text(r)


# --- the twelfth outside read --------------------------------------------------------------------------------------


@pytest.mark.parametrize("fault", ["lost_dropped", "interrupt_unposted"])
def test_12_a_single_lost_hxt_protect_does_not_claim_a_resend(fault):
    """`hxt protect` never sends its stop again (the design): its end is UNPROTECTED, and says nothing was sent again."""
    from tests import test_v1_sweep as sw

    sc = Scenario("protect_bare", prior=Decimal(2))
    probe = FakeV1(sc)
    seen, real = [], probe.send

    def send(action, expires_in_ms):
        seen.append(probe.n + 1)
        return real(action, expires_in_ms)

    probe.send = send
    sw._protect(probe)
    fake = FakeV1(sc, {seen[0]: fault})
    r = sw._protect(fake)
    assert r.code in (v1.UNPROTECTED, v1.UNKNOWN) and v1.ALERT_RESENT not in text(r), text(r)


def test_12_a_new_size_after_the_bound_still_gets_its_first_stop_or_an_alert():
    """Inside the list: every stop lost, every cancel cut, and the entry fills to a new size on the last read. A stop
    of that size was never tried: it is sent once, outside the bound of the old size's resends, or the end says so."""
    sc = Scenario("ioc_rests", ioc_fill=HALF, ioc_rests=True)
    fake = FakeV1(sc)
    real, stops = fake.send, [0]

    def send(action, expires_in_ms):
        if is_protect(action) and Decimal(action["orders"][-1]["s"]) == 1:
            stops[0] += 1
            fake.faults[fake.n + 1] = "lost_dropped"
            if (
                stops[0] == 1 + 1 + v1.OWED_READS
            ):  # the wind-down's stop, its resend there, and the end's resends
                fake.faults[fake.n + 2] = "fill_part"
        elif is_cancel(action):
            fake.faults[fake.n + 1] = "interrupt_unposted"
        return real(action, expires_in_ms)

    fake.send = send
    r = order(fake)
    held = abs(fake.pos)
    # the first stop of the new size is sent, whatever the old size's resends spent (thirteenth read: the ALERT alone
    # does not pass this), and it covers
    assert any(is_protect(a) and Decimal(a["orders"][-1]["s"]) >= held for a in fake.sent), text(r)
    assert v1.ALERT_RESENT not in text(r), text(r)


def test_12_a_fill_the_listing_hides_gets_a_stop_of_its_size_at_the_end():
    """Needs T1 broken (the listing hides the resting entry), fixed as cheap and more cautious: the entry fills in full
    while its orderStatus is asked, so no wind-down runs; the end's settled read shows the full size bare and sends its
    stop, since an order owes a stop for what a settled read shows held."""
    sc = Scenario("ioc_rests_hidden", ioc_fill=HALF, ioc_rests=True, drop_entry_always=True)
    at = call_of(sc, {}, {}, is_protect) + 1
    fake = FakeV1(sc, {at: "fill"})
    r = order(fake)
    assert any(is_protect(a) and Decimal(a["orders"][-1]["s"]) == abs(fake.pos) for a in fake.sent), text(r)
    assert r.code == v1.OK, text(r)


@pytest.mark.parametrize("lost", ["garbled_late", "lost_dropped"])
def test_13_an_accepted_cancel_does_not_hold_back_a_lost_stop(lost):
    """Inside the list (the full sweep, invariant (3)): the wind-down's stop is lost and the read after its
    expiry fails, so the cancel goes first and is accepted. The end's read then shows the position bare and the entry
    gone; the stop is sent again without waiting out the cancel, whose entry no longer rests (T11)."""
    from tests import test_v1_sweep as sw

    sc, run, _setup, _ = next(c for c in sw.CASES if c[0].name == "ioc_rests")
    at = call_of(sc, {}, {}, is_protect)
    fake = FakeV1(sc, {at: lost, at + 1: "error"})
    r = run(fake)
    assert r.code == v1.OK and fake.covered(), text(r)
    assert fake.max_bare_ms <= sw.WAIT_MS + sw.GAP_MS + 1_000, (fake.max_bare_ms, text(r))


class _CancelLandsLate(FakeV1):
    """A venue true to T11: a cancel answered `success` is applied `late_ms` after it is sent, before its expiry,
    whether or not the tool is reading then. That is later than the end's own reads, which the fake's four-call delay
    never is."""

    def __init__(self, *a, late_ms: int = 2_000, **kw):
        super().__init__(*a, **kw)
        self.late_ms = late_ms
        self.late: list[tuple[int, dict, int]] = []  # (applied at, action, expiry)
        self.landed = False

    def send(self, action, expires_in_ms):
        out = super().send(action, expires_in_ms)
        if action["type"] == "cancelByCloid" and self.pending and self.pending[-1][1] is action:
            _, a, expiry = self.pending.pop()
            self.late.append((self.now + self.late_ms, a, expiry))
        return out

    def _land(self) -> None:
        for item in list(self.late):
            if self.now >= item[0]:
                self.late.remove(item)
                if item[0] <= item[2]:
                    self._apply(item[1])
                    self.landed = True

    def _tick(self):
        f = super()._tick()
        self._land()
        return f

    def sleep(self, s: float) -> None:
        super().sleep(s)
        self._land()


@pytest.mark.parametrize(
    "late_ms", [2_000, 9_000]
)  # 9 s: just before the expiry, so a shorter wait fails (16th read)
@pytest.mark.parametrize("name", ["ioc_rests", "watch_drop"])
def test_14_an_accepted_cancel_still_listed_is_waited_out_then_read_again(name, late_ms, monkeypatch):
    """Inside the list (T11): the entry's cancel is answered `success`, the next read still lists the entry, and the
    venue applies the cancel 2 s later, before its expiry. The end must not decide while the cancel can still land: it
    waits out the cancel's expiry, then reads again, and that read shows the entry gone. A skipped wait ends with the
    cancel still able to land; a wait without the second read ends on the stale listing. The planted-bug table on
    found no test of this; the fake's own late cancel lands four calls on, inside the end's reads. The
    fifteenth read showed the first version of this test asserted an end that T11 does not allow."""
    from tests import test_v1_sweep as sw

    sc, run, setup, _ = next(c for c in sw.CASES if c[0].name == name)
    probe, seen = FakeV1(sc, {}), []
    real = probe.send
    probe.send = lambda action, ms: (
        (seen.append(probe.n + 1) if is_cancel(action) else None) or real(action, ms)
    )
    if setup:
        setup(probe)
    run(probe)
    fake = _CancelLandsLate(sc, {seen[0]: "ok_late"}, late_ms=late_ms)
    if setup:
        setup(fake)
    stale, real_book = [], v1._Run.book

    def book(self):  # a read the run decides on never lists the entry once the venue has applied its cancel
        b = real_book(self)
        stale.append(fake.landed and self.rests(b))
        return b

    monkeypatch.setattr(v1._Run, "book", book)
    r = run(fake)
    assert fake.landed and not any(stale), (stale, text(r))
    assert not fake.late and not any(fake.now <= expiry for _, _, expiry in fake.pending), text(r)
    assert "was accepted and is not applied yet" in text(r), text(r)
    assert not fake._entries() and fake.covered(), text(r)
    assert r.code == v1.OK, text(r)


@pytest.mark.parametrize("prior", ["2.0001", "0.0001"])
def test_16_a_stop_the_size_grid_refuses_says_alert_not_sent(prior):
    """Needs T12 broken (the sixteenth read): the position is off the size grid, so no stop of its size can be built.
    The design says 5 with ALERT_NOT_SENT; the refusal used to leave through the command's refusal end, with no ALERT."""
    from tests.test_v1_final_read import protect

    fake = FakeV1(Scenario("protect_offgrid", prior=Decimal(prior)))
    r = protect(fake)
    assert r.code == v1.UNPROTECTED and v1.ALERT_NOT_SENT in text(r), text(r)


def test_16_a_stop_the_size_grid_refuses_does_not_skip_the_entrys_cancel():
    """Needs T12 broken: an IOC fills part over an off-grid prior position and its rest stays on the book. The stop of
    the new size cannot be built; the wind-down still cancels the entry, and the end says ALERT_NOT_SENT."""
    sc = Scenario("ioc_rests_offgrid", ioc_fill=HALF, ioc_rests=True, prior=Decimal("0.0001"))
    fake = FakeV1(sc)
    r = order(fake)
    assert any(is_cancel(a) for a in fake.sent) and not fake._entries(), text(r)
    assert v1.ALERT_NOT_SENT in text(r), text(r)


# --- the seventeenth outside read ---------------------------------------------------------------------------------

ALO = dict(tif="Alo", limit_px=Decimal(349), watch=v1.Watch(every_s=5, max_minutes=1))


@pytest.mark.parametrize(
    ("prior", "fault"),
    [("2", "key_refused"), ("0.0001", None)],
    ids=["refused_inside_the_list", "off_grid_T12"],
)
def test_17_a_watch_whose_first_protect_fails_winds_down_at_once(prior, fault):
    """Inside the list for a refusal (the seventeenth read): step 6's protect is refused, or cannot be built (T12),
    with a prior position bare. The design: the command stays after step 6, but a protect step that does not end covered
    winds down at once and exits 5; the watch must not start and take a fill of the resting entry."""
    sc = Scenario("watch_prior_bare", prior=Decimal(prior), rest_fill_at={1: HALF})
    faults = {call_of(sc, ALO, {}, is_protect): fault} if fault else {}
    fake = FakeV1(sc, faults)
    r = order(fake, **ALO)
    assert fake.added == 0 and fake.sleeps == 0, text(r)
    assert any(is_cancel(a) for a in fake.sent) and not fake._entries(), text(r)
    assert r.code == v1.UNPROTECTED and v1.ALERT_NOT_SENT in text(r), text(r)


def test_19_a_watch_whose_first_protect_is_lost_starts_only_on_a_covered_read():
    """Inside the list (the eighteenth read): step 6's protect is sent and its answer lost, so protect() says sent and
    nothing shows it. The watch must start only on a read that shows cover; here the stop never lands, so after its
    expiry is waited out the command winds down: it takes at most the fill made during that wait and cancels."""
    sc = Scenario("watch_prior_bare", prior=Decimal(2), rest_fill_at={1: HALF, 2: HALF})
    fake = FakeV1(sc, {call_of(sc, ALO, {}, is_protect): "lost_dropped"})
    r = order(fake, **ALO)
    assert fake.added <= 1, text(r)
    assert any(is_cancel(a) for a in fake.sent) and not fake._entries(), text(r)
    # exit 7 (COVERED_WOUND_DOWN), not 5: a stop rests at the end, but the watch asked for is not running and the
    # rest of the order is cancelled, and the line says so (the design rule, 2026-12-18)
    assert r.code == v1.COVERED_WOUND_DOWN and fake.covered(), text(r)
    assert "the watch does not start" in text(r) and "look at this" in text(r), text(r)


def test_20_a_stop_lost_inside_the_watch_winds_down_before_the_next_poll():
    """Inside the list (the nineteenth read): a poll's protect is sent and its answer lost. The watch must not sleep
    to its next poll on it: the read after it waits out its expiry, and a read that does not show it winds down at
    once, as a refusal of the same send does, taking no fill after that wait and cancelling the entry."""
    sc = Scenario("watch_fills", rest_fill_at={1: HALF, 3: HALF})
    fake = FakeV1(sc, {call_of(sc, ALO, {}, is_protect): "lost_dropped"})
    r = order(fake, **ALO)
    assert fake.added <= 1, text(r)
    assert any(is_cancel(a) for a in fake.sent) and not fake._entries(), text(r)
    assert r.code == v1.COVERED_WOUND_DOWN and fake.covered(), text(r)  # wound down with a stop resting


def test_21_a_listed_stop_too_small_for_a_new_fill_is_not_waited_out():
    """Inside the list (the nineteenth read): the first protect is answered resting and listed, but the entry filled
    more while it was sent, so the read after it shows the position bigger than the stop. The stop is listed: nothing
    about it can still land, and waiting out its expiry lets the resting entry fill further before the wind-down."""
    sc = Scenario("watch_prior_bare", prior=Decimal(2), rest_fill_at={1: HALF, 2: HALF})
    fake = FakeV1(sc, {call_of(sc, ALO, {}, is_protect) + 1: "fill_part"})
    r = order(fake, **ALO)
    assert fake.sleeps == 0, text(r)
    assert any(is_cancel(a) for a in fake.sent) and not fake._entries() and fake.covered(), text(r)
    assert r.code == v1.COVERED_WOUND_DOWN, text(r)  # a stop rests on the whole position at the end


@pytest.mark.parametrize("report", ["open", "unread"])
def test_18_an_entry_answered_err_that_status_reads_live_is_cancelled(report):
    """Needs T1 and T7 broken (the seventeenth read): the whole action is answered `err` but was applied, and the
    listing hides the resting entry. The entry's orderStatus, read for the report, says open, or is not read (the
    eighteenth read: unread counts as open, T1); the end must not skip its cancel because the action was refused."""
    sc = Scenario("ioc_rests_t7", ioc_fill=HALF, ioc_rests=True, drop_entry_always=True)
    faults = {call_of(sc, {}, {}, is_entry): "err_applied"}
    if report == "unread":
        probe, seen = FakeV1(sc, faults), []
        real = probe.order_state
        probe.order_state = lambda c: seen.append(probe.n + 1) or real(c)
        order(probe)
        faults[seen[0]] = "error"
    fake = FakeV1(sc, faults)
    r = order(fake)
    assert any(is_cancel(a) for a in fake.sent) and not fake._entries(), text(r)
    assert r.code != v1.OK, text(r)
