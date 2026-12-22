"""An outside review of the order-working engine (2026-12-17) found fourteen defects or risks; these are its tests,
one or more per finding, numbered as the review numbers them. Every test here failed on the engine the review read;
each names the guarantee it holds."""

from __future__ import annotations

import json
import math
from decimal import Decimal as D

import httpx
import pytest
from tests.test_cli import PEG, run, write_config
from tests.test_peg import FakeVenue, engine, last_bracket, ok
from tests.test_request_budget import SNAP, Clock, World, build

from hxt import cli, peg
from hxt import exchange as ex
from hxt.info import InfoClient
from hxt.peg import End
from hxt.status import StatusStop


def entries(v) -> list[dict]:
    return [a for a in v.sent if a.get("grouping") == "na"]


def brackets(v) -> list[dict]:
    return [a for a in v.sent if a.get("grouping") == "positionTpsl"]


def run_until_end(e, steps=10):
    for _ in range(steps):
        if e.step() is not None:
            break
    return e.end


def _land_then_timeout(v):
    def answer(action):
        v._accept(action)
        raise ex.TransportUnknown("timeout after the order landed")

    return answer


# --- 1. unknown is not "not placed" ----------------------------------------------------------------------------


def test_1_no_such_order_after_a_transport_error_frees_no_new_entry():
    v = FakeVenue()
    e = engine(v)
    v.script = [_land_then_timeout(v)]
    v.hide_orders = True  # the order landed, but orderStatus does not show it yet
    e.step()
    first = entries(v)[0]["orders"][0]["c"]
    for _ in range(6):
        if e.step() is not None:
            break
    assert len(entries(v)) == 1  # never a second client id while the first one's fate is unknown
    assert e.end is End.STOPPED
    assert first in e.alerts[-1] and "not read back" in e.alerts[-1]
    assert "the entry is cancelled" not in e.alerts[-1] and "nothing filled" not in e.alerts[-1]
    assert first in e.open_report()


def test_1_an_entry_that_shows_up_later_is_the_entry_and_is_cancelled_on_the_way_out():
    v = FakeVenue()
    e = engine(v)
    v.script = [_land_then_timeout(v)]
    v.hide_orders = True
    e.step()
    v.hide_orders = False  # it shows up
    e.step()
    assert len(entries(v)) == 1
    first = entries(v)[0]["orders"][0]["c"]
    assert e.expire("stopped from the keyboard") is End.STOPPED
    assert v.orders[first] == "canceled"
    assert "the entry is cancelled" in e.alerts[-1]


def test_1_the_wind_down_never_says_cancelled_for_an_entry_it_did_not_read_back():
    v = FakeVenue()
    e = engine(v)
    v.script = [_land_then_timeout(v)]
    v.hide_orders = True
    e.step()
    first = entries(v)[0]["orders"][0]["c"]
    assert e.expire("stopped from the keyboard") is End.STOPPED
    assert any(a["type"] == "cancelByCloid" and a["cancels"][0]["cloid"] == first for a in v.sent)
    assert "the entry is cancelled" not in e.alerts[-1]
    assert first in e.alerts[-1] and "not read back" in e.alerts[-1]
    assert "resting entry none" not in e.open_report() and first in e.open_report()


# --- 2. the run counts its own entry fills, not the position --------------------------------------------------


def test_2_a_take_profit_that_closes_a_partial_is_not_bought_back():
    v = FakeVenue()
    e = engine(v)  # total 2
    e.step()
    v.fill(0, "1", status="canceled")  # 1 filled, the rest cancelled
    e.step()  # bracket on 1, a new entry for the remaining 1
    v.pos = D(0)  # the take-profit closes the 1
    v.bid = D("186.20")
    e.step()
    e.step()
    sizes = [a["orders"][0]["s"] for a in entries(v)]
    assert all(s == "1" for s in sizes[1:]), sizes  # never more than what is left of the 2


