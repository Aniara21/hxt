"""guard.py: refuses above the user's gaps, reduce-only outside the allowed sessions, and never widens itself."""

from __future__ import annotations

import ast
import dataclasses
import random
from decimal import Decimal as D

import pytest
from tests.conftest import SRC

from hxt.guard import GuardLimits, GuardRefused, Intent, check
from hxt.markets import Market
from hxt.sessions import Phase

LIMITS = GuardLimits(max_mark_gap_bps=D(50), max_limit_gap_bps=D(100), max_exit_band_bps=D(300))


def market(oracle="100", mark="100", mid="100", delisted=False, coin="xyz:TSLA") -> Market:
    return Market(
        dex="xyz",
        coin=coin,
        asset=110001,
        index_in_meta=1,
        sz_decimals=3,
        max_leverage=10,
        margin_table_id=10,
        margin_mode="noCross",
        only_isolated=True,
        delisted=delisted,
        collateral_token=0,
        oracle_px=D(oracle),
        mark_px=D(mark),
        mid_px=None if mid is None else D(mid),
        open_interest=D(1000),
    )


def intent(is_buy=True, size="1", px="100", position="0", coin="xyz:TSLA") -> Intent:
    return Intent(coin=coin, is_buy=is_buy, size=D(size), limit_px=D(px), position=D(position))


def test_inside_the_limits_passes():
    d = check(LIMITS, intent(px="100.9"), market(mark="100.4"), Phase.REGULAR)
    assert not d.reduce_only and d.mark_gap_bps == D(40) and d.limit_gap_bps == D(90)


def test_mark_gap_above_the_limit_refuses():
    with pytest.raises(GuardRefused, match=r"mark 100\.51"):
        check(LIMITS, intent(), market(mark="100.51"), Phase.REGULAR)
    with pytest.raises(GuardRefused, match=r"mark 99\.49"):
        check(LIMITS, intent(is_buy=False), market(mark="99.49"), Phase.REGULAR)


def test_limit_gap_above_the_limit_refuses():
    with pytest.raises(GuardRefused, match=r"limit 101\.01"):
        check(LIMITS, intent(px="101.01"), market(), Phase.REGULAR)
    with pytest.raises(GuardRefused, match=r"limit 98\.99"):
        check(LIMITS, intent(is_buy=False, px="98.99"), market(), Phase.REGULAR)


@pytest.mark.parametrize("phase", [Phase.EXTENDED, Phase.INTERNAL, Phase.UNKNOWN])
def test_off_hours_refuses_what_does_not_reduce(phase):
    with pytest.raises(GuardRefused, match="reduce-only mode"):
        check(LIMITS, intent(), market(), phase)
    # adding to a long, flipping a long, and a same-side order on a short all add exposure
    for i in (
        intent(position="2"),
        intent(is_buy=False, size="3", position="2"),
        intent(position="-0.5", size="1"),
    ):
        with pytest.raises(GuardRefused):
            check(LIMITS, i, market(), phase)


@pytest.mark.parametrize("phase", list(Phase))
def test_off_hours_allows_a_reducing_order_even_with_a_wide_mark_gap(phase):
    d = check(LIMITS, intent(is_buy=False, size="2", position="2"), market(mark="103"), phase)
    assert d.reduce_only
    d = check(LIMITS, intent(is_buy=True, size="1", position="-2", px="102.9"), market(mark="97"), phase)
    assert d.reduce_only


def test_a_reducing_order_outside_the_exit_band_refuses():
    with pytest.raises(GuardRefused, match="exit band"):
        check(LIMITS, intent(is_buy=False, size="1", position="2", px="96.9"), market(), Phase.INTERNAL)


def test_allowed_phases_can_include_extended():
    lim = dataclasses.replace(LIMITS, allowed_phases=frozenset({Phase.REGULAR, Phase.EXTENDED}))
    assert not check(lim, intent(), market(), Phase.EXTENDED).reduce_only
    with pytest.raises(GuardRefused):
        check(lim, intent(), market(), Phase.INTERNAL)


def test_delisted_mismatched_or_bookless_markets_refuse():
    with pytest.raises(GuardRefused, match="delisted"):
        check(LIMITS, intent(is_buy=False, position="1"), market(delisted=True), Phase.REGULAR)
    with pytest.raises(GuardRefused, match="checked against"):
        check(LIMITS, intent(coin="xyz:NVDA"), market(), Phase.REGULAR)
    with pytest.raises(GuardRefused, match="no book"):
        check(LIMITS, intent(), market(mid=None), Phase.REGULAR)
    with pytest.raises(GuardRefused):
        check(LIMITS, intent(), market(), "regular")


