"""orders.py: the exact action for each plan, builder included; rounding; bracket direction; flatten band."""

from __future__ import annotations

from decimal import ROUND_CEILING, ROUND_FLOOR
from decimal import Decimal as D

import pytest

from hxt import l1sign
from hxt import orders as od
from hxt.markets import Market
from hxt.orders import Bracket, Builder, PlanRefused, Trigger
from hxt.wire import SignRefused

BUILDER = Builder("0x8c967e73e7b15087c42a10d344cff4c96d877f1d", 30)


def market(mark="186.30", oracle="186.25", szd=3) -> Market:
    return Market(
        dex="xyz",
        coin="xyz:TSLA",
        asset=110005,
        index_in_meta=5,
        sz_decimals=szd,
        max_leverage=10,
        margin_table_id=10,
        margin_mode="noCross",
        only_isolated=True,
        delisted=False,
        collateral_token=0,
        oracle_px=D(oracle),
        mark_px=D(mark),
        mid_px=D(mark),
        open_interest=D(1),
    )


def cloids():
    return od.new_cloid_factory("00000000000000aa")


@pytest.mark.parametrize(
    ("px", "szd", "rounding", "want"),
    [
        ("186.256", 3, ROUND_FLOOR, "186.25"),  # 5 significant figures
        ("186.256", 3, ROUND_CEILING, "186.26"),
        ("1.234567", 3, ROUND_FLOOR, "1.234"),  # 6 - szDecimals decimals
        ("0.0123456", 0, ROUND_FLOOR, "0.012345"),
        ("123456.7", 0, ROUND_FLOOR, "123456"),  # beyond 5 figures an integer is still valid
        ("200", 3, ROUND_FLOOR, "200"),
    ],
)
def test_round_px(px, szd, rounding, want):
    assert od.round_px(D(px), szd, rounding=rounding) == D(want)


def test_round_sz_and_refusals():
    assert od.round_sz(D("2.5009"), 3) == D("2.5")
    assert od.round_sz(D("-1.2345"), 2) == D("1.23")
    for bad in (D(0), D(-1), D("NaN"), 1.5):
        with pytest.raises(PlanRefused):
            od.round_px(bad, 3, rounding=ROUND_FLOOR)


def test_single_shot_long_with_bracket_is_one_normal_tpsl_action():
    nxt = cloids()
    ids = [nxt() for _ in range(3)]
    action = od.single_shot(
        market(),
        is_buy=True,
        size=D("2.5"),
        limit_px=D("186.25"),
        tif="Gtc",
        bracket=Bracket(tp=Trigger(D(195), D(195)), sl=Trigger(D(178), D(177))),
        builder=BUILDER,
        cloid=cloids(),
    )
    assert action == {
        "type": "order",
        "orders": [
            {"a": 110005, "b": True, "p": "186.25", "s": "2.5", "r": False, "t": {"limit": {"tif": "Gtc"}},
             "c": ids[0]},
            {"a": 110005, "b": False, "p": "195", "s": "2.5", "r": True,
             "t": {"trigger": {"isMarket": True, "triggerPx": "195", "tpsl": "tp"}},
             "c": ids[1]},
            {"a": 110005, "b": False, "p": "177", "s": "2.5", "r": True,
             "t": {"trigger": {"isMarket": True, "triggerPx": "178", "tpsl": "sl"}},
             "c": ids[2]},
        ],
        "grouping": "normalTpsl",
        "builder": {"b": "0x8c967e73e7b15087c42a10d344cff4c96d877f1d", "f": 30},
    }  # fmt: skip
    l1sign.check_action(action)


def test_single_shot_short_mirrors_the_bracket():
    action = od.single_shot(
        market(),
        is_buy=False,
        size=D(1),
        limit_px=D("186.3"),
        tif="Alo",
        bracket=Bracket(tp=Trigger(D(170), D(171), is_market=False), sl=None),
        builder=BUILDER,
        cloid=cloids(),
    )
    entry, tp = action["orders"]
    assert entry["b"] is False and tp["b"] is True and tp["r"] is True
    assert tp["t"]["trigger"] == {"isMarket": False, "triggerPx": "170", "tpsl": "tp"}


def test_brackets_off_is_explicit_and_keeps_the_builder():
    action = od.single_shot(
        market(),
        is_buy=True,
        size=D(1),
        limit_px=D(186),
        tif="Ioc",
        bracket=None,
        builder=BUILDER,
        cloid=cloids(),
    )
    assert action["grouping"] == "na" and len(action["orders"]) == 1 and action["builder"]["f"] == 30