def test_2_a_position_held_at_the_start_refuses_the_run():
    v = FakeVenue()
    v.pos = D("0.5")
    with pytest.raises(peg.PegRefused, match="starts flat"):
        engine(v)


# --- 3. a replacement entry only after the old client id is read back terminal ----------------------------------


def test_3_a_cancel_error_is_not_a_cancel():
    v = FakeVenue()
    e = engine(v)
    e.step()
    first = entries(v)[0]["orders"][0]["c"]
    v.script = [lambda a: ok([{"error": "Too many cancels. Please try again."}])]
    v.bid = D("186.20")
    e.step()
    assert v.orders[first] == "open" and len(entries(v)) == 1
    e.step()  # the cancel is sent again and answers; the old entry reads back cancelled; then the new one
    assert v.orders[first] == "canceled" and len(entries(v)) == 2
    assert entries(v)[1]["orders"][0]["p"] == "186.2"


def test_3_filled_before_the_position_shows_it_waits_and_does_not_re_enter():
    v = FakeVenue()
    e = engine(v)
    e.step()
    first = entries(v)[0]["orders"][0]["c"]
    v.orders[first] = "filled"  # the order says filled; the position still reads 0
    assert e.step() is None
    assert len(entries(v)) == 1 and not brackets(v)
    v.pos = D(2)
    assert run_until_end(e) is End.DONE
    assert len(entries(v)) == 1 and [o["s"] for o in last_bracket(v)["orders"]] == ["2", "2"]


def test_3_a_position_that_never_shows_the_fill_stops_the_run_and_says_so():
    v = FakeVenue()
    e = engine(v)
    e.step()
    v.orders[entries(v)[0]["orders"][0]["c"]] = "filled"
    assert run_until_end(e) is End.STOPPED
    assert len(entries(v)) == 1 and "position" in e.alerts[-1] and "2" in e.alerts[-1]


# --- 4. a replaced bracket's ids stay recorded until read back terminal --------------------------------------------

NO_CANCEL = lambda a: ok([{"error": "Cannot cancel trigger orders."}] * len(a["cancels"]))  # noqa: E731


def test_4_a_failed_cancel_of_the_old_bracket_is_retried_and_the_run_is_not_done_meanwhile():
    v = FakeVenue()
    e = engine(v)
    e.step()
    v.fill(0, "1")
    e.step()  # bracket on 1
    old = [o["c"] for o in last_bracket(v)["orders"]]
    v.fill(0, "2", status="filled")
    # the new bracket rests; every cancel of the old one in that step errs (its retries, then the end's own cancel)
    v.script = [None] + [NO_CANCEL] * (peg.CANCEL_ATTEMPTS + 1)
    assert e.step() is not End.DONE
    assert all(v.orders[c] == "open" for c in old)
    assert all(c in e.open_report() for c in old)
    assert run_until_end(e) is End.DONE  # the cancel is sent again, answers, and the old legs read back
    assert all(v.orders[c] == "canceled" for c in old)


def test_4_an_old_bracket_that_cannot_be_cancelled_ends_stopped_and_names_its_legs():
    v = FakeVenue()
    e = engine(v)
    e.step()
    v.fill(0, "1")
    e.step()
    old = [o["c"] for o in last_bracket(v)["orders"]]
    v.fill(0, "2", status="filled")
    v.script = [None] + [NO_CANCEL] * 20
    assert run_until_end(e) is End.STOPPED
    assert all(c in e.alerts[-1] for c in old) and "live" in e.alerts[-1]


# --- 5. a fill never ends without a live stop or the user's failure action --------------------------------------


def test_5_a_mark_through_the_stop_still_places_the_stop():
    v = FakeVenue()
    e = engine(v, bracket_retries=0)
    e.step()
    v.fill(0, "1")
    v.mark = D("165")  # through the stop at 170
    e.step()
    b = last_bracket(v)
    assert {o["t"]["trigger"]["tpsl"] for o in b["orders"]} == {"tp", "sl"}
    assert e.end is None and e._failures == 0


