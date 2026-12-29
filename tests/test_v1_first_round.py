"""The first round of checks on v1, its findings restated here:
1. a normalTpsl child, still listed and untriggered after its parent has gone, counted as cover;
2. a 200 answer of unknown shape was not waited out as lost, and the expiry was computed from the clock, not the nonce;
3. the watch's wind-down exited 0 with the remainder still live, and Ctrl-C during the expiry wait escaped;
4. --every below the budget's floor was not refused, and a live order printed client ids it did not send."""

from __future__ import annotations

import json
from decimal import Decimal

import pytest
from tests.test_cli import ORDER, REGULAR, run, write_config
from tests.test_request_budget import Clock, World
from tests.v1fake import COIN, FakeV1, Scenario

from hxt import config as cf
from hxt import orders as od
from hxt import v1

D = Decimal
SL = od.Trigger(D(330), D(330))
TP = od.Trigger(D(380), D(380))
WATCH = v1.Watch(every_s=5, max_minutes=1)


def cloids():
    return od.new_cloid_factory("00000000000000c4")


def order(fake, **kw):
    args = dict(
        is_buy=True, size=D(2), limit_px=D(351), tif="Ioc", sl=SL, tp=TP, builder=None, cloid=cloids()
    )
    args.update(kw)
    return v1.order(fake, COIN, **args)


def text(r):
    return "\n".join(r.lines)


# --- 1: only a position TP/SL is cover ----------------------------------------------------------------------------


def test_1_a_lingering_child_of_a_cancelled_parent_is_not_cover():
    fake = FakeV1(Scenario("linger", ioc_fill=D("0.5"), ioc_part_canceled=True, children_linger=True))
    r = order(fake)
    assert fake.pos == D(1) and fake.covered() and r.code == v1.OK
    assert [a["grouping"] for a in fake.sent] == ["normalTpsl", "positionTpsl"]


def test_1_status_does_not_count_a_lingering_child():
    fake = FakeV1(Scenario("linger", prior=D(1), children_linger=True))
    parent = fake._new(
        is_buy=True, sz=D(2), reduce_only=False, kind="limit", px=D(349), tif="Alo", cloid=None
    )
    child = fake._new(is_buy=False, sz=D(2), reduce_only=True, kind="sl", px=D(330), trigger_px=D(330),
                      parent=parent.oid, cloid=None)  # fmt: skip
    child.status = "waiting"
    fake._cancel(parent)
    r = v1.status(fake, COIN)
    assert r.code == v1.UNPROTECTED and "UNPROTECTED" in text(r)


def test_1_a_plain_stop_is_not_cover_even_with_no_entry_resting():
    row = {
        "coin": COIN, "isPositionTpsl": False, "isTrigger": True, "limitPx": "330", "oid": 1, "orderType": "Stop Market",
        "origSz": "2", "reduceOnly": True, "side": "A", "sz": "2", "timestamp": 1, "triggerCondition": "N/A",
        "triggerPx": "330",
    }  # fmt: skip
    book = v1.Book(position=D(2), entry_px=D(350), orders=tuple(v1.parse_open_orders([row], COIN)))
    assert not book.covered


# --- 2: an answer of unknown shape is lost; the expiry is the nonce's -----------------------------------------------


def _first_send(sc, run_fn):
    fake = FakeV1(sc)
    at = []
    real = fake.send
    fake.send = lambda action, expires_in_ms: (at.append(fake.n + 1), real(action, expires_in_ms))[1]
    run_fn(fake)
    return at[0]


@pytest.mark.parametrize("fault", ["garbled", "garbled_late"])
def test_2_an_ok_answer_of_unknown_shape_is_waited_out(fault):
    sc = Scenario("full")
    fake = FakeV1(sc, {_first_send(sc, order): fault})
    r = order(fake)
    assert fake.now > fake.expiries[0] + v1.SKEW_MS  # the read that decides came after the expiry
    fake.after_exit()
    assert (r.code == v1.OK) == (fake.pos != 0 and fake.covered())
    assert r.code != v1.OK or fake.covered()


def test_2_the_expiry_follows_the_nonce_not_the_clock():
    sc = Scenario("ahead", prior=D(2), nonce_ahead_ms=15_000)
    fake = FakeV1(
        sc, {_first_send(sc, lambda f: v1.protect(f, COIN, sl=SL, tp=None, cloid=cloids())): "lost_late"}
    )
    v1.protect(fake, COIN, sl=SL, tp=None, cloid=cloids())
    assert fake.now > fake.expiries[0] + v1.SKEW_MS and fake.pending == []


