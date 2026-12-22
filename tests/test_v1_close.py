"""`hxt close`: one reduce-only IOC for the whole position, then a read that decides. The engine against the fake
venue, every call failing in turn, and the command over the mock venue."""

from __future__ import annotations

import copy
import json
from decimal import Decimal as D

import httpx
import pytest
from tests.test_cli import run, write_config
from tests.test_request_budget import SNAP, Clock, World
from tests.v1fake import COIN, FakeV1, Scenario

from hxt import orders as od
from hxt import v1
from hxt.sessions import Phase

BAND = D(100)
ZERO = D(0)
HELD = Scenario("held", prior=D(2), prior_stop=ZERO)
BARE = Scenario("bare", prior=D(2))
PART = Scenario("part", prior=D(2), prior_stop=ZERO, ioc_fill=D("0.5"))
PART_BARE = Scenario("part, bare", prior=D(2), ioc_fill=D("0.5"))
NO_BUYER = Scenario("no buyer", prior=D(2), prior_stop=ZERO, ioc_fill=ZERO)
SHORT = Scenario("short", prior=D(-2), prior_stop=ZERO)
FAULTS = (
    "error", "interrupt_read", "refused", "lost_applied", "lost_dropped", "lost_late", "garbled", "garbled_late",
    "waiting_late", "nonobject_late", "key_refused", "interrupt", "interrupt_before", "interrupt_unposted", "ok_late",
)  # fmt: skip


def close(fake):
    return v1.close(fake, COIN, band_bps=BAND, builder=None, cloid=od.new_cloid_factory("00000000000000a1"))


def text(r):
    return "\n".join(r.lines)


@pytest.mark.parametrize("sc", [HELD, BARE, SHORT], ids=lambda s: s.name)
def test_it_closes_the_whole_position_with_one_reduce_only_order(sc):
    f = FakeV1(sc)
    r = close(f)
    assert r.code == v1.OK and f.pos == 0 and "nothing held" in text(r)
    (action,) = f.sent
    (o,) = action["orders"]
    assert (
        o["r"] is True and o["t"] == {"limit": {"tif": "Ioc"}} and D(o["s"]) == 2 and o["b"] is (sc.prior < 0)
    )
    assert D(o["p"]) == (D("353.5") if sc.prior < 0 else D("346.5"))  # 1 % through the mark of 350


def test_flat_sends_nothing():
    f = FakeV1(Scenario("flat"))
    r = close(f)
    assert r.code == v1.OK and f.sent == [] and "nothing held" in text(r)


@pytest.mark.parametrize(
    ("sc", "code"), [(PART, v1.COVERED_WOUND_DOWN), (PART_BARE, v1.UNPROTECTED)], ids=lambda s: str(s)[:20]
)
def test_a_part_fill_never_reads_as_closed(sc, code):
    f = FakeV1(sc)
    r = close(f)
    assert r.code == code and f.pos == 1 and "NOT CLOSED: 1.000 of 2 is still held" in text(r)


def test_no_buyer_is_a_refusal_that_says_what_is_held():
    f = FakeV1(NO_BUYER)
    r = close(f)
    assert r.code == v1.REFUSED and f.pos == 2 and "NOT CLOSED: 2 of 2 is still held" in text(r)


def test_a_refused_close_of_a_bare_position_is_unprotected():
    f = FakeV1(BARE, faults={6: "refused"})
    r = close(f)
    assert len(f.sent) == 1 and r.code == v1.UNPROTECTED and f.pos == 2


def test_a_stop_that_fires_first_leaves_it_closed():
    f = FakeV1(HELD)
    real = f.send

    def stop_fires_first(action, expires_in_ms):
        f.pos = ZERO
        for o in f.orders.values():
            o.status = "canceled"
        return real(action, expires_in_ms)

    f.send = stop_fires_first
    r = close(f)
    assert r.code == v1.OK and f.pos == 0 and len(f.sent) == 1


def test_an_answer_of_refused_does_not_outrank_the_book():
    f = FakeV1(HELD, faults={6: "err_applied"})
    r = close(f)
    assert len(f.sent) == 1 and r.code == v1.OK and f.pos == 0


