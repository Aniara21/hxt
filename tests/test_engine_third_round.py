"""A third round of checks (2026-12-17) on the engine found three defects (A, B, D) and one risk (C). These are its
tests, lettered as the read letters them; each failed on the engine that read and names the guarantee it holds."""

from __future__ import annotations

from decimal import Decimal as D

import pytest
from tests.test_engine_findings import PEG, brackets, entries, run_until_end
from tests.test_peg import FakeVenue, engine, ok

from hxt import cli
from hxt import exchange as ex
from hxt.peg import SETTLE_STEPS, End

# --- A. a stop that answers filled is not a stop, even while a remainder still works -----------------------------


def _stop_answers_filled_position_stays(v):
    def answer(action):
        v._accept(action)
        v.orders[action["orders"][1]["c"]] = "filled"
        sz = action["orders"][1]["s"]
        return ok([{"resting": {"oid": 1}}, {"filled": {"totalSz": sz, "avgPx": "169.5", "oid": 2}}])

    return answer


def test_A_a_filled_stop_with_a_remainder_working_is_replaced_within_the_settle_wait():
    v = FakeVenue()
    e = engine(v)  # total 2
    e.step()  # the entry rests
    v.fill(0, "1")  # half fills; the rest keeps working
    v.script = [_stop_answers_filled_position_stays(v)]
    e.step()  # the bracket on 1: its stop answers filled, the position stays 1
    for _ in range(SETTLE_STEPS + 1):
        e.step()
    assert len(brackets(v)) == 2  # a whole new bracket on the 1 still held
    new_sl = brackets(v)[1]["orders"][-1]
    assert new_sl["t"]["trigger"]["tpsl"] == "sl" and v.orders[new_sl["c"]] == "open" and new_sl["s"] == "1"
    assert any("answered filled" in x and "still reads 1" in x for x in e.log)


def test_A_no_new_entry_goes_out_while_a_stop_that_answered_filled_is_unresolved():
    v = FakeVenue()
    e = engine(v)
    e.step()
    v.fill(0, "1")
    v.script = [_stop_answers_filled_position_stays(v)]
    e.step()  # the bracket on 1: its stop answers filled
    v.bid = D("186.20")  # the touch moves: a reprice would cancel the entry and send another
    e.step()
    assert len(entries(v)) == 1  # no new exposure on a position whose stop may be gone


# --- B. a time limit or a step interval so large it overflows is refused ------------------------------------------


@pytest.mark.parametrize("flag", ["--max-minutes", "--every"])
@pytest.mark.parametrize("value", ["1e308", "1e16", "1e9"])
def test_B_float_arguments_too_large_to_be_meant_are_refused(flag, value):
    with pytest.raises(SystemExit):
        cli.parser().parse_args(["peg", "--config", "x.toml", *PEG, flag, value])


def test_B_a_week_of_minutes_and_an_hour_between_steps_are_still_accepted():
    args = cli.parser().parse_args(
        ["peg", "--config", "x.toml", *PEG, "--max-minutes", "10080", "--every", "3600"]
    )
    assert args.max_minutes == 10080 and args.every == 3600


# --- C. an open-interest cap named by its status on a POST error ends new entries ---------------------------------


@pytest.mark.parametrize(
    "error",
    [
        "positionIncreaseAtOpenInterestCapRejected",
        "openInterestIncreaseRejected",
        "tooAggressiveAtOpenInterestCapRejected",
        "positionFlipAtOpenInterestCapRejected",
        "openInterestCapCanceled",
    ],
)
def test_C_an_open_interest_cap_status_name_as_a_post_error_ends_new_entries(error):
    v = FakeVenue()
    e = engine(v)
    v.script = [lambda a: ok([{"error": error}])]
    assert run_until_end(e) is End.STOPPED
    assert len(entries(v)) == 1 and error in e.alerts[-1]


# --- D. a lost status read after a clean cancel in the wind-down still brackets the position ----------------------


@pytest.mark.parametrize("how", ["time limit", "kill switch"])
def test_D_a_lost_status_read_after_the_wind_down_cancel_still_brackets_the_position(how, tmp_path):
    v = FakeVenue()
    e = engine(v)
    e.step()
    v.fill(0, "1")  # half filled, the rest rests
    e.step()  # the bracket on 1
    v.state_fails = True  # every orderStatus read from now on is lost
    if how == "time limit":
        end = e.expire("the time limit passed")
    else:
        from hxt.killswitch import KillSwitch

        e.kill = KillSwitch(tmp_path / "STOP")
        (tmp_path / "STOP").write_text("")
        end = e.step()
    assert end is End.STOPPED
    entry = entries(v)[0]["orders"][0]["c"]
    assert v.orders[entry] == "canceled"
    said = e.alerts[-1]
    assert "1 held, under its bracket" in said  # the position read after the cancel, and its bracket
    assert entry in said and "not read back as ended" in said and "resting" not in said


def test_D_a_lost_status_read_after_the_wind_down_cancel_brackets_a_fill_that_has_none():
    v = FakeVenue()
    e = engine(v)
    e.step()
    v.fill(0, "1")  # the fill lands; the engine has not stepped since
    v.state_fails = True
    assert e.expire("the time limit passed") is End.STOPPED
    assert [o["s"] for o in brackets(v)[-1]["orders"]] == ["1", "1"]
    assert "1 held, under its bracket" in e.alerts[-1]
    assert ex  # imported for the fakes' errors