@pytest.mark.parametrize(
    "kw",
    [
        {"max_mark_gap_bps": D(0)},
        {"max_mark_gap_bps": D(1001)},
        {"max_limit_gap_bps": 50},
        {"max_exit_band_bps": D("NaN")},
        {"allowed_phases": frozenset({Phase.UNKNOWN})},
        {"allowed_phases": {Phase.REGULAR}},
    ],
)
def test_bad_limits_refuse(kw):
    base = dict(max_mark_gap_bps=D(50), max_limit_gap_bps=D(100), max_exit_band_bps=D(300))
    with pytest.raises(ValueError):
        GuardLimits(**{**base, **kw})


def test_limits_cannot_be_changed_after_load():
    with pytest.raises(dataclasses.FrozenInstanceError):
        LIMITS.max_mark_gap_bps = D(1000)  # type: ignore[misc]
    with pytest.raises((AttributeError, TypeError)):
        LIMITS.__dict__  # noqa: B018 (slots: no instance dict to write into)


def _writes(source: str) -> list[int]:
    """Lines that assign a limit's attribute, call setattr or __setattr__, or dataclasses.replace."""
    names = {f.name for f in dataclasses.fields(GuardLimits)}
    hits = []
    for node in ast.walk(ast.parse(source)):
        targets = []
        if isinstance(node, ast.Assign | ast.AugAssign | ast.AnnAssign):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        if any(isinstance(t, ast.Attribute) and t.attr in names for t in targets):
            hits.append(node.lineno)
        if isinstance(node, ast.Call):
            f = node.func
            if isinstance(f, ast.Name) and f.id in {"setattr", "replace"}:
                hits.append(node.lineno)
            if isinstance(f, ast.Attribute) and (
                f.attr == "__setattr__"
                or (f.attr == "replace" and isinstance(f.value, ast.Name) and f.value.id == "dataclasses")
            ):
                hits.append(node.lineno)
    return hits


def test_no_code_path_writes_a_limit():
    """Every module in the package: no assignment to a limit's attribute, no setattr, no object.__setattr__, and no
    dataclasses.replace (the tests may use it; the package may not)."""
    for path in sorted(SRC.rglob("*.py")):
        assert _writes(path.read_text()) == [], path.name


@pytest.mark.parametrize(
    "src",
    [
        "lim.max_mark_gap_bps = 5",
        "self.limits.max_exit_band_bps += 1",
        "object.__setattr__(lim, 'max_limit_gap_bps', 1)",
        "setattr(lim, name, v)",
        "dataclasses.replace(lim, allowed_phases=x)",
        "from dataclasses import replace\nreplace(lim)",
    ],
)
def test_the_write_scan_has_teeth(src):
    assert _writes(src)


def test_the_write_scan_lets_ordinary_code_through():
    assert _writes("x = dt.replace(tzinfo=tz)\nlim = GuardLimits(max_mark_gap_bps=D(5))") == []


def test_property_an_allowed_order_is_within_every_limit():
    rng = random.Random(20261214)
    phases = list(Phase)
    allowed = refused = 0
    for _ in range(5000):
        oracle = D(rng.randint(1000, 500000)) / 100
        mark = oracle * (1 + D(rng.randint(-200, 200)) / 10000)
        px = oracle * (1 + D(rng.randint(-500, 500)) / 10000)
        pos = D(rng.randint(-5, 5))
        i = intent(is_buy=rng.random() < 0.5, size=str(rng.randint(1, 6)), px=str(px), position=str(pos))
        m = market(oracle=str(oracle), mark=str(mark), mid=str(mark))
        phase = rng.choice(phases)
        try:
            d = check(LIMITS, i, m, phase)
        except GuardRefused:
            refused += 1
            continue
        allowed += 1
        if d.reduce_only:
            assert i.reduces and d.limit_gap_bps <= LIMITS.max_exit_band_bps
        else:
            assert phase in LIMITS.allowed_phases
            assert d.mark_gap_bps <= LIMITS.max_mark_gap_bps and d.limit_gap_bps <= LIMITS.max_limit_gap_bps
    assert allowed > 300 and refused > 300


def test_an_unclassed_market_tells_the_user_how_to_declare_its_class():
    with pytest.raises(GuardRefused) as unknown:
        check(LIMITS, intent(), market(), Phase.UNKNOWN)
    msg = str(unknown.value)
    assert "reduce-only mode" in msg and "[sessions]" in msg and "cme, us_24_5, us_regular" in msg
    assert "\n" not in msg  # one line
    with pytest.raises(GuardRefused) as internal:  # a classed market that is closed gets no such hint
        check(LIMITS, intent(), market(), Phase.INTERNAL)
    assert "[sessions]" not in str(internal.value)