@pytest.mark.parametrize(
    ("is_buy", "bracket"),
    [
        (True, Bracket(tp=Trigger(D(180), D(180)), sl=None)),  # long TP below the entry
        (True, Bracket(tp=None, sl=Trigger(D(190), D(189)))),  # long SL above the entry
        (True, Bracket(tp=None, sl=Trigger(D(178), D(179)))),  # SL limit above its trigger: never fills
        (False, Bracket(tp=Trigger(D(190), D(190)), sl=None)),  # short TP above
        (False, Bracket(tp=None, sl=Trigger(D(190), D(189)))),  # short SL limit below its trigger
        (True, Bracket(tp=Trigger(D("186.25"), D("186.25")), sl=None)),  # at the entry
    ],
)
def test_wrong_way_brackets_refuse(is_buy, bracket):
    with pytest.raises(PlanRefused):
        od.single_shot(
            market(), is_buy=is_buy, size=D(1), limit_px=D("186.25"), tif="Gtc", bracket=bracket,
            builder=BUILDER, cloid=cloids(),
        )  # fmt: skip


def test_empty_bracket_and_tiny_orders_refuse():
    with pytest.raises(PlanRefused):
        Bracket(tp=None, sl=None)
    for size in (D("0.0004"), D("0.05")):  # rounds to zero; under 10 USD
        with pytest.raises(PlanRefused):
            od.single_shot(
                market(), is_buy=True, size=size, limit_px=D(186), tif="Gtc", bracket=None, builder=None,
                cloid=cloids(),
            )  # fmt: skip


def test_triggers_round_toward_the_entry():
    action = od.single_shot(
        market(),
        is_buy=True,
        size=D(1),
        limit_px=D(186),
        tif="Gtc",
        bracket=Bracket(tp=Trigger(D("195.555"), D("195.555")), sl=Trigger(D("177.555"), D("177.555"))),
        builder=None,
        cloid=cloids(),
    )
    _, tp, sl = action["orders"]
    assert tp["t"]["trigger"]["triggerPx"] == "195.55"  # down, toward the entry
    assert sl["t"]["trigger"]["triggerPx"] == "177.56"  # up, toward the entry
    assert D(sl["p"]) <= D(sl["t"]["trigger"]["triggerPx"])


def test_position_bracket_is_sized_to_the_position():
    action = od.position_bracket(
        market(),
        position=D("-1.5"),
        entry_px=D(186),
        bracket=Bracket(tp=Trigger(D(170), D(171)), sl=Trigger(D(195), D(197))),
        builder=BUILDER,
        cloid=cloids(),
    )
    assert action["grouping"] == "positionTpsl"
    assert [o["s"] for o in action["orders"]] == ["1.5", "1.5"]
    assert all(o["b"] is True and o["r"] is True for o in action["orders"])
    with pytest.raises(PlanRefused):
        od.position_bracket(
            market(), position=D(0), entry_px=D(186), bracket=Bracket(tp=None, sl=Trigger(D(1), D(1))),
            builder=None, cloid=cloids(),
        )  # fmt: skip
    with pytest.raises(PlanRefused, match="lot"):
        od.position_bracket(
            market(), position=D("1.2345"), entry_px=D(186), bracket=Bracket(tp=None, sl=Trigger(D(180), D(179))),
            builder=None, cloid=cloids(),
        )  # fmt: skip


def test_a_whole_position_bracket_is_sent_with_size_zero_and_only_there():
    kw = dict(
        entry_px=D(186), bracket=Bracket(tp=None, sl=Trigger(D(195), D(197))), builder=None, cloid=cloids()
    )
    action = od.position_bracket(market(), position=D("-1.5"), whole=True, **kw)
    (leg,) = action["orders"]
    assert leg["s"] == "0" and leg["r"] is True and leg["b"] is True and action["grouping"] == "positionTpsl"
    for grouping in ("na", "normalTpsl"):  # a zero size means the whole position only in a position bracket
        with pytest.raises(SignRefused):
            l1sign.check_action({**action, "grouping": grouping})
    entry = {**leg, "r": False, "t": {"limit": {"tif": "Ioc"}}}
    with pytest.raises(SignRefused):
        l1sign.check_action({"type": "order", "orders": [entry], "grouping": "na"})
    for bad in ("0.0", "-0", "-1", ""):
        with pytest.raises(SignRefused):
            l1sign.check_action({**action, "orders": [{**leg, "s": bad}]})


