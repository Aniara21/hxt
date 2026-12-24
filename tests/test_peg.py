"""peg.py against a scripted venue: every branch of the bracket rule (R4) and the unknown-outcome case."""

from __future__ import annotations

from decimal import Decimal as D

import pytest

from hxt import exchange as ex
from hxt import orders as od
from hxt.markets import Market
from hxt.nonce import NonceRefused
from hxt.peg import End, FlattenInBand, HoldAndAlert, PeggedEntry, PegPlan, PegRefused

COIN = "xyz:TSLA"
BRACKET = od.Bracket(tp=od.Trigger(D(200), D(200)), sl=od.Trigger(D(170), D(169)))


def ok(statuses):
    return {"status": "ok", "response": {"type": "order", "data": {"statuses": statuses}}}


class FakeVenue:
    def __init__(self) -> None:
        self.pos = D(0)
        self.mark = D("186.30")
        self.bid, self.ask = D("186.25"), D("186.35")
        self.orders: dict[str, str] = {}  # cloid -> venue status
        self.size: dict[str, D] = {}  # cloid -> original size
        self.filled: dict[str, D] = {}  # cloid -> size filled so far
        self.entry_px = D("186.25")  # the position's entry price, as clearinghouseState gives it
        self.sent: list[dict] = []
        self.script: list = []  # per send: None (accept), a callable(action) -> answer, or an exception
        self.state_fails = False
        self.hide_orders = False  # orderStatus answers "no such order" for every client id
        self.hidden: set[str] = set()  # ... or for these client ids only
        self.market_error: Exception | None = None  # raised by the next market reads
        self.kill = None  # a KillSwitch the venue checks, as the sender does
        self.strays: set[str | None] = (
            set()
        )  # open orders on the market the run did not send (None: no cloid)
        self.open_reads = 0  # open-orders reads

    # the protocol
    def send(self, action):
        if self.kill is not None:
            self.kill.check(action)  # refused before anything is sent
        self.sent.append(action)
        h = self.script.pop(0) if self.script else None
        if isinstance(h, Exception):
            if isinstance(h, ex.TransportUnknown) and getattr(h, "landed", False):
                self._accept(action)
            raise h
        if callable(h):
            return h(action)
        return self._accept(action)

    def _accept(self, action):
        if action["type"] == "order":
            for o in action["orders"]:
                self.orders[o["c"]] = "open"
                self.size[o["c"]] = D(o["s"])
            return ok([{"resting": {"oid": 1}} for _ in action["orders"]])
        if action["type"] == "cancelByCloid":
            out = []
            for c in action["cancels"]:
                if self.orders.get(c["cloid"]) == "open":
                    self.orders[c["cloid"]] = "canceled"
                    out.append("success")
                else:  # never placed (or hidden), already cancelled, or filled: the venue's one error for all three
                    out.append({"error": "Order was never placed, already canceled, or filled."})
            return ok(out)
        raise AssertionError(action["type"])

    def order_state(self, cloid):
        if self.state_fails:
            raise ex.TransportUnknown("status read failed")
        s = None if self.hide_orders or cloid in self.hidden else self.orders.get(cloid)
        if s is None:
            return None
        orig = self.size.get(cloid, D(1))
        left = D(0) if s == "filled" else orig - self.filled.get(cloid, D(0))
        return ex.OrderState(status=s, remaining_sz=left, orig_sz=orig)

    def position(self, coin):  # the engine before the 2026-12-17 findings read only this
        return self.pos

    def held(self, coin):
        return self.pos, (self.entry_px if self.pos else None)

    def market(self, coin):
        if self.market_error is not None:
            raise self.market_error
        return Market(
            dex="xyz", coin=COIN, asset=110005, index_in_meta=5, sz_decimals=3, max_leverage=10,
            margin_table_id=10, margin_mode="noCross", only_isolated=True, delisted=False, collateral_token=0,
            oracle_px=D("186.25"), mark_px=self.mark, mid_px=self.mark, open_interest=D(1),
        )  # fmt: skip

    def touch(self, coin):
        return self.bid, self.ask

    def asset_doubt(self):
        return None

    def open_cloids(self, coin):
        self.open_reads += 1
        if self.state_fails:
            raise ex.TransportUnknown("open orders read failed")
        return {c for c, s in self.orders.items() if s == "open"} | self.strays

    # helpers for the tests
    def fill(self, cloid_index: int, pos: str, status: str = "open"):
        """Order `cloid_index` (among the order actions sent) fills up to a position of `pos`."""
        c = [a for a in self.sent if a["type"] == "order"][cloid_index]["orders"][0]["c"]
        self.filled[c] = self.filled.get(c, D(0)) + abs(D(pos) - self.pos)
        self.pos = D(pos)
        self.orders[c] = status

    def kinds(self):
        out = []
        for a in self.sent:
            if a["type"] == "cancelByCloid":
                out.append("cancel")
            else:
                out.append({"na": "entry", "positionTpsl": "bracket"}[a["grouping"]])
        return out


