"""The safe-side rule (2026-12-17) for answers the fake venues only assume: after any error answer to an entry,
no further entry until a fresh position read and open-orders read agree with the run's own account; a bracket whose
legs did not both answer resting is not counted as protection until a read shows the position flat or a live stop."""

from __future__ import annotations

from decimal import Decimal as D

from tests.test_engine_findings import brackets, entries, run_until_end
from tests.test_peg import FakeVenue, engine, ok

from hxt.peg import UNREAD_STEPS, End

POST_ONLY = {"error": "Post only order would have immediately matched"}


def test_after_an_entry_error_the_next_entry_follows_an_open_orders_read():
    v = FakeVenue()
    e = engine(v)
    v.script = [lambda a: ok([POST_ONLY])]
    e.step()  # the entry is rejected
    reads = v.open_reads
    e.step()  # the next entry
    assert len(entries(v)) == 2 and v.open_reads > reads


def test_an_order_the_run_did_not_send_holds_every_further_entry_and_ends_named():
    v = FakeVenue()
    e = engine(v)
    v.script = [lambda a: ok([{"error": "an answer the tool has never seen"}])]
    e.step()
    v.strays = {"0x" + "e" * 32}
    for _ in range(UNREAD_STEPS + 2):
        if e.step() is not None:
            break
    assert len(entries(v)) == 1  # nothing more while the venue shows an order the run does not account for
    assert e.end is End.STOPPED and ("0x" + "e" * 32) in e.alerts[-1]


def test_an_order_without_a_client_id_on_the_market_also_holds_entries():
    v = FakeVenue()
    e = engine(v)
    v.script = [lambda a: ok([POST_ONLY])]
    e.step()
    v.strays = {None}
    run_until_end(e)
    assert len(entries(v)) == 1 and "without a client id" in e.alerts[-1]


class _FillsBetweenReads(FakeVenue):
    """The position grows between the step's own read and the fresh read after an entry error."""

    bump_on_read: int | None = None

    def held(self, coin):
        self.reads_of_held = getattr(self, "reads_of_held", 0) + 1
        if self.bump_on_read == self.reads_of_held:
            self.pos += D("0.5")
        return super().held(coin)


def test_a_fresh_position_read_that_disagrees_after_an_error_holds_the_entry_that_step():
    v = _FillsBetweenReads()
    e = engine(v)
    v.script = [lambda a: ok([POST_ONLY])]
    e.step()  # the entry is rejected
    v.bump_on_read = v.reads_of_held + 2  # the step's own read, then the fresh one after the error
    e.step()
    assert len(entries(v)) == 1  # the fresh read shows a position the run has not bracketed: no entry
    assert v.open_reads >= 1


def test_a_failed_open_orders_read_after_an_error_holds_the_entry():
    v = FakeVenue()
    e = engine(v)
    v.script = [lambda a: ok([POST_ONLY])]
    e.step()
    v.state_fails = True
    e.step()
    assert len(entries(v)) == 1


def test_a_take_profit_that_answers_filled_with_the_position_there_is_not_protection():
    v = FakeVenue()
    e = engine(v)
    e.step()
    v.fill(0, "1")

    def tp_answers_filled(action):
        v._accept(action)
        v.orders[action["orders"][0]["c"]] = "filled"
        return ok([{"filled": {"totalSz": "1", "avgPx": "200", "oid": 1}}, {"resting": {"oid": 2}}])

    v.script = [tp_answers_filled]
    e.step()  # the bracket: the take-profit answers filled, the position stays 1
    v.bid = D("186.20")
    e.step()
    assert len(entries(v)) == 1  # no new exposure until a read settles it
    for _ in range(4):
        e.step()
    assert len(brackets(v)) >= 2  # then a whole new bracket on the 1