def test_2_every_send_asks_for_the_same_expiry():
    fake = FakeV1(Scenario("part", ioc_fill=D("0.5")))
    order(fake)
    assert fake.expires_in == [v1.EXPIRES_MS] * len(fake.sent) and len(fake.sent) == 2


# --- 3: the watch's wind-down reads the entry gone; Ctrl-C does not cut the expiry wait ------------------------------


def test_3_a_wind_down_whose_cancel_is_refused_does_not_exit_0():
    sc = Scenario("rest", rest_fill_at={1: D("0.5")})
    fake = FakeV1(sc)
    real = fake.send

    def refuse_cancels(action, expires_in_ms):
        if action["type"] == "cancelByCloid":
            fake._tick()
            fake.sent.append(action)
            fake.expires_in.append(expires_in_ms)
            fake.expiries.append(fake.now + expires_in_ms)
            return {"status": "err", "response": "fake: refused"}
        return real(action, expires_in_ms)

    fake.send = refuse_cancels
    r = order(fake, tif="Alo", limit_px=D(349), watch=WATCH)
    assert fake._entries() and r.code != v1.OK and "UNKNOWN" in text(r)


def test_3_the_kill_switch_after_a_fill_protects_then_cancels():
    fake = FakeV1(Scenario("rest", rest_fill_at={1: D("0.5")}, kill_at_poll=2))
    r = order(fake, tif="Alo", limit_px=D(349), watch=WATCH)
    assert r.code == v1.OK and fake.pos == D(1) and fake.covered() and not fake._entries()
    assert fake.polls <= 3 and "kill switch" in text(r)


def test_3_ctrl_c_during_the_expiry_wait_does_not_escape():
    sc = Scenario("bare", prior=D(2), interrupt_at_sleep=1)
    fake = FakeV1(sc, {_first_send(Scenario("bare", prior=D(2)), lambda f: v1.protect(f, COIN, sl=SL, tp=None, cloid=cloids())): "lost_late"})  # fmt: skip
    r = v1.protect(fake, COIN, sl=SL, tp=None, cloid=cloids())
    assert fake.now > fake.expiries[0] + v1.SKEW_MS and r.code in (v1.OK, v1.UNPROTECTED, v1.UNKNOWN)


def test_3_ctrl_c_in_the_watch_protects_then_cancels():
    fake = FakeV1(Scenario("rest", rest_fill_at={1: D("0.5")}, interrupt_at_sleep=2))
    r = order(fake, tif="Alo", limit_px=D(349), watch=WATCH)
    assert r.code == v1.OK and fake.covered() and not fake._entries() and "interrupted" in text(r)


# --- 4: the command line -------------------------------------------------------------------------------------------


def test_4_every_below_the_budgets_floor_is_refused(tmp_path):
    argv = ["order", "--config", str(write_config(tmp_path, live=True)), *ORDER, "--tif", "Alo", "--watch", "--every",
            "1", "--live"]  # fmt: skip
    code, lines, world = run(tmp_path, argv)
    assert code == v1.REFUSED and "budget_per_minute" in lines[-1] and world.exchange_log == []


def test_4_a_live_order_prints_only_the_client_ids_it_sent(tmp_path):
    _, lines, world = run(
        tmp_path, ["order", "--config", str(write_config(tmp_path, live=True)), *ORDER, "--live"]
    )
    printed = json.loads(next(x for x in lines if x.startswith("action: "))[len("action: ") :])
    assert [o["c"] for o in printed["orders"]] == [o["c"] for o in world.actions[0]["orders"]]


def test_4_the_expiry_on_the_wire_is_the_nonce_plus_ten_seconds(tmp_path):
    """A nonce file ahead of the clock (a nonce from a later run, or a clock that went back) moves the expiry too."""
    config = write_config(tmp_path, live=True)
    nonce_file = cf.load(config).nonce_file
    nonce_file.parent.mkdir(parents=True, exist_ok=True)
    nonce_file.write_text(json.dumps({"nonce": int(REGULAR.timestamp() * 1000) + 15_000}))
    world = World(Clock())
    payloads = []
    real = world.exchange

    def capture(request):
        payloads.append(json.loads(request.content))
        return real(request)

    world.exchange = capture
    run(tmp_path, ["order", "--config", str(config), *ORDER, "--live"], world=world)
    assert payloads and all(p["expiresAfter"] - p["nonce"] == v1.EXPIRES_MS for p in payloads)