def test_a_position_read_that_lags_the_fill_is_read_again():
    f = FakeV1(HELD)
    real = f.held

    def lagging(coin):  # the fill shows only once the send has expired
        now = real(coin)
        return (D(2), D(350)) if f.sent and f.now < f.expiries[-1] else now

    f.held = lagging
    r = close(f)
    assert r.code == v1.OK and f.pos == 0 and "NOT CLOSED" not in text(r)


def test_an_entry_that_still_rests_is_named():
    f = FakeV1(HELD)
    f._new(is_buy=True, sz=D(1), reduce_only=False, kind="limit", px=D(300), tif="Gtc", cloid="0x" + "e" * 32)
    r = close(f)
    assert r.code == v1.OK and f.pos == 0 and "can open a position again" in text(r)


def test_a_clock_off_the_venues_sends_nothing():
    f = FakeV1(Scenario("skew", prior=D(2), prior_stop=ZERO, clock_skew_ms=v1.SKEW_MS + 1_000))
    assert close(f).code == v1.REFUSED and f.sent == []


@pytest.mark.parametrize("sc", [HELD, BARE, SHORT, PART, PART_BARE, NO_BUYER], ids=lambda s: s.name)
def test_every_call_failing_in_turn(sc):
    """Whatever goes wrong at whichever call: one POST at most, never past flat, and a code that tells the truth even
    about what lands after the command has exited."""
    clean = FakeV1(sc)
    close(clean)
    seen = set()
    for n in range(1, clean.n + 6):
        for fault in FAULTS:
            f = FakeV1(sc, faults={n: fault})
            r = close(f)
            pos_at_exit = f.pos
            f.after_exit()
            where = f"{sc.name}, {fault} at call {n}: code {r.code}, held {f.pos}\n{text(r)}"
            assert f.pos == pos_at_exit, where  # nothing lands after the exit
            assert len(f.sent) <= 1 and all(o["r"] for a in f.sent for o in a["orders"]), where
            assert f.pos == 0 or (f.pos > 0) == (sc.prior > 0), where
            if r.code == v1.OK:
                assert f.pos == 0, where
            elif r.code in (v1.COVERED_WOUND_DOWN, v1.REFUSED):
                assert (f.pos and f.covered()) or not f.sent, where
            elif r.code == v1.UNPROTECTED:
                assert f.pos and not f.covered(), where
            else:
                assert r.code == v1.UNKNOWN, where
            seen.add(r.code)
    assert v1.UNKNOWN in seen and len(seen) >= 2


def test_a_filled_answer_the_book_never_shows_is_not_called_unclosed():
    f = FakeV1(HELD)
    real = f.held

    def stale(coin):
        now = real(coin)
        return (D(2), D(350)) if f.sent else now

    f.held = stale
    r = close(f)
    assert "NOT CLOSED" not in text(r) and "answered filled" in text(r) and r.code == v1.UNKNOWN


def test_a_filled_answer_against_a_position_on_the_other_side_is_unknown():
    f = FakeV1(Scenario("part", prior=D(2), prior_stop=D(0), ioc_fill=D("0.5")))
    real = f.held

    def negated(coin):
        sz, px = real(coin)
        return (-sz, px) if f.sent and sz else (sz, px)

    f.held = negated
    r = close(f)
    assert "NOT CLOSED" not in text(r) and r.code == v1.UNKNOWN


@pytest.mark.parametrize("held", [D(2), D(-2)])
def test_a_part_fill_the_book_agrees_with_says_what_is_left(held):
    r = close(FakeV1(Scenario("part", prior=held, prior_stop=D(0), ioc_fill=D("0.5"))))
    assert r.code == v1.COVERED_WOUND_DOWN and "of 2 is still held" in text(r) and "UNKNOWN" not in text(r)


# --- the command -------------------------------------------------------------------------------------------------


def _cfg(tmp_path, live=True, **kw):
    return str(write_config(tmp_path, live=live, **kw))


