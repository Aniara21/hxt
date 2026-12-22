"""markets.py on recorded public answers: a live dex, a four-letter prefix, a dex whose markets are all delisted."""

from __future__ import annotations

import copy
import json
from decimal import Decimal

import pytest
from tests.conftest import FIXTURES

from hxt import markets as mk
from hxt.markets import VenueChanged

SNAP = json.loads((FIXTURES / "venue_snapshot.json").read_text())


def _parse(dex: str, body=None):
    idx = mk.dex_index(SNAP["perpDexs"], dex)
    return mk.parse_meta_and_ctxs(body if body is not None else SNAP["metaAndAssetCtxs"][dex], dex, idx)


def test_perp_dexs_position_zero_is_the_first_dex():
    names = mk.parse_perp_dexs(SNAP["perpDexs"])
    assert names[0] is None
    assert names.index("xyz") == 1


@pytest.mark.parametrize("dex", ["xyz", "para", "flx"])
def test_every_recorded_dex_parses_and_ids_follow_the_documented_formula(dex):
    idx = mk.dex_index(SNAP["perpDexs"], dex)
    out = _parse(dex)
    meta, ctxs = SNAP["metaAndAssetCtxs"][dex]
    assert list(out) == [r["name"] for r in meta["universe"]]
    for i, m in enumerate(out.values()):
        assert m.asset == 100000 + idx * 10000 + i
        assert m.coin.startswith(f"{dex}:")
        assert m.oracle_px > 0 and m.mark_px > 0
        assert m.oracle_px == Decimal(ctxs[i]["oraclePx"])


def test_xyz_known_market():
    out = _parse("xyz")
    m = out["xyz:XYZ100"]
    assert m.asset == 110000 and m.index_in_meta == 0 and m.usdc_margined


def test_four_letter_prefix_dex():
    out = _parse("para")
    assert all(c.startswith("para:") for c in out)


def test_sunset_dex_is_all_delisted_and_not_usdc():
    out = _parse("flx")
    assert out and all(m.delisted and not m.quotable for m in out.values())
    assert not next(iter(out.values())).usdc_margined


def test_delisted_markets_on_a_live_dex_are_not_quotable():
    out = _parse("xyz")
    delisted = [m for m in out.values() if m.delisted]
    assert delisted and all(not m.quotable for m in delisted)
    assert any(m.quotable for m in out.values())


def test_a_moved_dex_refuses():
    moved = copy.deepcopy(SNAP["perpDexs"])
    moved[1], moved[2] = moved[2], moved[1]
    assert mk.dex_index(SNAP["perpDexs"], "xyz", pinned=1) == 1
    with pytest.raises(VenueChanged, match="moved"):
        mk.dex_index(moved, "xyz", pinned=1)


@pytest.mark.parametrize(
    "body",
    [[], [{"name": "xyz"}], [None, {"name": "xyz"}, {"name": "xyz"}], [None, {"fullName": "x"}], {"a": 1}],
)
def test_bad_perp_dexs_refuse(body):
    with pytest.raises(VenueChanged):
        mk.parse_perp_dexs(body)


def test_unknown_dex_refuses():
    with pytest.raises(VenueChanged):
        mk.dex_index(SNAP["perpDexs"], "nope")


def _xyz_body():
    return copy.deepcopy(SNAP["metaAndAssetCtxs"]["xyz"])


def test_an_unseen_universe_field_stops():
    body = _xyz_body()
    body[0]["universe"][3]["isHalted"] = True
    with pytest.raises(VenueChanged, match="unseen field"):
        _parse("xyz", body)


def test_an_unseen_context_field_stops():
    body = _xyz_body()
    body[1][0]["session"] = "closed"
    with pytest.raises(VenueChanged, match="unseen"):
        _parse("xyz", body)


def test_a_missing_context_field_stops():
    body = _xyz_body()
    del body[1][0]["oraclePx"]
    with pytest.raises(VenueChanged, match="missing"):
        _parse("xyz", body)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("isDelisted", "true"),
        ("isDelisted", 1),
        ("marginMode", "cross"),
        ("onlyIsolated", "yes"),
        ("szDecimals", -1),
        ("szDecimals", 2.0),
        ("maxLeverage", 0),
        ("name", "para:BTC"),
        ("name", "xyz:"),
    ],
)
def test_bad_universe_values_stop(field, value):
    body = _xyz_body()
    body[0]["universe"][0][field] = value
    with pytest.raises(VenueChanged):
        _parse("xyz", body)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("oraclePx", None),
        ("markPx", "0"),
        ("markPx", "NaN"),
        ("midPx", "-1"),
        ("impactPxs", ["1"]),
        ("funding", 0.1),
    ],
)
def test_bad_context_values_stop(field, value):
    body = _xyz_body()
    body[1][0][field] = value
    with pytest.raises(VenueChanged):
        _parse("xyz", body)


def test_length_mismatch_and_meta_shape_stop():
    body = _xyz_body()
    body[1].pop()
    with pytest.raises(VenueChanged, match="length"):
        _parse("xyz", body)
    body = _xyz_body()
    body[0]["newKey"] = 1
    with pytest.raises(VenueChanged, match="meta keys"):
        _parse("xyz", body)


def test_duplicate_market_stops():
    body = _xyz_body()
    body[0]["universe"][1]["name"] = body[0]["universe"][0]["name"]
    with pytest.raises(VenueChanged, match="twice"):
        _parse("xyz", body)


def test_asset_id_bounds():
    assert mk.asset_id(1, 9999) == 119999
    for args in ((0, 1), (1, 10000), (1, -1), (True, 0)):
        with pytest.raises(VenueChanged):
            mk.asset_id(*args)


def test_requests():
    assert mk.perp_dexs_request() == {"type": "perpDexs"}
    assert mk.meta_and_ctxs_request("xyz") == {"type": "metaAndAssetCtxs", "dex": "xyz"}
    with pytest.raises(VenueChanged):
        mk.meta_and_ctxs_request("")