def plan(**kw) -> PegPlan:
    base = dict(coin=COIN, is_buy=True, total_size=D(2), bracket=BRACKET, on_bracket_failure=HoldAndAlert())
    return PegPlan(**{**base, **kw})


def engine(venue, **kw) -> PeggedEntry:
    alerts = []
    e = PeggedEntry(
        plan=plan(**kw), venue=venue, builder=od.Builder("0x8c967e73e7b15087c42a10d344cff4c96d877f1d", 30),
        cloid=od.new_cloid_factory("00000000000000bb"), alert=alerts.append, kill=venue.kill,
    )  # fmt: skip
    e.alerts = alerts  # type: ignore[attr-defined]
    return e


def last_bracket(v):
    return [a for a in v.sent if a.get("grouping") == "positionTpsl"][-1]


def test_no_default_for_the_failure_branch_and_a_flat_start():
    v = FakeVenue()
    with pytest.raises(PegRefused, match="no default"):
        engine(v, on_bracket_failure=None)
    assert "UNSET" in plan(on_bracket_failure=None).describe()
    assert "flatten" in plan(on_bracket_failure=FlattenInBand(D(50))).describe()
    v.pos = D(1)
    with pytest.raises(PegRefused, match="starts flat"):
        engine(v)


def test_happy_path_brackets_each_fill_and_replaces_the_old_bracket():
    v = FakeVenue()
    e = engine(v)
    assert e.step() is None and v.kinds() == ["entry"]
    v.fill(0, "1")  # half filled, still resting
    assert e.step() is None
    b1 = last_bracket(v)
    assert [o["s"] for o in b1["orders"]] == ["1", "1"] and all(o["r"] for o in b1["orders"])
    assert b1["builder"] == {"b": "0x8c967e73e7b15087c42a10d344cff4c96d877f1d", "f": 30}
    v.fill(0, "2", status="filled")
    assert e.step() is End.DONE
    b2 = last_bracket(v)
    assert [o["s"] for o in b2["orders"]] == ["2", "2"]
    assert v.kinds() == [
        "entry",
        "bracket",
        "bracket",
        "cancel",
    ]  # the new bracket first, then the old one off
    cancelled = {c["cloid"] for c in v.sent[-1]["cancels"]}
    assert cancelled == {o["c"] for o in b1["orders"]}


def test_reprice_cancels_and_replaces_at_the_new_touch():
    v = FakeVenue()
    e = engine(v)
    e.step()
    v.bid = D("186.20")
    e.step()  # cancel the stale entry
    e.step()  # place the new one
    entries = [a for a in v.sent if a.get("grouping") == "na"]
    assert [a["orders"][0]["p"] for a in entries] == ["186.25", "186.2"]
    assert v.kinds() == ["entry", "cancel", "entry"]


def test_definite_rejection_cancels_the_remainder_and_a_retry_succeeds():
    v = FakeVenue()
    e = engine(v)
    e.step()
    v.fill(0, "1")
    v.script = [lambda a: ok([{"error": "Invalid TP/SL price."}, {"error": "Invalid TP/SL price."}])]
    assert e.step() is None
    assert v.kinds() == ["entry", "bracket", "cancel"]  # the entry's remainder is off at once
    assert e.step() is End.PARTIAL_BRACKETED  # the retry rests
    assert v.kinds() == ["entry", "bracket", "cancel", "bracket"]
    assert e.alerts and "1 of 2" in e.alerts[-1]


