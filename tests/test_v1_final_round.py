"""The final round of checks on v1, its findings restated here:
A1. an order without --watch exits 0 while its entry still rests (an IOC the venue answers as resting);
A2. an entry answered "waitingForFill", whose action has not landed yet, is taken as final;
B.  an HTTP 200 body that is not an object is not waited out;
C.  Ctrl-C during the watch's expiry wait is swallowed, and the watch goes on; Ctrl-C on the order's first protect
    leaves the entry uncancelled;
D.  a refusal before the nonce counts as a send: protect exits 5, not 2."""

from __future__ import annotations

from decimal import Decimal

import pytest
from tests.v1fake import COIN, FakeV1, Scenario

from hxt import orders as od
from hxt import v1

D = Decimal
SL = od.Trigger(D(330), D(330))
TP = od.Trigger(D(380), D(380))
WATCH = v1.Watch(every_s=5, max_minutes=1)


def cloids():
    return od.new_cloid_factory("00000000000000d5")


def order(fake, **kw):
    args = dict(
        is_buy=True, size=D(2), limit_px=D(351), tif="Ioc", sl=SL, tp=TP, builder=None, cloid=cloids()
    )
    args.update(kw)
    return v1.order(fake, COIN, **args)


def protect(fake):
    return v1.protect(fake, COIN, sl=SL, tp=None, cloid=cloids())


def text(r):
    return "\n".join(r.lines)


def nth_send(sc, run_fn, k=1):
    """The call number of the k-th send in a fault-free run of the same scenario."""
    fake = FakeV1(sc)
    at = []
    real = fake.send
    fake.send = lambda action, expires_in_ms: (at.append(fake.n + 1), real(action, expires_in_ms))[1]
    run_fn(fake)
    return at[k - 1]


# --- A1 ------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("fill", [D(0), D("0.5")])
def test_a1_an_ioc_that_rests_is_never_exit_0(fill):
    fake = FakeV1(Scenario("ioc_rests", ioc_fill=fill, ioc_rests=True))
    r = order(fake)
    # invariant (5): an entry of its own that rests is cancelled; exit 0 only once it reads gone
    assert any(a["type"] == "cancelByCloid" for a in fake.sent)
    assert not fake._entries() and r.code == v1.OK and fake.covered()
    assert r.code == v1.UNKNOWN or not fake._entries()


# --- A2, B ---------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("fault", ["waiting_late", "nonobject_late"])
def test_a2_b_an_entry_answer_that_is_not_definite_is_waited_out(fault):
    sc = Scenario("full")
    fake = FakeV1(sc, {nth_send(sc, order): fault})
    r = order(fake)
    assert fake.now > fake.expiries[0] + v1.SKEW_MS  # the read that decides came after the expiry
    fake.after_exit()
    # the fake lands it four calls on only if unexpired: after the wait it never lands, and nothing is held. orderStatus
    # unknownOid no longer proves that at the end (the fifth round): 6, saying why
    assert fake.pending == [] and fake.pos == 0 and "the book shows nothing from it" in text(r)
    assert r.code == v1.UNKNOWN and "the venue does not know it" in text(r)


def test_b_a_protect_answer_that_is_not_an_object_is_waited_out():
    sc = Scenario("bare", prior=D(2))
    fake = FakeV1(sc, {nth_send(sc, protect): "nonobject_late"})
    r = protect(fake)
    assert fake.now > fake.expiries[0] + v1.SKEW_MS and r.code == v1.UNPROTECTED and fake.pending == []


def test_a2_a_protect_answered_waiting_that_lands_later_never_exits_0_uncovered():
    """A stop answered waiting is definite once the book lists it. Not listed yet, the read waits out its expiry and
    reads again: no end of any code with a send that can still land (invariant 6)."""
    sc = Scenario("bare", prior=D(2))
    fake = FakeV1(sc, {nth_send(sc, protect): "waiting_late"})
    r = protect(fake)
    assert fake.now > fake.expiries[0] + v1.SKEW_MS and r.code == v1.UNPROTECTED and len(fake.sent) == 1
    assert not [p for p in fake.pending if fake.now <= p[2]] and "not applied yet" in text(r)


# --- C -------------------------------------------------------------------------------------------------------------


def test_c_ctrl_c_during_the_watchs_expiry_wait_ends_the_watch():
    sc = Scenario("rest", rest_fill_at={1: D("0.5")})
    run = lambda f: order(f, tif="Alo", limit_px=D(349), watch=WATCH)  # noqa: E731
    protect_call = nth_send(sc, run, 2)
    fake = FakeV1(
        Scenario("rest", rest_fill_at={1: D("0.5")}, interrupt_at_sleep=2), {protect_call: "garbled"}
    )
    r = run(fake)
    assert "interrupted" in text(r) and not fake._entries() and fake.covered()
    # sleep 1 is a poll, 2 the expiry wait right after the protect (interrupted; the nineteenth round put it before
    # the next poll), 3 its rest: no poll after it
    assert fake.sleeps == 3 and fake.sent[-1]["type"] == "cancelByCloid"


def test_c_ctrl_c_on_the_orders_first_protect_cancels_the_entry():
    sc = Scenario("prior", prior=D(1))
    run = lambda f: order(f, tif="Alo", limit_px=D(349), watch=WATCH)  # noqa: E731
    fake = FakeV1(sc, {nth_send(sc, run, 2): "interrupt"})
    r = run(fake)
    assert fake.sent[-1]["type"] == "cancelByCloid" and not fake._entries() and fake.covered()
    assert "interrupted" in text(r) and r.code == v1.OK  # wound down: covered, the entry gone


# --- D -------------------------------------------------------------------------------------------------------------


def test_d_a_refusal_before_the_nonce_is_not_a_send():
    """protect on a bare position: UNPROTECTED (5) outranks REFUSED (2), and the line says the stop was not sent."""
    sc = Scenario("bare", prior=D(2))
    fake = FakeV1(sc, {nth_send(sc, protect): "key_refused"})
    r = protect(fake)
    assert (
        r.code == v1.UNPROTECTED
        and fake.sent == []
        and "refused before sending" in text(r)
        and v1.ALERT_NOT_SENT in text(r)  # the third round: a stop never sent is not one the venue refused
    )


def test_d_an_order_refused_before_the_nonce_says_nothing_sent():
    sc = Scenario("full")
    fake = FakeV1(sc, {nth_send(sc, order): "key_refused"})
    r = order(fake)
    assert r.code == v1.REFUSED and fake.sent == [] and "REFUSED, nothing sent" in text(r)