def cli_config(tmp_path):
    from hxt import config

    return config.load(write_config(tmp_path))


def drifted_market(mark, mid="same"):
    from hxt import markets as mk

    world = _drifted(World(Clock()), mark, mid)
    return mk.parse_meta_and_ctxs(world.meta, "xyz", mk.dex_index(SNAP["perpDexs"], "xyz"))["xyz:TSLA"]


def _held(size="1"):
    world = World(Clock())
    world.pos = D(size)
    return world


def _argv(cfg, *more):
    return ["close", "--config", cfg, "--coin", "xyz:TSLA", *more]


def test_the_command_is_dry_without_live(tmp_path):
    code, lines, world = run(tmp_path, _argv(_cfg(tmp_path, live=False)), world=_held())
    assert code == 0 and world.exchange_log == [] and any("would close 1" in x for x in lines)


def test_the_command_closes_live(tmp_path):
    code, _, world = run(tmp_path, _argv(_cfg(tmp_path), "--live"), world=_held())
    assert code == v1.OK and world.pos == 0
    (action,) = world.actions
    assert action["orders"][0]["r"] is True and action["grouping"] == "na" and "builder" in action


def test_a_set_kill_switch_does_not_trap_the_position(tmp_path):
    cfg = _cfg(tmp_path)
    (tmp_path / "state").mkdir(exist_ok=True)
    (tmp_path / "state" / "STOP").touch()
    code, _, world = run(tmp_path, _argv(cfg, "--live"), world=_held())
    assert code == v1.OK and world.pos == 0


def test_a_missing_fee_approval_does_not_trap_the_position(tmp_path):
    world = _held()
    world.max_fee = 0
    code, lines, world = run(tmp_path, _argv(_cfg(tmp_path), "--live"), world=world)
    assert code == v1.OK and world.pos == 0 and "builder" not in world.actions[0]
    assert any("without the builder fee" in x for x in lines)


# --- what must not trap the position ---


def _drifted(world, mark, mid="same"):
    """The market has left the oracle (353.86), as it does with the underlying's exchange closed."""
    meta = copy.deepcopy(SNAP["metaAndAssetCtxs"]["xyz"])
    i = next(i for i, u in enumerate(meta[0]["universe"]) if u["name"] == "xyz:TSLA")
    meta[1][i]["markPx"], meta[1][i]["midPx"] = mark, mark if mid == "same" else mid
    world.meta = meta
    return world


@pytest.mark.parametrize("mark", ["340.00", "370.00"])
@pytest.mark.parametrize("size", ["1", "-1"])
def test_a_market_far_from_its_oracle_does_not_trap_the_position(tmp_path, mark, size):
    code, lines, world = run(tmp_path, _argv(_cfg(tmp_path), "--live"), world=_drifted(_held(size), mark))
    assert code == v1.OK and world.pos == 0, "\n".join(lines)
    px = D(world.actions[0]["orders"][0]["p"])
    assert abs(px - D(mark)) / D(mark) <= D("0.0101")  # priced off the market, never far through it


def test_only_a_close_may_leave_the_oracle_band(tmp_path):
    from hxt.guard import GuardRefused
    from hxt.send import guard_action

    cfg = cli_config(tmp_path)
    m = drifted_market("340.00")
    action = od.flatten(m, position=D(1), band_bps=D(100), builder=None, cloid=od.new_cloid_factory())
    kw = dict(limits=cfg.guard, market=m, phase=Phase.REGULAR, position=D(1))
    with pytest.raises(GuardRefused):
        guard_action(action, **kw)
    guard_action(action, **kw, closing=True)
    far = od.flatten(m, position=D(1), band_bps=D(400), builder=None, cloid=od.new_cloid_factory())
    with pytest.raises(GuardRefused):  # past the exit band from both the oracle and the mark
        guard_action(far, **kw, closing=True)