def test_rejections_past_the_retries_then_hold_and_alert():
    v = FakeVenue()
    e = engine(v, bracket_retries=1)
    e.step()
    v.fill(0, "1")
    rej = lambda a: ok([{"error": "x"}, {"error": "x"}])  # noqa: E731
    v.script = [rej, None, rej]  # bracket rejected, the entry cancel accepted, the retry rejected
    e.step()
    assert e.step() is End.HELD_ALERT
    assert v.kinds() == ["entry", "bracket", "cancel", "bracket"]  # no flatten was sent
    assert "held without a bracket" in e.alerts[-1]


def test_rejections_past_the_retries_then_flatten_inside_the_band():
    v = FakeVenue()
    e = engine(v, bracket_retries=0, on_bracket_failure=FlattenInBand(D(50)))
    e.step()
    v.fill(0, "1")

    def flatten_fills(a):
        v.pos = D(0)
        return ok([{"filled": {"totalSz": "1", "avgPx": "186.2", "oid": 9}}])

    v.script = [lambda a: ok([{"error": "x"}, {"error": "x"}]), None, flatten_fills]
    assert e.step() is End.FLATTENED
    flat = v.sent[-1]
    (o,) = flat["orders"]
    assert o["r"] is True and o["b"] is False and o["t"] == {"limit": {"tif": "Ioc"}}
    assert D("186.30") * D("0.995") <= D(o["p"]) <= D("186.30")


def test_a_whole_action_refusal_counts_as_a_rejection():
    v = FakeVenue()
    e = engine(v, bracket_retries=0)
    e.step()
    v.fill(0, "1")
    v.script = [lambda a: {"status": "err", "response": "Insufficient margin"}]
    assert e.step() is End.HELD_ALERT


def test_unknown_outcome_reconciled_as_live_is_never_resent():
    v = FakeVenue()
    e = engine(v)
    e.step()
    v.fill(0, "2", status="filled")
    landed = ex.TransportUnknown("timeout")
    landed.landed = True  # the action reached the venue; the answer did not come back
    v.script = [landed]
    assert e.step() is End.DONE
    assert v.kinds() == ["entry", "bracket"]  # one bracket send, read back by orderStatus, not sent again


def test_unknown_outcome_never_shown_is_a_failure_then_a_fresh_bracket_and_the_lost_ids_are_named():
    """The position needs its stop now, so a fresh bracket goes out; the lost one's ids are never read as "not
    placed": they are read every step, and the run ends `stopped` naming them (they could still land)."""
    v = FakeVenue()
    e = engine(v)
    e.step()
    v.fill(0, "2", status="filled")
    v.script = [ex.TransportUnknown("timeout")]  # never landed
    assert e.step() is None
    assert e._failures == 1
    b = [a for a in v.sent if a.get("grouping") == "positionTpsl"]
    lost = [o["c"] for o in b[0]["orders"]]
    for _ in range(6):
        if e.step() is not None:
            break
    b = [a for a in v.sent if a.get("grouping") == "positionTpsl"]
    assert len(b) == 2 and set(lost).isdisjoint({o["c"] for o in b[1]["orders"]})
    assert e.end is End.STOPPED and all(c in e.alerts[-1] for c in lost)
    assert "never shown by orderStatus" in e.alerts[-1] and "2 filled and bracketed" in e.alerts[-1]


def test_unreadable_reconciliation_stops():
    v = FakeVenue()
    e = engine(v)
    e.step()
    v.fill(0, "1")
    v.script = [ex.TransportUnknown("timeout")]
    v.state_fails = True
    assert e.step() is End.STOPPED
    assert "cannot confirm" in e.alerts[-1]


def test_an_unrecognised_child_status_is_reconciled():
    v = FakeVenue()
    e = engine(v)
    e.step()
    v.fill(0, "2", status="filled")

    def strings(a):
        for o in a["orders"]:
            v.orders[o["c"]] = "open"
        return ok(["waitingForTrigger", "waitingForTrigger"])

    v.script = [strings]
    assert e.step() is End.DONE
    assert v.kinds() == ["entry", "bracket"]