def test_5_a_mark_through_the_take_profit_still_places_the_stop():
    v = FakeVenue()
    e = engine(v, bracket_retries=0)
    e.step()
    v.fill(0, "1")
    v.mark = D("201")  # through the take-profit at 200
    e.step()
    assert "sl" in {o["t"]["trigger"]["tpsl"] for o in last_bracket(v)["orders"]}
    assert e.end is None


def test_5_a_take_profit_on_the_wrong_side_of_the_entry_is_dropped_never_the_stop():
    v = FakeVenue()
    e = engine(v, bracket_retries=0)
    e.step()
    v.fill(0, "1")
    v.entry_px = D("200.5")  # the position's entry is above the take-profit
    e.step()
    assert [o["t"]["trigger"]["tpsl"] for o in last_bracket(v)["orders"]] == ["sl"]
    assert any("take-profit" in x for x in e.alerts)


# --- 6. a "filled" answer to a bracket leg is that leg's outcome -------------------------------------------------


def test_6_a_bracket_leg_that_fills_at_once_is_not_a_failure():
    v = FakeVenue()
    e = engine(v, bracket_retries=0)
    e.step()
    v.fill(0, "2", status="filled")

    def stop_fires(action):
        v._accept(action)
        v.orders[action["orders"][1]["c"]] = "filled"
        v.pos = D(0)
        return ok([{"resting": {"oid": 1}}, {"filled": {"totalSz": "2", "avgPx": "169.5", "oid": 2}}])

    v.script = [stop_fires]
    assert run_until_end(e) is End.DONE
    assert len(brackets(v)) == 1 and e._failures == 0
    tp = brackets(v)[0]["orders"][0]["c"]
    assert v.orders[tp] == "canceled"  # the take-profit left over on a flat position is cancelled


def test_6_a_bracket_reconciled_as_filled_after_a_timeout_is_not_a_failure():
    v = FakeVenue()
    e = engine(v, bracket_retries=0)
    e.step()
    v.fill(0, "2", status="filled")

    def land_and_fire(action):
        v._accept(action)
        v.orders[action["orders"][1]["c"]] = "filled"
        v.pos = D(0)
        raise ex.TransportUnknown("timeout")

    v.script = [land_and_fire]
    assert run_until_end(e) is End.DONE
    assert len(brackets(v)) == 1 and e._failures == 0


# --- 7. a stop that is not a clean end brackets the position first ------------------------------------------------


@pytest.mark.parametrize(
    "error",
    [StatusStop("xyz:TSLA is no longer in its dex's universe"), RuntimeError("boom")],
    ids=["status-stop", "unexpected"],
)
def test_7_a_stop_after_a_fill_brackets_the_position_and_says_so(error):
    v = FakeVenue()
    e = engine(v)
    e.step()
    v.fill(0, "1")
    v.market_error = error
    assert e.step() is End.STOPPED
    assert [o["s"] for o in last_bracket(v)["orders"]] == ["1", "1"]
    assert v.orders[entries(v)[0]["orders"][0]["c"]] == "canceled"
    assert type(error).__name__ in e.alerts[-1] and "1 held, under its bracket" in e.alerts[-1]


def test_7_through_the_real_sender_a_halted_market_still_gets_its_bracket(tmp_path):
    """A status stop whose asset id stays good (a deployer's halt) still brackets the position through the real
    sender. A stop that puts the asset id itself in doubt (the market left its universe, or its slot moved) sends
    nothing more on it: see the second read's finding E (test_engine_second_read.py)."""
    import copy

    from hxt.status import StatusWatch

    _, world, venue, e = build(tmp_path, budget=600)
    venue.reads.watch = StatusWatch(frozenset({"xyz:TSLA"}))  # as the command line builds it
    e.step()  # the entry rests
    world.fill(D(1))
    meta = copy.deepcopy(SNAP["metaAndAssetCtxs"]["xyz"])
    (row,) = [u for u in meta[0]["universe"] if u["name"] == "xyz:TSLA"]
    row["isDelisted"] = True  # the deployer halts it: the status watch stops the run
    world.meta = meta
    assert e.step() is End.STOPPED
    kinds = [t for _, t in world.exchange_log]
    assert kinds == ["order", "cancelByCloid", "order"]  # the entry, its cancel, then the position's bracket
    last = world.actions[-1]
    assert last["grouping"] == "positionTpsl" and [o["s"] for o in last["orders"]] == ["1", "1"]
    assert all(o["r"] and "trigger" in o["t"] for o in last["orders"])
    assert "StatusStop" in e.log[-1] and "1 held, under its bracket" in e.log[-1]