def test_a_closing_guard_still_refuses_what_could_open_or_flip(tmp_path):
    from hxt.guard import GuardRefused
    from hxt.send import guard_action

    cfg = cli_config(tmp_path)
    m = drifted_market("353.77")
    sell = od.flatten(m, position=D(2), band_bps=D(100), builder=None, cloid=od.new_cloid_factory())
    for phase in Phase:
        kw = dict(limits=cfg.guard, market=m, phase=phase, closing=True)
        guard_action(sell, **kw, position=D(1))  # shrunk meanwhile: the venue clips a reduce-only order
        for held in (D(0), D(-1)):
            with pytest.raises(GuardRefused):
                guard_action(sell, **kw, position=held)
        opening = copy.deepcopy(sell)
        opening["orders"][0]["r"] = False
        with pytest.raises(GuardRefused):
            guard_action(opening, **kw, position=D(2))


@pytest.mark.parametrize(("left", "sent"), [("1", 1), ("0", 0)])
def test_a_position_that_shrinks_before_the_send_still_closes(tmp_path, left, sent):
    world = _held("2")
    real, reads = world.info, []

    def shrink(request):
        if json.loads(request.content)["type"] == "clearinghouseState":
            reads.append(1)
            if len(reads) == 3:  # the guard's own read, after the book's two
                world.pos = D(left)
        return real(request)

    world.info = shrink
    code, lines, world = run(tmp_path, _argv(_cfg(tmp_path), "--live"), world=world)
    assert code == v1.OK and world.pos == 0 and len(world.exchange_log) == sent, "\n".join(lines)


def test_an_unread_fee_approval_does_not_stop_the_close(tmp_path):
    world = _held()
    real = world.info

    def no_fee(request):
        if json.loads(request.content)["type"] == "maxBuilderFee":
            return httpx.Response(500, json={"err": "down"})
        return real(request)

    world.info = no_fee
    code, lines, world = run(tmp_path, _argv(_cfg(tmp_path), "--live"), world=world)
    assert code == v1.OK and world.pos == 0 and "builder" not in world.actions[0], "\n".join(lines)
    assert any("without the builder fee" in x for x in lines)


def test_a_dry_run_says_what_a_live_run_would_refuse(tmp_path):
    world = _held()
    world.time_ms += 60_000
    code, lines, world = run(tmp_path, _argv(_cfg(tmp_path, live=False)), world=world)
    assert code == v1.REFUSED and any("clock" in x for x in lines)


@pytest.mark.parametrize("mid", ["353.70", None])
@pytest.mark.parametrize("mark", ["1.00", "50000"])
@pytest.mark.parametrize("live", [True, False])
def test_a_mark_the_book_does_not_confirm_never_prices_a_close(tmp_path, mark, mid, live):
    world = _drifted(_held(), mark, mid)
    argv = _argv(_cfg(tmp_path, live=live), *(["--live"] if live else []))
    code, lines, world = run(tmp_path, argv, world=world)
    assert world.exchange_log == [] and world.pos == 1 and code != v1.OK
    assert any("the venue's own page" in x for x in lines), "\n".join(lines)


def test_a_position_that_flipped_before_the_send_is_not_called_what_is_left(tmp_path):
    world = _held("2")
    real, reads = world.info, []

    def flip(request):
        if json.loads(request.content)["type"] == "clearinghouseState":
            reads.append(1)
            if len(reads) == 3:
                world.pos = D(-1)
        return real(request)

    world.info = flip
    code, lines, world = run(tmp_path, _argv(_cfg(tmp_path), "--live"), world=world)
    assert code == v1.UNPROTECTED and world.exchange_log == [] and world.pos == -1
    assert not any("is still held" in x for x in lines) and any("was 2 and is now -1" in x for x in lines)


def test_the_fee_read_is_given_two_seconds_and_no_more(tmp_path):
    world = _held()
    real, waits = world.info, {}

    def spy(request):
        waits.setdefault(json.loads(request.content)["type"], request.extensions["timeout"]["read"])
        return real(request)

    world.info = spy
    code, _, world = run(tmp_path, _argv(_cfg(tmp_path), "--live"), world=world)
    assert code == v1.OK and waits["maxBuilderFee"] == 2.0 and waits["clearinghouseState"] == 10.0
