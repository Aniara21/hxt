"""v1's commands against the fake venue (README, "Every position under a live stop"): the cover rule, one
read of the book, protect, status, order (IOC, the dangerous path, the watch) and cancel, and the action's expiry."""

from __future__ import annotations

from decimal import Decimal

import pytest
from tests.v1fake import COIN, FakeV1, Scenario

from hxt import exchange as ex
from hxt import orders as od
from hxt import v1

D = Decimal
SL = od.Trigger(D(330), D(330))  # a market stop under the mark of 350
TP = od.Trigger(D(380), D(380))


def cloids():
    return od.new_cloid_factory("00000000000000a1")


def row(**kw):
    base = {
        "coin": COIN, "isPositionTpsl": False, "isTrigger": True, "limitPx": "330", "oid": 1, "orderType": "Stop Market",
        "origSz": "2", "reduceOnly": True, "side": "A", "sz": "2", "timestamp": 1, "triggerCondition": "N/A",
        "triggerPx": "330",
    }  # fmt: skip
    base.update(kw)
    return base


WHOLE = {
    "isPositionTpsl": True,
    "sz": "0.0",
    "origSz": "0.0",
}  # how the venue lists a stop of the whole position


def book(pos, *rows):
    return v1.Book(
        position=D(pos),
        entry_px=D(350) if pos else None,
        orders=tuple(v1.parse_open_orders(list(rows), COIN)),
    )


def order(fake, **kw):
    args = dict(
        is_buy=True, size=D(2), limit_px=D(351), tif="Ioc", sl=SL, tp=TP, builder=None, cloid=cloids()
    )
    args.update(kw)
    return v1.order(fake, COIN, **args)


def text(r):
    return "\n".join(r.lines)


# --- what covers -------------------------------------------------------------------------------------------------


def test_a_stop_with_a_fixed_size_is_named_as_not_counted():
    lines = "\n".join(book(2, row(sz="2", oid=77)).lines())
    assert "UNPROTECTED" in lines and "oid 77" in lines.split("UNPROTECTED")[1]
    assert "fixed size" in lines.split("UNPROTECTED")[1]


@pytest.mark.parametrize(
    "pos, rows",
    [
        (2, [row(**WHOLE), row(sz="2")]),  # covered: nothing to explain
        (2, []),  # no stop at all
        (2, [row(side="B", sz="2")]),  # a stop that would open more
        (2, [row(orderType="Take Profit Market", sz="2")]),
        (0, [row(sz="2")]),
        (
            2,
            [row(isPositionTpsl=True, sz="0.0", origSz="2")],
        ),  # an order with nothing left has no size to name
    ],
)
def test_the_fixed_size_note_is_only_for_a_closing_stop_on_a_bare_position(pos, rows):
    assert "fixed size" not in "\n".join(book(pos, *rows).lines())


def test_an_untriggered_whole_position_stop_on_the_closing_side_covers():
    p = WHOLE
    assert book(2, row(**p)).covered and book(-2, row(side="B", **p)).covered and book(0).covered


@pytest.mark.parametrize(
    "r",
    [
        row(),  # a plain stop: it may be a child still listed after its parent went (the fourth round's 1)
        row(orderType="Take Profit Market", **WHOLE),  # a take-profit is not a stop
        row(side="B", **WHOLE),  # the opening side
        row(sz="2", isPositionTpsl=True),  # a size the venue never lists on one: not the stop v1 knows
        row(reduceOnly=False, **WHOLE),
        row(isTrigger=False, orderType="Limit", **WHOLE),  # a stop-limit that has triggered and rests
        row(
            isPositionTpsl=True, sz="0.0"
        ),  # placed with a size and nothing of it left: not the whole position
        row(isPositionTpsl=True, sz="0.0", origSz=None),  # a zero the listing does not explain
        row(isPositionTpsl=True, sz="0.0", origSz="sNaN"),
        row(sz="0.0", origSz="0.0"),  # a zero on a plain stop says nothing
    ],
)
def test_what_does_not_cover(r):
    assert not book(2, r).covered