# --- 8. non-finite or non-positive float arguments are refused ---------------------------------------------------


@pytest.mark.parametrize("flag", ["--max-minutes", "--every"])
@pytest.mark.parametrize("value", ["nan", "inf", "-inf", "0", "-1"])
def test_8_float_arguments_must_be_finite_and_positive(flag, value):
    with pytest.raises(SystemExit):
        cli.parser().parse_args(["peg", "--config", "x.toml", *PEG, flag, value])
    args = cli.parser().parse_args(["peg", "--config", "x.toml", *PEG, flag, "1.5"])
    assert math.isfinite(getattr(args, flag[2:].replace("-", "_")))


# --- 9. an open-interest cap ends new entries -----------------------------------------------------------------


def test_9_an_open_interest_cap_answer_ends_new_entries():
    v = FakeVenue()
    e = engine(v)
    v.script = [lambda a: ok([{"error": "Order could not immediately match against open interest cap."}])]
    assert run_until_end(e) is End.STOPPED
    assert len(entries(v)) == 1 and "open interest" in e.alerts[-1]


def test_9_an_open_interest_cap_status_on_the_resting_entry_ends_new_entries():
    v = FakeVenue()
    e = engine(v)
    e.step()
    v.orders[entries(v)[0]["orders"][0]["c"]] = "openInterestCapCanceled"
    assert run_until_end(e) is End.STOPPED
    assert len(entries(v)) == 1 and "openInterestCapCanceled" in e.alerts[-1]


# --- 10. a stop larger than the position is replaced by a smaller one, or cancelled at zero ---------------------


def test_10_a_shrinking_position_shrinks_its_bracket_then_cancels_it_at_zero():
    v = FakeVenue()
    e = engine(v)
    e.step()
    v.fill(0, "1")
    e.step()
    b1 = [o["c"] for o in last_bracket(v)["orders"]]
    v.pos = D("0.5")
    e.step()
    assert [o["s"] for o in last_bracket(v)["orders"]] == ["0.5", "0.5"]
    assert all(v.orders[c] == "canceled" for c in b1)
    b2 = [o["c"] for o in last_bracket(v)["orders"]]
    v.pos = D(0)
    e.step()
    assert all(v.orders[c] == "canceled" for c in b2) and len(brackets(v)) == 2


# --- 11. the dex index is re-checked before new exposure -------------------------------------------------------


def test_11_a_moved_dex_refuses_the_next_entry(tmp_path):
    clock, world, _, e = build(tmp_path, budget=600)
    e.step()  # the entry rests
    moved = list(SNAP["perpDexs"])
    xyz = next(i for i, d in enumerate(moved) if d and d.get("name") == "xyz")
    moved.insert(xyz, {"name": "zzz"})  # a new dex ahead of xyz moves it by one
    world.dexs = moved
    clock.t += 31
    world.bid = D("353.65")  # a reprice: the new entry is new exposure
    assert run_until_end(e) is End.STOPPED
    assert [t for _, t in world.exchange_log].count("order") == 1  # the replacement was never sent
    assert "moved" in "\n".join(e.log)


# --- 12. the pacing holds on a closed 60-second window ---------------------------------------------------------


