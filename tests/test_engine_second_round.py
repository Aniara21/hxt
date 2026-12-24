"""A second round of checks (2026-12-17) on the engine's fixes found four new defects (A to D), one risk (E) and tests
that a wrong engine would still pass (F). These are its tests, lettered as the read letters them. Every test here
failed on the engine that read; each names the guarantee it holds."""

from __future__ import annotations

import copy
from decimal import Decimal as D

import pytest
from tests.test_engine_findings import brackets, entries, run_until_end
from tests.test_peg import FakeVenue, engine, ok
from tests.test_request_budget import SNAP, build

from hxt import cli
from hxt import exchange as ex
from hxt import orders as od
from hxt.guard import GuardRefused
from hxt.peg import End
from hxt.status import StatusWatch


def _land_hidden_then_timeout(v):
    """The action lands, orderStatus does not show it, and the answer is lost."""

    def answer(action):
        v._accept(action)
        v.hidden.update(o["c"] for o in action["orders"])
        raise ex.TransportUnknown("timeout after the bracket landed")

    return answer


def _cancelled(v) -> set[str]:
    return {c["cloid"] for a in v.sent if a["type"] == "cancelByCloid" for c in a["cancels"]}


# --- A. the wind-down never resends a bracket whose answer was lost ---------------------------------------------


def test_A_the_wind_down_sends_one_bracket_when_its_answer_is_lost_and_says_it_is_unconfirmed():
    v = FakeVenue()
    e = engine(v)  # bracket_retries 2
    e.step()
    v.fill(0, "2", status="filled")
    v.script = [None] + [_land_hidden_then_timeout(v)] * 3  # the entry's cancel, then each bracket sent
    assert e.expire("the time limit passed") is End.STOPPED
    assert len(brackets(v)) == 1  # not one per retry, with no read in between
    legs = [o["c"] for o in brackets(v)[0]["orders"]]
    assert not set(legs) & _cancelled(v)  # it may be the position's only stop: never cancelled blind
    last = e.alerts[-1]
    assert "without a bracket" not in last
    assert "not confirmed" in last and all(c in last for c in legs)


def test_A_an_end_with_ids_left_unread_is_stopped_even_after_hold_and_alert():
    v = FakeVenue()
    e = engine(v, bracket_retries=0)
    e.step()
    v.fill(0, "1")
    v.script = [_land_hidden_then_timeout(v)]
    run_until_end(e)
    assert e.end is End.STOPPED  # not held_alert: an id the run sent is unread, a person must look
    assert "without a bracket" not in e.alerts[-1] and "never shown by orderStatus" in e.alerts[-1]


# --- B. a time limit never ends done while the position lags the fills -------------------------------------------


def test_B_a_time_limit_with_the_position_behind_the_fills_is_not_done():
    v = FakeVenue()
    e = engine(v)
    e.step()
    c = entries(v)[0]["orders"][0]["c"]
    v.orders[c], v.filled[c] = "filled", D(2)  # orderStatus shows the fill; the position does not yet
    assert e.expire("the time limit passed") is End.STOPPED
    assert "the position reads 0" in e.alerts[-1] and "no bracket" in e.alerts[-1]


# --- C. a stop that answers filled while the position stays is not a stop ----------------------------------------


def _stop_fills_position_stays(v):
    def answer(action):
        v._accept(action)
        v.orders[action["orders"][1]["c"]] = "filled"
        return ok([{"resting": {"oid": 1}}, {"filled": {"totalSz": "2", "avgPx": "169.5", "oid": 2}}])

    return answer


def test_C_a_filled_stop_with_the_position_still_there_is_replaced_and_never_done_meanwhile():
    v = FakeVenue()
    e = engine(v)
    e.step()
    v.fill(0, "2", status="filled")
    v.script = [_stop_fills_position_stays(v)]
    ends = [e.step() for _ in range(8)]
    first = brackets(v)[0]["orders"]
    assert End.DONE not in ends[:4]  # never done while the only live leg is the take-profit
    assert len(brackets(v)) == 2  # after the wait, a new whole bracket on the 2 still held
    assert v.orders[brackets(v)[1]["orders"][1]["c"]] == "open"
    assert first[0]["c"] in _cancelled(v)  # the old take-profit goes
    assert any("answered filled" in x and "still reads 2" in x for x in e.log)


def test_C_a_time_limit_after_a_filled_stop_with_the_position_still_there_is_not_done():
    v = FakeVenue()
    e = engine(v)
    e.step()
    v.fill(0, "2", status="filled")
    v.script = [_stop_fills_position_stays(v)]
    e.step()  # the bracket: its stop answers filled, the position reads 2
    assert e.expire("the time limit passed") is End.STOPPED  # never done: the stop's answer was not a stop
    assert "answered filled" in e.alerts[-1] and "2 held" in e.alerts[-1]
    assert "a new bracket went out" in e.alerts[-1]  # the wind-down cannot wait, so it replaces it at once
    assert v.orders[brackets(v)[-1]["orders"][1]["c"]] == "open" and len(brackets(v)) == 2