@pytest.mark.parametrize("held", [2, 700])
def test_a_position_stop_listed_with_size_zero_covers_the_whole_position(held):
    """The venue lists a TP/SL "of the entire position" with `sz` and `origSz` zero; when it fires it closes all of it."""
    b = book(held, row(**WHOLE))
    assert b.covered and "whole position" in b.lines()[1] and " 0.0" not in b.lines()[1]


def test_the_stop_v1_sends_is_of_the_whole_position_and_is_read_back_as_cover():
    """The venue lists a stop sent with a size as a plain one, so v1 could never see its own (2026-12-22)."""
    fake = FakeV1(Scenario("bare", prior=D(2)))
    for _ in range(2):
        r = v1.protect(fake, COIN, sl=SL, tp=TP, cloid=cloids())
        assert r.code == v1.OK and len(fake.sent) == 1, text(r)
    assert [o["s"] for o in fake.sent[0]["orders"]] == ["0", "0"]
    fake.pos = D(700)  # it follows the position: nothing to resize
    assert v1.status(fake, COIN).code == v1.OK and fake.covered()


def test_a_fixed_size_stop_as_the_venue_lists_it_is_not_cover():
    fake = FakeV1(Scenario("sized", prior=D(2), prior_stop=D(2)))
    assert v1.status(fake, COIN).code == v1.UNPROTECTED


def test_a_stop_the_venue_calls_triggered_is_not_cover():
    b = book(2, row(**WHOLE, triggerCondition="triggered"))
    assert b.cover is None
    b = book(2, row(**WHOLE, triggerCondition="Triggered"))
    assert not b.covered


def test_a_leg_waiting_on_a_resting_entry_is_not_cover_though_listed_as_a_position_stop():
    """The venue lists a zero-size leg of an entry that has not filled on its own too, with `isPositionTpsl` true;
    only the entry's `children` tell it from a live stop (other accounts' orders, read 2026-12-22)."""
    leg = row(oid=7, **WHOLE)
    entry = row(oid=6, isTrigger=False, orderType="Limit", reduceOnly=False, side="B", children=[leg])
    assert not book(2, entry, leg).covered and not book(2, leg, entry).covered
    live = row(oid=8, **WHOLE)
    assert book(2, entry, leg, live).cover.oid == 8
    for bad in ("x", [{"oid": "7"}], [3]):
        with pytest.raises(ex.TransportUnknown):
            v1.parse_open_orders([{**entry, "children": bad}, leg], COIN)


def test_while_an_entry_rests_only_a_position_stop_counts():
    entry = row(
        oid=9, isTrigger=False, orderType="Limit", reduceOnly=False, side="B", sz="2", cloid="0x" + "1" * 32
    )
    assert not book(2, entry, row()).covered  # a child of the resting parent, sized to it: not cover
    assert book(2, entry, row(**WHOLE)).covered


@pytest.mark.parametrize("bad", ["nope", [{"coin": COIN}], [row(sz="x")], [row(side="Q")]])
def test_an_unexpected_shape_is_unknown_never_covered(bad):
    with pytest.raises(ex.TransportUnknown):
        v1.parse_open_orders(bad, COIN)


# --- one read of the book (B) ------------------------------------------------------------------------------------


def test_the_book_is_read_again_when_the_position_moves_between_its_reads():
    fake = FakeV1(Scenario("rests"))
    fake.orders.clear()
    o = fake._new(is_buy=True, sz=D(2), reduce_only=False, kind="limit", px=D(349), tif="Alo", cloid=None)
    fake.faults = {3: "fill_part"}  # the second position read sees a fill the first did not
    b = v1.read_book(fake, COIN)
    assert b.position == D(1) and o.sz == D(1) and fake.n == 6


def test_a_book_whose_position_never_agrees_is_unknown():
    fake = FakeV1(Scenario("rests"))
    moves = iter(range(100))
    fake.held = lambda coin: (D(next(moves)), D(350))  # every read sees a new fill
    with pytest.raises(v1.Unknown):
        v1.read_book(fake, COIN)