def test_a_short_entry_brackets_with_buys():
    v = FakeVenue()
    e = engine(
        v, is_buy=False, bracket=od.Bracket(tp=od.Trigger(D(170), D(171)), sl=od.Trigger(D(200), D(201)))
    )
    e.step()
    assert v.sent[0]["orders"][0]["p"] == "186.35" and v.sent[0]["orders"][0]["b"] is False
    v.fill(0, "-2", status="filled")
    assert e.step() is End.DONE
    assert all(o["b"] is True and o["r"] for o in last_bracket(v)["orders"])


# --- the kill switch between a fill and its bracket (finding 2) -----------------------------------


def test_switch_set_between_a_fill_and_its_bracket_brackets_it_and_cancels_the_entry(tmp_path):
    from hxt.killswitch import KillSwitch

    v = FakeVenue()
    v.kill = KillSwitch(tmp_path / "STOP")
    e = engine(v)
    e.step()  # the entry rests
    v.fill(0, "1")  # a fill lands...
    (tmp_path / "STOP").touch()  # ...and the user sets the switch before the tool brackets it
    assert e.step() is End.STOPPED
    assert v.kinds() == ["entry", "bracket", "cancel"]  # the bracket passed, then the entry was cancelled
    assert [o["s"] for o in last_bracket(v)["orders"]] == ["1", "1"]
    entry_cloid = v.sent[0]["orders"][0]["c"]
    assert v.orders[entry_cloid] == "canceled"
    assert "kill switch" in e.alerts[-1] and "under its bracket" in e.alerts[-1]


def test_switch_set_refuses_the_configured_flatten(tmp_path):
    from hxt.killswitch import KillSwitch

    v = FakeVenue()
    v.kill = KillSwitch(tmp_path / "STOP")
    e = engine(v, bracket_retries=0, on_bracket_failure=FlattenInBand(D(50)))
    e.step()
    v.fill(0, "1")
    v.script = [
        lambda a: ok([{"error": "x"}, {"error": "x"}]),
        None,
    ]  # bracket rejected, entry cancel accepted

    def set_switch_then(action):
        (tmp_path / "STOP").touch()
        return v._accept(action)

    v.script[1] = set_switch_then  # the switch is set as the entry's remainder is cancelled
    assert e.step() is End.HELD_ALERT
    assert "flatten was refused" in e.alerts[-1] and "kill switch" in e.alerts[-1]
    assert v.kinds() == ["entry", "bracket", "cancel"]  # no flatten reached the venue
    assert v.pos == D(1)


def test_a_nonce_refusal_of_the_first_entry_leaves_nothing_named_as_open():
    v = FakeVenue()
    e = engine(v)
    v.script = [NonceRefused("damaged nonce file")] * 9
    while (end := e.step()) is None:
        pass
    assert end is not None and v.pos == 0 and v.orders == {}
    assert "nonce" in "\n".join(e.log) and "resting entry none" in e.open_report("0")
    assert "never shown" not in "\n".join(e.log) and "not read back" not in e.open_report("0")


def test_a_nonce_refusal_of_the_bracket_is_an_alert_not_a_lost_answer():
    v = FakeVenue()
    e = engine(v, bracket_retries=1)
    e.step()
    v.fill(0, "2", status="filled")
    v.script = [NonceRefused("damaged nonce file")] * 9
    while (end := e.step()) is None:
        pass
    assert end is End.HELD_ALERT and "held without a bracket" in e.alerts[-1]
    assert "never shown" not in "\n".join(e.log)


# --- nothing leaves step() (finding 4, cases A to C) ----------------------------------------------


def test_A_a_kill_switch_refusal_of_the_bracket_takes_the_failure_path():
    from hxt.killswitch import KillSwitchSet

    v = FakeVenue()
    e = engine(v, bracket_retries=1)
    e.step()
    v.fill(0, "1")
    v.script = [
        KillSwitchSet("set"),
        None,
        KillSwitchSet("set"),
    ]  # bracket refused, entry cancelled, retry refused
    e.step()  # no exception
    assert e.step() is End.HELD_ALERT
    assert v.orders[v.sent[0]["orders"][0]["c"]] == "canceled"  # the entry is off the book
    assert e.alerts and "held without a bracket" in e.alerts[-1]