def test_12_no_closed_60_second_window_holds_more_than_the_budget():
    clock = Clock()
    clock.t = 1000.0
    stamps: list[float] = []

    def answer(request):
        stamps.append(clock.t)
        return httpx.Response(200, json=[None])

    info = InfoClient(
        budget_per_minute=60, transport=httpx.MockTransport(answer), clock=clock, sleep=clock.sleep
    )
    for _ in range(7):
        info.post({"type": "perpDexs"})
    worst = max(sum(20 for s in stamps if t - 60 <= s <= t) for t in stamps)
    assert worst <= 60, stamps


# --- 13. the builder approval is read before a live run ----------------------------------------------------------


def test_13_check_reads_the_approval_and_refuses_an_unapproved_builder(tmp_path):
    world = World(Clock())
    world.max_fee = 0
    code, lines, _ = run(tmp_path, ["check", "--config", str(write_config(tmp_path))], world=world)
    assert code == cli.REFUSED_EXIT and "not approved" in lines[-1]
    world.max_fee = 10
    code, lines, _ = run(tmp_path, ["check", "--config", str(write_config(tmp_path))], world=world)
    assert code == 0 and any("approved" in x and "10" in x for x in lines)
    assert [t for _, t, _ in world.info_log] == ["userRole", "maxBuilderFee"] * 2


def test_13_a_live_peg_refuses_when_the_approval_is_under_the_configured_fee(tmp_path):
    world = World(Clock())
    world.max_fee = 5  # the configuration asks for 10
    code, lines, world = run(
        tmp_path, ["peg", "--config", str(write_config(tmp_path, live=True)), *PEG, "--live"], world=world
    )
    assert code == cli.REFUSED_EXIT and world.exchange_log == []
    assert "approved" in lines[-1] and "5" in lines[-1] and "10" in lines[-1]


# --- 14. a pegged entry needs a stop-loss ----------------------------------------------------------------------


def test_14_peg_without_a_stop_loss_is_refused(tmp_path):
    argv = ["--coin", "xyz:TSLA", "--buy", "--size", "2", "--tp", "370", "--experimental"]
    code, lines, world = run(
        tmp_path, ["peg", "--config", str(write_config(tmp_path, live=True)), *argv, "--live"]
    )
    assert code == cli.REFUSED_EXIT and "--sl" in lines[-1] and world.exchange_log == []


def test_world_helpers_are_json():  # the mock venue answers the new reads with the venue's shapes
    world = World(Clock())
    r = world.info(
        httpx.Request(
            "POST", "https://x", content=json.dumps({"type": "maxBuilderFee", "user": "0x", "builder": "0x"})
        )
    )
    assert r.json() == 10


# --- what the fixes added ---------------------------------------------------------------------------------------


def test_a_position_on_the_other_side_stops_the_run_through_the_wind_down():
    v = FakeVenue()
    e = engine(v)
    e.step()
    v.pos = D(-1)  # someone sold through the position
    assert e.step() is End.STOPPED
    assert "other side" in e.alerts[-1]
    assert v.orders[entries(v)[0]["orders"][0]["c"]] == "canceled"


def test_no_entry_at_or_through_the_stop():
    v = FakeVenue()
    e = engine(v)
    e.step()
    v.bid, v.ask = D("169.90"), D("170.10")  # the touch falls through the stop at 170
    assert run_until_end(e) is End.STOPPED
    assert len(entries(v)) == 1 and "stop-loss 170" in e.alerts[-1]


def test_peg_checks_the_bracket_against_the_touch_before_it_starts(tmp_path):
    argv = [
        "--coin",
        "xyz:TSLA",
        "--buy",
        "--size",
        "2",
        "--tp",
        "370",
        "--sl",
        "360:359",
        "--experimental",
    ]  # the stop above the bid
    code, lines, world = run(
        tmp_path, ["peg", "--config", str(write_config(tmp_path, live=True)), *argv, "--live"]
    )
    assert (
        code == cli.REFUSED_EXIT and "sl trigger 360 must be below" in lines[-1] and world.exchange_log == []
    )