# --- status --------------------------------------------------------------------------------------------------------


def test_status_flat_is_0_and_a_bare_position_is_unprotected():
    assert v1.status(FakeV1(Scenario("flat")), COIN).code == v1.OK
    r = v1.status(FakeV1(Scenario("bare", prior=D(2))), COIN)
    assert r.code == v1.UNPROTECTED and "UNPROTECTED" in text(r)
    assert v1.status(FakeV1(Scenario("covered", prior=D(2), prior_stop=D(0))), COIN).code == v1.OK


def test_a_position_under_a_sized_stop_is_not_told_it_has_no_stop():
    r = v1.status(FakeV1(Scenario("sized", prior=D(2), prior_stop=D(2))), COIN)
    assert r.code == v1.UNPROTECTED and "no live stop of the whole position" in text(r)


def test_status_sends_nothing():
    fake = FakeV1(Scenario("bare", prior=D(2)))
    v1.status(fake, COIN)
    assert fake.sent == []


# --- protect -------------------------------------------------------------------------------------------------------


def test_protect_sends_one_position_stop_and_is_idempotent():
    fake = FakeV1(Scenario("bare", prior=D(2)))
    r = v1.protect(fake, COIN, sl=SL, tp=None, cloid=cloids())
    assert r.code == v1.OK and fake.covered() and len(fake.sent) == 1
    assert fake.sent[0]["grouping"] == "positionTpsl"
    r2 = v1.protect(fake, COIN, sl=SL, tp=None, cloid=cloids())
    assert r2.code == v1.OK and len(fake.sent) == 1


def test_protect_adds_a_full_stop_beside_a_smaller_one_and_names_it():
    fake = FakeV1(Scenario("small", prior=D(2), prior_stop=D(1)))
    r = v1.protect(fake, COIN, sl=SL, tp=None, cloid=cloids())
    small = next(o for o in fake.orders.values() if o.sz == D(1))
    assert r.code == v1.OK and small.status == "open" and str(small.oid) in text(r)


def test_protect_with_a_stop_through_the_mark_sends_nothing_and_alerts():
    fake = FakeV1(Scenario("bare", prior=D(2)))
    r = v1.protect(fake, COIN, sl=od.Trigger(D(355), D(355)), tp=None, cloid=cloids())
    assert r.code == v1.UNPROTECTED and fake.sent == []
    assert "ALERT" in text(r) and "close it or set a stop by hand" in text(r)


def test_protect_refused_by_the_venue_exits_5_with_its_words():
    fake = FakeV1(Scenario("bare", prior=D(2)), faults={})
    fake.faults = {6: "refused"}
    r = v1.protect(fake, COIN, sl=SL, tp=None, cloid=cloids())
    assert r.code == v1.UNPROTECTED and "ALERT" in text(r) and len(fake.sent) == 1


@pytest.mark.parametrize("fault", ["lost_late", "lost_applied", "lost_dropped"])
def test_protect_with_a_lost_answer_waits_out_the_expiry_and_reads_once_more(fault):
    sc = Scenario("bare", prior=D(2))
    fake = FakeV1(sc, {_first_send(sc, _protect): fault})
    r = _protect(fake)
    assert len(fake.sent) == 1 and fake.pending == []
    assert fake.now > fake.expiries[0] + v1.SKEW_MS
    assert (r.code == v1.OK) == fake.covered()
    assert r.code in (v1.OK, v1.UNPROTECTED, v1.UNKNOWN)


# --- the clock and the expiry (A) ---------------------------------------------------------------------------------


def test_every_send_carries_its_expiry():
    fake = FakeV1(Scenario("bare", prior=D(2)))
    v1.protect(fake, COIN, sl=SL, tp=None, cloid=cloids())
    assert fake.expires_in == [v1.EXPIRES_MS]


