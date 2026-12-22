"""status.py: the recorded settlement of xyz:SNDK (2026-11-19 → 11-20) drives open → stop; order statuses are closed."""

from __future__ import annotations

import json
from dataclasses import replace

import pytest
from tests.conftest import FIXTURES

from hxt import markets as mk
from hxt import status as st
from hxt.status import StatusStop, StatusWatch

SEQ = json.loads((FIXTURES / "settlement_sequence.json").read_text())
SNAP = json.loads((FIXTURES / "venue_snapshot.json").read_text())
COIN = SEQ["coin"]


def _market(read) -> dict[str, mk.Market]:
    """One recorded read of one market, rebuilt as a one-row answer at its recorded index."""
    i = read["index_in_meta"]
    filler_row = {"name": "xyz:FILLER", "szDecimals": 0, "maxLeverage": 1, "marginTableId": 1}
    filler_ctx = dict(read["ctx"])
    universe = [dict(filler_row, name=f"xyz:F{j}") for j in range(i)] + [read["row"]]
    meta = {"universe": universe, "marginTables": [], "collateralToken": 0}
    ctxs = [filler_ctx] * i + [read["ctx"]]
    return mk.parse_meta_and_ctxs([meta, ctxs], "xyz", read["perp_dex_index"])


def test_the_recorded_sequence_has_the_shape_the_design_reads():
    flags = [r["row"].get("isDelisted", False) for r in SEQ["reads"]]
    assert flags[0] is False and True in flags and flags[-1] is False
    halted = [r for r in SEQ["reads"] if r["row"].get("isDelisted")]
    assert all(r["ctx"]["midPx"] is None and r["ctx"]["openInterest"] == "0.0" for r in halted)


def test_open_reads_pass_until_the_flag_then_the_stop_is_sticky():
    w = StatusWatch(frozenset({COIN}))
    reads = SEQ["reads"]
    first_halt = next(i for i, r in enumerate(reads) if r["row"].get("isDelisted"))
    for r in reads[:first_halt]:
        w.observe(_market(r))
    with pytest.raises(StatusStop, match="isDelisted changed"):
        w.observe(_market(reads[first_halt]))
    for r in reads[first_halt + 1 :]:  # the reopen does not clear it
        with pytest.raises(StatusStop, match="stopped earlier"):
            w.observe(_market(r))
    assert w.stopped


def test_a_watch_started_during_the_halt_stops_at_once():
    halted = next(r for r in SEQ["reads"] if r["row"].get("isDelisted"))
    w = StatusWatch(frozenset({COIN}))
    with pytest.raises(StatusStop, match="isDelisted: true"):
        w.observe(_market(halted))


def test_a_watch_started_after_the_reopen_runs_but_a_flag_change_still_stops():
    reads = SEQ["reads"]
    w = StatusWatch(frozenset({COIN}))
    w.observe(_market(reads[-1]))
    m = _market(reads[-1])
    flipped = {COIN: replace(m[COIN], delisted=True)}
    with pytest.raises(StatusStop):
        w.observe(flipped)


def test_a_market_that_moves_or_vanishes_stops():
    r = SEQ["reads"][0]
    m = _market(r)
    w = StatusWatch(frozenset({COIN}))
    w.observe(m)
    with pytest.raises(StatusStop, match="moved"):
        w.observe({COIN: replace(m[COIN], index_in_meta=m[COIN].index_in_meta + 1)})
    w2 = StatusWatch(frozenset({COIN}))
    w2.observe(m)
    with pytest.raises(StatusStop, match="no longer"):
        w2.observe({})


def test_unwatched_markets_do_not_stop_the_tool():
    idx = mk.dex_index(SNAP["perpDexs"], "xyz")
    out = mk.parse_meta_and_ctxs(SNAP["metaAndAssetCtxs"]["xyz"], "xyz", idx)
    assert any(m.delisted for m in out.values())
    w = StatusWatch(frozenset({"xyz:XYZ100"}))
    w.observe(out)
    w.observe(out)
    assert w.stopped is None


def test_watch_needs_full_names():
    for bad in (frozenset(), frozenset({"SNDK"})):
        with pytest.raises(ValueError):
            StatusWatch(bad)


def test_the_order_status_set_is_the_documented_one():
    assert len(st.ORDER_STATUSES) == 29
    assert set(st.ORDER_STATUSES.values()) == {st.OPEN, st.FILLED, st.TRIGGERED, st.CANCELED, st.REJECTED}
    assert set(st.ORDER_STATUSES) >= st.OI_CAP and set(st.ORDER_STATUSES) >= st.STOPPING


@pytest.mark.parametrize(
    "s",
    [
        "open",
        "filled",
        "triggered",
        "canceled",
        "rejected",
        "badAloPxRejected",
        "siblingFilledCanceled",
        "scheduledCancel",
        "oracleRejected",
    ],
)
def test_known_statuses_classify(s):
    out = st.classify(s)
    assert out.status == s
    assert out.terminal == (out.kind in (st.FILLED, st.CANCELED, st.REJECTED))


@pytest.mark.parametrize("s", sorted(st.OI_CAP))
def test_oi_cap_statuses_mean_no_new_exposure(s):
    assert st.classify(s).no_new_exposure


@pytest.mark.parametrize("s", [*sorted(st.STOPPING), "haltedCanceled", "", None, "Open", 3])
def test_unknown_or_stopping_statuses_stop(s):
    with pytest.raises(StatusStop):
        st.classify(s)