def test_B_a_guard_refusal_of_the_flatten_names_the_limit():
    from hxt.guard import GuardRefused

    v = FakeVenue()
    e = engine(v, bracket_retries=0, on_bracket_failure=FlattenInBand(D(50)))
    e.step()
    v.fill(0, "1")
    v.script = [
        lambda a: ok([{"error": "x"}, {"error": "x"}]),
        None,
        GuardRefused("xyz:TSLA: exit limit 185.37 is 47.2 bp from the oracle 186.25; the exit band is 30 bp"),
    ]
    assert e.step() is End.HELD_ALERT
    assert "exit band is 30 bp" in e.alerts[-1] and "without a bracket" in e.alerts[-1]
    assert v.pos == D(1)


def test_C_a_guard_refusal_of_the_next_entry_stops_with_the_reason():
    from hxt.guard import GuardRefused

    v = FakeVenue()
    e = engine(v)
    e.step()
    v.bid = D("186.20")  # the touch moves: the stale entry is cancelled, a new one sent and refused
    v.script = [
        None,
        GuardRefused("xyz:TSLA: the session is internal; new exposure is allowed only in ['regular']"),
    ]
    e.step()
    assert e.step() is End.STOPPED
    assert "session is internal" in e.alerts[-1]
    assert e.error is None


def test_C_after_a_fill_the_refusal_ends_partial_and_bracketed():
    from hxt.guard import GuardRefused

    v = FakeVenue()
    e = engine(v)
    e.step()
    v.fill(0, "1", status="canceled")  # a partial fill, then the entry is gone
    v.script = [None, GuardRefused("the session is internal")]  # bracket rests; the next entry is refused
    e.step()
    assert e.step() is End.PARTIAL_BRACKETED
    assert "session is internal" in e.alerts[-1]


def test_an_unforeseen_error_cancels_the_resting_entry_and_stops():
    v = FakeVenue()
    e = engine(v)
    e.step()
    v.fill(0, "1")
    v.script = [RuntimeError("boom"), None]  # the bracket send blows up; the entry cancel is accepted
    assert e.step() is End.STOPPED
    assert isinstance(e.error, RuntimeError) and "boom" in e.alerts[-1] and "cancelled" in e.alerts[-1]
    assert v.orders[v.sent[0]["orders"][0]["c"]] == "canceled"


# --- an older bracket and the user's choice (finding 6) -------------------------------------------


def test_flatten_applies_to_the_part_above_an_older_bracket():
    v = FakeVenue()
    e = engine(v, bracket_retries=0, on_bracket_failure=FlattenInBand(D(50)))
    e.step()
    v.fill(0, "1")
    e.step()  # bracket on 1
    v.fill(0, "2", status="filled")

    def flatten_one(a):
        (o,) = a["orders"]
        assert o["s"] == "1" and o["r"] is True and o["t"] == {"limit": {"tif": "Ioc"}}
        v.pos = D(1)
        return ok([{"filled": {"totalSz": "1", "avgPx": "186.2", "oid": 9}}])

    v.script = [
        lambda a: ok([{"error": "x"}, {"error": "x"}]),
        flatten_one,
    ]  # reject, IOC (the entry had filled)
    assert e.step() is End.PARTIAL_BRACKETED
    assert "uncovered 1 flattened, 1 stays under its bracket" in e.alerts[-1]


def test_hold_applies_to_the_part_above_an_older_bracket_and_says_so():
    v = FakeVenue()
    e = engine(v, bracket_retries=0)
    e.step()
    v.fill(0, "1")
    e.step()
    v.fill(0, "2", status="filled")
    v.script = [lambda a: ok([{"error": "x"}, {"error": "x"}])]
    assert e.step() is End.HELD_ALERT
    assert "covers only 1" in e.alerts[-1] and "hold and alert" in e.alerts[-1]


# --- a fill that lands while the entry is cancelled on the way out (the second round, items 1 and 2) -----

LATE = "Order was never placed, already canceled, or filled."


def _late_fill_on_cancel(v):
    """The cancel of the resting entry races a fill: the venue answers the cancel with an error, the position is 1."""

    def answer(action):
        assert action["type"] == "cancelByCloid"
        c = action["cancels"][0]["cloid"]
        v.pos, v.filled[c], v.orders[c] = D(1), D(1), "canceled"  # 1 of the 2 filled before the cancel took
        return ok([{"error": LATE}])

    v.script = [answer]