def test_a_clock_off_the_venues_refuses_before_any_send():
    fake = FakeV1(Scenario("bare", prior=D(2), clock_skew_ms=v1.SKEW_MS + 1))
    r = v1.protect(fake, COIN, sl=SL, tp=None, cloid=cloids())
    assert r.code == v1.REFUSED and fake.sent == [] and "clock" in text(r)


# --- order -----------------------------------------------------------------------------------------------------------


def test_an_ioc_that_fills_in_full_ends_under_a_position_stop_too():
    fake = FakeV1(Scenario("full"))
    r = order(fake)
    assert r.code == v1.OK and fake.pos == D(2) and fake.covered()
    assert [a["grouping"] for a in fake.sent] == [
        "normalTpsl",
        "positionTpsl",
    ]  # its own legs are not read as cover


def test_an_ioc_that_fills_in_part_is_protected_in_the_same_run():
    fake = FakeV1(Scenario("part", ioc_fill=D("0.5")))
    r = order(fake)
    assert fake.pos == D(1) and fake.covered() and r.code == v1.OK
    assert [a["grouping"] for a in fake.sent] == ["normalTpsl", "positionTpsl"]


def test_an_ioc_that_fills_in_part_ends_quietly_while_the_venue_keeps_its_legs():
    """The venue ends it `filled` with a size left, and its legs stay (86 of 86 such entries of other accounts, read
    2026-12-24). It cannot fill again: no cancel, no "may still rest", and hxt's own stop is the cover."""
    fake = FakeV1(Scenario("part", ioc_fill=D("0.5")))
    r = order(fake)
    text = "\n".join(r.lines)
    assert r.code == v1.OK and "may still rest" not in text
    assert not any(a["type"] == "cancelByCloid" for a in fake.sent)
    legs = [o for o in fake.orders.values() if o.parent is not None]
    assert legs and all(o.status == "open" and o.sz == D(2) for o in legs) and fake.covered()
    for o in fake.orders.values():  # the cover is hxt's own stop: the legs alone are none
        if o.parent is None and o.reduce_only:
            o.status = "canceled"
    assert not fake.covered()


@pytest.mark.parametrize("fault", ["refused", "lost_dropped"])
@pytest.mark.parametrize("flag", ["listing_no_cloid", "listing_wrong_cloid"])
def test_cancel_does_not_call_a_resting_order_gone_on_filled_with_a_size_left(flag, fault):
    """Grok, 2026-12-24: the listing shows the order under no id or another one, orderStatus names it filled with a size
    left, and the cancel does not land (T2 and T8 false). The order still rests, so the end is not 0."""
    from tests import test_v1_sweep as sw

    run, setup = sw._cancel(D("0.5"))
    sc = Scenario("cancel_part", status_as="filled", **{flag: True})
    fake = FakeV1(sc)
    setup(fake)
    run(fake)
    ends = []
    for n in range(1, fake.n + 1):
        f = FakeV1(sc, {n: fault})
        setup(f)
        r = run(f)
        ends.append((n, r.code, bool(f._entries())))
    if fault == "refused":  # a lost cancel is sent again and lands
        assert any(rests for _, _, rests in ends)
    assert not [e for e in ends if e[1] == v1.OK and e[2]], ends


@pytest.mark.parametrize(
    ("total", "left", "sent", "doubted"),
    [
        ("1", "1", True, False),  # the answer and orderStatus give the same fill
        ("1.5", "1", True, True),  # they do not
        (None, "1", True, True),  # a lost answer, or `resting`
        (None, "1", False, True),  # an order only named to `cancel`: it may rest
        ("1", "0", True, False),
        (None, "2", False, True),  # nothing filled at all
        ("3", "-1", True, True),
    ],
)
def test_filled_with_a_size_left_is_believed_only_when_nothing_contradicts_it(total, left, sent, doubted):
    run = v1._Run(None, "xyz:TSLA", entry_sent=sent, entry_filled=None if total is None else D(total))
    assert run.doubts(ex.OrderState("filled", D(left), D(2))) is doubted