# --- D. a fill only the position shows still counts against the size ---------------------------------------------


def test_D_a_fill_that_lands_during_a_clean_cancel_is_counted_before_the_reprice():
    v = FakeVenue()
    e = engine(v)  # total 2
    e.step()
    v.bid = D("186.20")

    def fill_lands_during_the_cancel(action):
        v.pos = D(1)  # the position shows it; the entry's orderStatus never will
        return v._accept(action)

    v.script = [fill_lands_during_the_cancel]
    for _ in range(4):
        e.step()
        live = sum(v.size[c] for c in v.orders if v.orders[c] == "open" and c in {
            a["orders"][0]["c"] for a in entries(v)
        })  # fmt: skip
        assert v.pos + live <= 2  # never more than the plan, held and working together
    assert [a["orders"][0]["s"] for a in entries(v)] == ["2", "1"]


# --- E. after the market's asset id is in doubt, nothing more is sent on it -------------------------------------


def test_E_a_market_whose_index_moved_gets_no_bracket_on_its_old_asset_id(tmp_path):
    _, world, venue, e = build(tmp_path, budget=600)
    venue.reads.watch = StatusWatch(frozenset({"xyz:TSLA"}))
    e.step()  # the entry rests
    world.fill(D(1))
    meta = copy.deepcopy(SNAP["metaAndAssetCtxs"]["xyz"])
    u = meta[0]["universe"]
    i = next(k for k, r in enumerate(u) if r["name"] == "xyz:TSLA")
    u[i - 1], u[i] = u[i], u[i - 1]  # its slot moves: the old asset id is now another market's
    meta[1][i - 1], meta[1][i] = meta[1][i], meta[1][i - 1]
    world.meta = meta
    e.step()
    assert [a["type"] for a in world.actions] == ["order", "cancelByCloid"]  # no bracket on the old id
    assert e.end in (End.STOPPED, End.HELD_ALERT)
    assert "asset id" in e.log[-1] and "position of 1" in e.log[-1]


def test_E_once_the_dex_is_seen_to_move_the_sender_refuses_even_a_position_bracket(tmp_path):
    _, world, venue, _ = build(tmp_path, budget=600)
    reads = venue.reads
    moved = copy.deepcopy(SNAP["perpDexs"])
    moved.insert(1, {"name": "aaa", "fullName": "a", "deployer": "0x" + "0" * 40})
    world.dexs = moved
    reads.dex_checked_at = None  # check now
    with pytest.raises(Exception, match="moved"):
        reads.check_dex()
    action = od.position_bracket(
        reads.market("xyz:TSLA"), position=D(1), entry_px=D("353.7"),
        bracket=od.Bracket(tp=None, sl=od.Trigger(D(300), D(299))), builder=None,
        cloid=od.new_cloid_factory("00000000000000ab"),
    )  # fmt: skip
    with pytest.raises(GuardRefused, match="asset id"):
        venue.sender.send(action)
    assert world.actions == []


# --- F. tests a wrong engine would pass, made strict ---------------------------------------------------------------


def test_F_the_remainder_after_a_take_profit_is_placed_once_at_its_size():
    v = FakeVenue()
    e = engine(v)  # total 2
    e.step()
    v.fill(0, "1", status="canceled")
    e.step()
    v.pos = D(0)
    v.bid = D("186.20")
    e.step()
    e.step()
    sizes = [a["orders"][0]["s"] for a in entries(v)]
    assert sizes[0] == "2" and len(sizes) >= 2 and all(s == "1" for s in sizes[1:]), sizes


def test_F_a_mark_through_the_take_profit_keeps_both_legs_planned_against_the_entry():
    v = FakeVenue()
    e = engine(v, bracket_retries=0)
    e.step()
    v.fill(0, "1")
    v.mark = D("201")
    e.step()
    legs = [a for a in v.sent if a.get("grouping") == "positionTpsl"][-1]["orders"]
    assert [o["t"]["trigger"]["tpsl"] for o in legs] == ["tp", "sl"] and all(o["r"] for o in legs)


def test_E_a_market_that_leaves_its_universe_gets_no_bracket_on_its_old_asset_id(tmp_path):
    _, world, venue, e = build(tmp_path, budget=600)
    venue.reads.watch = StatusWatch(frozenset({"xyz:TSLA"}))
    e.step()
    world.fill(D(1))
    meta = copy.deepcopy(SNAP["metaAndAssetCtxs"]["xyz"])
    (row,) = [r for r in meta[0]["universe"] if r["name"] == "xyz:TSLA"]
    row["name"] = "xyz:GONE"  # another market now holds its slot
    world.meta = meta
    e.step()
    assert [a["type"] for a in world.actions] == ["order", "cancelByCloid"]
    assert "asset id" in e.log[-1] and "position of 1" in e.log[-1]


@pytest.mark.parametrize("value", ["1e999", "1e30"])
def test_F_an_absurd_size_is_refused_by_name_not_by_a_traceback(value):
    with pytest.raises(SystemExit, match="size"):
        cli._dec(value, "size")