def test_a_fill_that_lands_during_the_kill_switch_cancel_is_bracketed(tmp_path):
    from hxt.killswitch import KillSwitch

    v = FakeVenue()
    v.kill = KillSwitch(tmp_path / "STOP")
    e = engine(v)
    e.step()  # the entry rests
    (tmp_path / "STOP").touch()
    _late_fill_on_cancel(v)
    assert e.step() is End.STOPPED
    assert v.kinds() == ["entry", "cancel", "bracket"]  # the bracket passes the set switch
    assert [o["s"] for o in last_bracket(v)["orders"]] == ["1", "1"]
    assert "read after the cancel: 1 held, under its bracket" in e.alerts[-1] and LATE in e.alerts[-1]
    assert e.step() is End.STOPPED and len(v.sent) == 3  # nothing more is sent


def test_a_late_fill_whose_bracket_fails_under_the_switch_takes_the_users_choice(tmp_path):
    from hxt.killswitch import KillSwitch

    v = FakeVenue()
    v.kill = KillSwitch(tmp_path / "STOP")
    e = engine(v, bracket_retries=1)  # hold and alert
    e.step()
    (tmp_path / "STOP").touch()
    _late_fill_on_cancel(v)
    v.script += [lambda a: ok([{"error": "x"}, {"error": "x"}])] * 2
    assert e.step() is End.HELD_ALERT
    assert v.kinds() == ["entry", "cancel", "bracket", "bracket"]
    assert "hold and alert" in e.alerts[-1]


def test_a_fill_that_lands_during_the_time_limit_cancel_is_bracketed():
    v = FakeVenue()
    e = engine(v)
    e.step()
    _late_fill_on_cancel(v)
    assert e.expire("the time limit passed") is End.PARTIAL_BRACKETED
    assert v.kinds() == ["entry", "cancel", "bracket"]
    assert "read after the cancel: 1 held, under its bracket" in e.alerts[-1] and LATE in e.alerts[-1]


def test_an_interrupt_after_the_brackets_post_adopts_it_instead_of_sending_a_second():
    v = FakeVenue()
    e = engine(v)
    e.step()  # the entry rests
    v.fill(0, "1")

    def accept_then_interrupt(action):  # the bracket lands; Ctrl-C arrives before its answer is read
        v._accept(action)
        raise KeyboardInterrupt

    v.script = [accept_then_interrupt]
    with pytest.raises(KeyboardInterrupt):
        e.step()
    assert e.expire("stopped from the keyboard") is End.PARTIAL_BRACKETED
    assert v.kinds() == ["entry", "bracket", "cancel"]  # read back by client id, not sent again
    assert "1 held, under its bracket" in e.alerts[-1]


def test_an_interrupt_during_the_old_brackets_cancel_cancels_it_on_the_way_out():
    v = FakeVenue()
    e = engine(v)
    e.step()
    v.fill(0, "1")
    e.step()  # bracket on 1
    first = [o["c"] for o in last_bracket(v)["orders"]]
    v.fill(0, "2", status="filled")

    def interrupt(action):
        raise KeyboardInterrupt

    v.script = [None, interrupt]  # the new bracket lands; the old one's cancel is cut short
    with pytest.raises(KeyboardInterrupt):
        e.step()
    e.expire("stopped from the keyboard")
    # the cut-short cancel (counted as sent), then the old bracket's again; the entry had filled, so no cancel
    assert v.kinds() == ["entry", "bracket", "bracket", "cancel", "cancel"]
    assert {c["cloid"] for c in v.sent[4]["cancels"]} == set(first)
    assert all(v.orders[c] == "canceled" for c in first) and e.end is End.DONE


def test_a_remainder_below_the_venues_minimum_ends_partial_and_says_why():
    v = FakeVenue()
    e = engine(v, total_size=D("1.04"))  # at 186.25, the 0.04 left after a fill of 1 is 7.45 USD
    e.step()
    v.fill(0, "1", status="canceled")  # 1 of the 1.04 filled; the venue cancelled the rest
    e.step()  # bracket on 1
    assert e.step() is End.PARTIAL_BRACKETED
    assert v.kinds() == ["entry", "bracket"]  # no entry below the minimum was sent
    assert e.alerts[-1].endswith(
        "the remainder of 0.04 is below the venue's minimum order value (10 USD) and cannot be placed; "
        "1 of 1.04 filled, under its bracket"
    )