def test_an_ioc_that_does_not_fill_exits_2_and_holds_nothing():
    fake = FakeV1(Scenario("none", ioc_fill=D(0)))
    r = order(fake)
    assert r.code == v1.REFUSED and fake.pos == 0 and len(fake.sent) == 1


def test_the_dangerous_path_a_refused_leg_on_a_filled_entry_alerts():
    fake = FakeV1(Scenario("leg"))
    sl = od.Trigger(D("350.5"), D("350.5"))  # under the limit, through the mark: the venue refuses the leg
    r = order(fake, sl=sl)
    assert fake.pos == D(2) and not fake.covered()
    assert r.code == v1.UNPROTECTED and "ALERT" in text(r) and "close it or set a stop by hand" in text(r)


def test_the_dangerous_path_on_a_resting_entry_cancels_it():
    fake = FakeV1(Scenario("leg_rest"))
    r = order(
        fake,
        tif="Alo",
        limit_px=D(349),
        tp=od.Trigger(D("349.5"), D("349.5")),  # above the limit, under the mark: the venue refuses the leg
        watch=v1.Watch(every_s=5, max_minutes=1),
    )
    assert fake.pos == 0 and not fake._entries() and r.code != v1.OK
    assert fake.sent[-1]["type"] == "cancelByCloid"


def test_a_resting_entry_without_watch_is_refused_with_the_venues_rule():
    fake = FakeV1(Scenario("rest"))
    r = order(fake, tif="Alo", limit_px=D(349))
    assert r.code == v1.REFUSED and fake.sent == [] and "untriggered" in text(r)


def test_an_opposite_side_position_is_refused():
    fake = FakeV1(Scenario("short", prior=D(-2), prior_stop=D(0)))
    r = order(fake)
    assert r.code == v1.REFUSED and fake.sent == []


def test_a_same_side_position_ends_under_one_stop_for_all_of_it():
    fake = FakeV1(Scenario("long", prior=D(2), prior_stop=D(0)))
    r = order(fake)
    assert fake.pos == D(4) and fake.covered() and r.code == v1.OK and fake.added == D(2)


@pytest.mark.parametrize("fault", ["lost_late", "lost_applied", "lost_dropped"])
def test_a_lost_order_answer_never_sends_a_second_entry(fault):
    fake = FakeV1(Scenario("full"), {_first_send(Scenario("full"), order): fault})
    r = order(fake)
    entries = [a for a in fake.sent if a["type"] == "order" and a["grouping"] == "normalTpsl"]
    assert len(entries) == 1 and fake.added <= D(2)
    assert fake.pending == [] and fake.now > fake.expiries[0] + v1.SKEW_MS
    assert (r.code == v1.OK) == (fake.covered() and fake.pos != 0)


def _protect(fake):
    return v1.protect(fake, COIN, sl=SL, tp=None, cloid=cloids())


def _first_send(sc, run):
    """The call number of a command's first send, read from a plain run."""
    fake = FakeV1(sc)
    sends = []
    real = fake.send
    fake.send = lambda action, expires_after: (sends.append(fake.n + 1), real(action, expires_after))[1]
    run(fake)
    return sends[0]


# --- the watch (D) -------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("budget,every", [(600, 5), (1200, 3), (1000, 3)])
def test_the_watch_interval_follows_the_budget(budget, every):
    assert v1.watch_every(budget) == every


def test_a_budget_too_small_for_the_longest_interval_refuses_the_watch():
    with pytest.raises(od.PlanRefused, match="budget_per_minute"):
        v1.watch_every(500)


def test_the_watch_protects_a_part_fill_within_one_poll_and_ends_covered():
    fake = FakeV1(Scenario("rest", rest_fill_at={1: D("0.5"), 3: D("0.5")}))
    r = order(fake, tif="Alo", limit_px=D(349), watch=v1.Watch(every_s=5, max_minutes=1))
    assert r.code == v1.OK and fake.pos == D(2) and fake.covered()
    assert fake.max_bare_ms <= 5_000 + 1_000