def test_flatten_is_reduce_only_ioc_inside_the_band():
    a = od.flatten(market(mark="186.30"), position=D(2), band_bps=D(50), builder=BUILDER, cloid=cloids())
    (o,) = a["orders"]
    assert o["b"] is False and o["r"] is True and o["t"] == {"limit": {"tif": "Ioc"}} and o["s"] == "2"
    assert D("186.30") * D("0.995") <= D(o["p"]) <= D("186.30")
    a = od.flatten(market(mark="186.30"), position=D(-2), band_bps=D(50), builder=None, cloid=cloids())
    (o,) = a["orders"]
    assert o["b"] is True and D("186.30") <= D(o["p"]) <= D("186.30") * D("1.005")
    for bad in (D(0), D(1001)):
        with pytest.raises(PlanRefused):
            od.flatten(market(), position=D(1), band_bps=bad, builder=None, cloid=cloids())
    with pytest.raises(PlanRefused):
        od.flatten(market(), position=D(0), band_bps=D(50), builder=None, cloid=cloids())


def test_cloids_are_unique_and_well_formed():
    nxt = od.new_cloid_factory()
    ids = {nxt() for _ in range(1000)}
    assert len(ids) == 1000 and all(l1sign.check_cloid(c) for c in ids)
    with pytest.raises(PlanRefused):
        od.new_cloid_factory("XYZ")


def _fixture_actions():
    import json

    from tests.conftest import FIXTURES

    d = json.loads((FIXTURES / "sdk_generated_8d8e554f.json").read_text())
    return {v["name"]: v["action"] for v in d["vectors"] if v["kind"] == "l1"}


def _seq(*ids):
    it = iter(ids)
    return lambda: next(it)


def test_plans_reproduce_the_sdk_generated_actions_byte_for_byte():
    """The planner's output, given the same cloids, is the very action the SDK signed (key order included)."""
    import json

    fx = _fixture_actions()
    m = market()
    sl_limit = Trigger(D(178), D(177), is_market=False)
    got = {
        "builder_normal_tpsl": od.single_shot(
            m, is_buy=True, size=D("2.5"), limit_px=D("186.25"), tif="Gtc",
            bracket=Bracket(tp=Trigger(D(195), D(195)), sl=sl_limit), builder=BUILDER,
            cloid=_seq("0x0000000000000000000000000000abcd", None, None),
        ),
        "no_builder_normal_tpsl": od.single_shot(
            m, is_buy=True, size=D("2.5"), limit_px=D("186.25"), tif="Alo",
            bracket=Bracket(tp=Trigger(D(195), D(195)), sl=sl_limit), builder=None, cloid=_seq(None, None, None),
        ),
        "builder_position_tpsl": od.position_bracket(
            m, position=D("2.5"), entry_px=D("186.25"),
            bracket=Bracket(tp=Trigger(D(195), D(195)), sl=Trigger(D(178), D(177))), builder=BUILDER,
            cloid=_seq(None, None),
        ),
        "no_builder_position_tpsl_whole": od.position_bracket(
            m, position=D("2.5"), entry_px=D("186.25"),
            bracket=Bracket(tp=Trigger(D(195), D(195)), sl=Trigger(D(178), D(177))), builder=None,
            cloid=_seq(None, None), whole=True,
        ),
        "builder_order_gtc_cloid_na": od.single_shot(
            m, is_buy=True, size=D("2.5"), limit_px=D("186.25"), tif="Gtc", bracket=None, builder=BUILDER,
            cloid=_seq("0x0000000000000000000000000000abcd"),
        ),
    }  # fmt: skip
    for name, action in got.items():
        assert json.dumps(action) == json.dumps(fx[name]), name


def test_client_ids_carry_no_pattern_a_stranger_could_search_for() -> None:
    # The venue shows them beside every fill: a counter in clear would mark every order this tool sends.
    firsts = [od.new_cloid_factory()() for _ in range(300)]
    assert all(l1sign.check_cloid(c) for c in firsts) and len(set(firsts)) == 300
    for place in range(2, 34):
        assert len({c[place] for c in firsts}) == 16, f"character {place} takes too few values"
    nxt = od.new_cloid_factory()
    run = [nxt() for _ in range(300)]
    assert len({c[:18] for c in run}) == 300 and len({c[18:] for c in run}) == 300


def test_one_session_gives_the_same_ids_twice() -> None:
    a, b = od.new_cloid_factory("00000000000000aa"), od.new_cloid_factory("00000000000000aa")
    assert [a() for _ in range(5)] == [b() for _ in range(5)]