def test_the_watch_at_its_time_limit_protects_then_cancels_the_rest():
    fake = FakeV1(Scenario("rest", rest_fill_at={1: D("0.5")}))
    r = order(fake, tif="Alo", limit_px=D(349), watch=v1.Watch(every_s=5, max_minutes=1))
    assert fake.pos == D(1) and fake.covered() and not fake._entries() and r.code == v1.OK
    kinds = [a.get("grouping", a["type"]) for a in fake.sent]
    assert kinds[-1] == "cancelByCloid" and kinds.count("positionTpsl") == 1


def test_the_watch_whose_protect_fails_cancels_the_rest_and_never_loops():
    sc = Scenario("rest", rest_fill_at={1: D("0.5")})
    fake = FakeV1(sc)
    fake.faults = {n: "refused" for n in range(8, 200)}  # every send after the entry is refused
    r = order(fake, tif="Alo", limit_px=D(349), watch=v1.Watch(every_s=5, max_minutes=1))
    protects = [a for a in fake.sent if a.get("grouping") == "positionTpsl"]
    assert len(protects) == 1 and fake.sent[-1]["type"] == "cancelByCloid"
    # the cancel was refused too: the entry still rests and can still fill, so the end is UNKNOWN, not 5
    assert r.code == v1.UNKNOWN and "UNPROTECTED" in "\n".join(r.lines) and fake._entries()


def test_the_kill_switch_ends_the_watch_with_protect_then_cancel():
    fake = FakeV1(Scenario("rest"))
    fake.killed = True  # set before the first poll: nothing filled, the entry is cancelled
    r = order(fake, tif="Alo", limit_px=D(349), watch=v1.Watch(every_s=5, max_minutes=1))
    assert not fake._entries() and fake.pos == 0 and r.code == v1.OK and fake.polls == 0


# --- cancel ----------------------------------------------------------------------------------------------------------


def _resting(fake, filled=None):
    entry = fake._new(is_buy=True, sz=D(2), reduce_only=False, kind="limit", px=D(349), tif="Alo",
                      cloid="0x" + "a" * 32)  # fmt: skip
    leg = fake._new(is_buy=False, sz=D(2), reduce_only=True, kind="sl", px=D(330), trigger_px=D(330),
                    parent=entry.oid, cloid="0x" + "b" * 32)  # fmt: skip
    leg.status = "waiting"
    if filled:
        fake._fill(entry, filled)
    return entry, leg


def test_cancel_of_an_unfilled_entry_takes_its_legs():
    fake = FakeV1(Scenario("flat"))
    entry, leg = _resting(fake)
    r = v1.cancel(fake, COIN, entry.cloid, sl=SL, tp=None, cloid=cloids())
    assert r.code == v1.OK and entry.status == leg.status == "canceled"


def test_cancel_of_a_part_filled_entry_protects_first():
    fake = FakeV1(Scenario("flat"))
    entry, _ = _resting(fake, D("0.5"))
    r = v1.cancel(fake, COIN, entry.cloid, sl=SL, tp=None, cloid=cloids())
    assert r.code == v1.OK and fake.covered() and entry.status == "canceled"
    assert [a.get("grouping", a["type"]) for a in fake.sent] == ["positionTpsl", "cancelByCloid"]


def test_cancel_sends_the_cancel_even_when_protect_fails():
    fake = FakeV1(Scenario("flat"))
    entry, _ = _resting(fake, D("0.5"))
    r = v1.cancel(fake, COIN, entry.cloid, sl=od.Trigger(D(355), D(355)), tp=None, cloid=cloids())
    assert r.code == v1.UNPROTECTED and entry.status == "canceled" and "ALERT" in text(r)


def test_cancel_without_a_stop_on_a_bare_fill_still_cancels_and_says_so():
    fake = FakeV1(Scenario("flat"))
    entry, _ = _resting(fake, D("0.5"))
    r = v1.cancel(fake, COIN, entry.cloid, sl=None, tp=None, cloid=cloids())
    assert r.code == v1.UNPROTECTED and entry.status == "canceled" and "--sl" in text(r)
