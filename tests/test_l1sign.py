"""The L1 signer reproduces the venue SDK's vectors byte for byte, and refuses what the tool never sends.

Two kinds of vector, named for what they are:

- **published**: the expected values in the SDK's own `tests/signing_test.py` at commit 8d8e554f. Their actions are
  on a crypto perp (asset 1 or 4) or a dummy action, which this tool refuses to send; they are checked through the
  unchecked signer, to pin the scheme.
- **SDK-generated at 8d8e554f** (`fixtures/sdk_generated_8d8e554f.json`): the SDK's own signing functions run once,
  offline, on the SDK test key, for the cases its tests do not cover (a builder fee, the two bracket groupings,
  expiresAfter). Here each action is **rebuilt with this package's builders** from Decimal inputs and must equal
  the SDK's action key for key and in order, and its signature byte for byte, through the checked signer.

No action built or signed here has ever been accepted by the venue.
"""

from __future__ import annotations

import json
import sys
from decimal import Decimal as D

import pytest

from conftest import FIXTURES, SDK_TEST_KEY
from hxt import l1sign as s
from hxt._eth import Account, to_hex
from hxt.wire import SignRefused

SDK = json.loads((FIXTURES / "sdk_generated_8d8e554f.json").read_text())
VEC = {v["name"]: v for v in SDK["vectors"]}
BUILDER = "0x8c967e73e7b15087c42a10d344cff4c96d877f1d"
ME = Account.from_key(SDK_TEST_KEY).address


def _sig(action, *, mainnet, nonce=0, expires_after=None):
    return s._sign_unchecked(SDK_TEST_KEY, action, nonce, is_mainnet=mainnet, expires_after=expires_after)


def _rsv(sig):
    return (sig["r"], sig["s"], sig["v"])


# --- published in the SDK's tests/signing_test.py at 8d8e554f ----------------------------------------------------


def test_published_phantom_agent_hash() -> None:
    action = {
        "type": "order",
        "orders": [
            {"a": 4, "b": True, "p": "1670.1", "s": "0.0147", "r": False, "t": {"limit": {"tif": "Ioc"}}}
        ],
        "grouping": "na",
    }
    assert to_hex(s.action_hash(action, 1677777606040)) == (
        "0x0fcbeda5ae3c4950a548021552a4fea2226858c4453571bf3f24ba017eac2908"
    )


def test_published_dummy_action() -> None:
    action = {"type": "dummy", "num": 100000000000}
    assert _rsv(_sig(action, mainnet=True)) == (
        "0x53749d5b30552aeb2fca34b530185976545bb22d0b3ce6f62e31be961a59298",
        "0x755c40ba9bf05223521753995abb2f73ab3229be8ec921f350cb447e384d8ed8",
        27,
    )
    assert _rsv(_sig(action, mainnet=False)) == (
        "0x542af61ef1f429707e3c76c5293c80d01f74ef853e34b76efffcb57e574f9510",
        "0x17b8b32f086e8cdede991f1e2c529f5dd5297cbe8128500e00cbaf766204a613",
        28,
    )


def _crypto_gtc(cloid=None):
    o = {"a": 1, "b": True, "p": "100", "s": "100", "r": False, "t": {"limit": {"tif": "Gtc"}}}
    if cloid:
        o["c"] = cloid
    return {"type": "order", "orders": [o], "grouping": "na"}


def test_published_order() -> None:
    assert _rsv(_sig(_crypto_gtc(), mainnet=True)) == (
        "0xd65369825a9df5d80099e513cce430311d7d26ddf477f5b3a33d2806b100d78e",
        "0x2b54116ff64054968aa237c20ca9ff68000f977c93289157748a3162b6ea940e",
        28,
    )
    assert _rsv(_sig(_crypto_gtc(), mainnet=False)) == (
        "0x82b2ba28e76b3d761093aaded1b1cdad4960b3af30212b343fb2e6cdfa4e3d54",
        "0x6b53878fc99d26047f4d7e8c90eb98955a109f44209163f52d8dc4278cbbd9f5",
        27,
    )


def test_published_order_with_cloid() -> None:
    a = _crypto_gtc("0x00000000000000000000000000000001")
    assert _rsv(_sig(a, mainnet=True)) == (
        "0x41ae18e8239a56cacbc5dad94d45d0b747e5da11ad564077fcac71277a946e3",
        "0x3c61f667e747404fe7eea8f90ab0e76cc12ce60270438b2058324681a00116da",
        27,
    )
    assert _rsv(_sig(a, mainnet=False)) == (
        "0xeba0664bed2676fc4e5a743bf89e5c7501aa6d870bdb9446e122c9466c5cd16d",
        "0x7f3e74825c9114bc59086f1eebea2928c190fdfbfde144827cb02b85bbe90988",
        28,
    )


def test_published_trigger_order() -> None:
    a = {
        "type": "order",
        "orders": [
            {
                "a": 1,
                "b": True,
                "p": "100",
                "s": "100",
                "r": False,
                "t": {"trigger": {"isMarket": True, "triggerPx": "103", "tpsl": "sl"}},
            }
        ],
        "grouping": "na",
    }
    assert _rsv(_sig(a, mainnet=True)) == (
        "0x98343f2b5ae8e26bb2587daad3863bc70d8792b09af1841b6fdd530a2065a3f9",
        "0x6b5bb6bb0633b710aa22b721dd9dee6d083646a5f8e581a20b545be6c1feb405",
        27,
    )
    assert _rsv(_sig(a, mainnet=False)) == (
        "0x971c554d917c44e0e1b6cc45d8f9404f32172a9d3b3566262347d0302896a2e4",
        "0x206257b104788f80450f8e786c329daa589aa0b32ba96948201ae556d5637eac",
        28,
    )


def test_the_venues_published_schedule_cancel_vector_still_checks_the_hash() -> None:
    """hxt does not send this action; its published signature checks the hash and the signature on a second shape."""
    a = {"type": "scheduleCancel"}
    with pytest.raises(SignRefused, match="not signed"):
        s.sign_l1_action(SDK_TEST_KEY, a, 0, is_mainnet=True)
    m = s._sign_unchecked(SDK_TEST_KEY, a, 0, is_mainnet=True)
    assert _rsv(m) == (
        "0x6cdfb286702f5917e76cd9b3b8bf678fcc49aec194c02a73e6d4f16891195df9",
        "0x6557ac307fa05d25b8d61f21fb8a938e703b3d9bf575f6717ba21ec61261b2a0",
        27,
    )
    assert s._sign_unchecked(SDK_TEST_KEY, a, 0, is_mainnet=False)["r"] == (
        "0xc75bb195c3f6a4e06b7d395acc20bbb224f6d23ccff7c6a26d327304e6efaeed"
    )


# --- SDK-generated at 8d8e554f, rebuilt with this package's builders ----------------------------------------------


def test_the_fixture_names_itself_for_what_it_is() -> None:
    assert SDK["label"] == "SDK-generated at 8d8e554f"
    assert SDK["commit"].startswith("8d8e554f")
    assert "published" not in json.dumps(SDK).replace("the SDK test suite's published key", "")


ENTRY = dict(asset=110005, is_buy=True, px=D("186.25"), sz=D("2.5"))


def _tp(sz=D("2.5")):
    return s.trigger_order(
        asset=110005, is_buy=False, px=D("195"), sz=sz, trigger_px=D("195"), is_market=True, tpsl="tp"
    )


def _sl(is_market=False, sz=D("2.5")):
    return s.trigger_order(
        asset=110005,
        is_buy=False,
        px=D("177"),
        sz=sz,
        trigger_px=D("178"),
        is_market=is_market,
        tpsl="sl",
    )


def _built(name):
    b = s.builder_field(BUILDER, 30)
    if name == "builder_order_gtc_cloid_na":
        o = s.limit_order(**ENTRY, reduce_only=False, tif="Gtc", cloid="0x0000000000000000000000000000abcd")
        return s.order_action([o], builder=b)
    if name == "builder_order_alo_na_expires":
        return s.order_action([s.limit_order(**ENTRY, reduce_only=False, tif="Alo")], builder=b)
    if name == "builder_normal_tpsl":
        o = s.limit_order(**ENTRY, reduce_only=False, tif="Gtc", cloid="0x0000000000000000000000000000abcd")
        return s.order_action([o, _tp(), _sl()], grouping="normalTpsl", builder=b)
    if name == "builder_position_tpsl":
        return s.order_action([_tp(), _sl(is_market=True)], grouping="positionTpsl", builder=b)
    if name == "no_builder_normal_tpsl":
        o = s.limit_order(**ENTRY, reduce_only=False, tif="Alo")
        return s.order_action([o, _tp(), _sl()], grouping="normalTpsl")
    if name == "no_builder_position_tpsl_whole":  # size zero: of the whole position
        return s.order_action([_tp(sz=D(0)), _sl(is_market=True, sz=D(0))], grouping="positionTpsl")
    raise KeyError(name)


L1_NAMES = [v["name"] for v in SDK["vectors"] if v["kind"] == "l1"]


def test_every_l1_vector_is_covered() -> None:
    assert sorted(L1_NAMES) == sorted(
        [
            "builder_order_gtc_cloid_na",
            "builder_order_alo_na_expires",
            "builder_normal_tpsl",
            "builder_position_tpsl",
            "no_builder_normal_tpsl",
            "no_builder_position_tpsl_whole",
        ]
    )


@pytest.mark.parametrize("name", L1_NAMES)
def test_sdk_generated_l1_vector(name) -> None:
    v = VEC[name]
    action = _built(name)
    # Same keys, same values, same order: msgpack hashes insertion order.
    assert json.dumps(action) == json.dumps(v["action"])
    assert to_hex(s.action_hash(action, v["nonce"], v["expires_after"])) == v["action_hash"]
    for net, mainnet in (("mainnet", True), ("testnet", False)):
        sig = s.sign_l1_action(
            SDK_TEST_KEY, action, v["nonce"], is_mainnet=mainnet, expires_after=v["expires_after"]
        )
        assert sig == v["signatures"][net]
        assert (
            s.recover_signer(action, sig, v["nonce"], is_mainnet=mainnet, expires_after=v["expires_after"])
            == ME
        )


# --- refusals ----------------------------------------------------------------------------------------------------


def _ok_order(**over):
    o = {"a": 110005, "b": True, "p": "186.25", "s": "2.5", "r": False, "t": {"limit": {"tif": "Gtc"}}}
    o.update(over)
    return o


@pytest.mark.parametrize(
    "action, match",
    [
        ({"type": "usdSend", "destination": BUILDER, "amount": "1", "time": 1}, "not signed"),
        ({"type": "withdraw3", "destination": BUILDER, "amount": "1", "time": 1}, "not signed"),
        ({"type": "approveAgent"}, "not signed"),
        ({"type": "approveBuilderFee"}, "not signed"),
        ({"type": "modify", "oid": 1, "order": _ok_order()}, "not signed"),
        ({"type": "batchModify", "modifies": []}, "not signed"),
        ({"type": "twapOrder"}, "not signed"),
        ({"type": "vaultTransfer"}, "not signed"),
        ({"type": "createSubAccount", "name": "x"}, "not signed"),
        ({"type": "noop"}, "not signed"),
        ({"type": "order", "orders": [_ok_order(a=1)], "grouping": "na"}, "HIP-3"),
        ({"type": "order", "orders": [_ok_order(a=10_107)], "grouping": "na"}, "HIP-3"),
        ({"type": "order", "orders": [_ok_order(a=100_000_010)], "grouping": "na"}, "HIP-3"),
        ({"type": "order", "orders": [_ok_order(a=109_999)], "grouping": "na"}, "HIP-3"),
        ({"type": "order", "orders": [_ok_order(a=True)], "grouping": "na"}, "HIP-3"),
        ({"type": "order", "orders": [_ok_order()], "grouping": "na", "vaultAddress": BUILDER}, "keys"),
        ({"type": "order", "grouping": "na", "orders": [_ok_order()]}, "in that order"),
        ({"type": "order", "orders": [_ok_order()], "grouping": {"p": 1}}, "grouping"),
        ({"type": "order", "orders": [], "grouping": "na"}, "1..40"),
        ({"type": "order", "orders": [_ok_order()] * 41, "grouping": "na"}, "1..40"),
        ({"type": "order", "orders": [_ok_order(p="186.250")], "grouping": "na"}, "wire"),
        ({"type": "order", "orders": [_ok_order(p="-1")], "grouping": "na"}, "wire"),
        ({"type": "order", "orders": [_ok_order(s="0")], "grouping": "na"}, "wire"),
        ({"type": "order", "orders": [_ok_order(p=186.25)], "grouping": "na"}, "wire"),
        ({"type": "order", "orders": [_ok_order(b=1)], "grouping": "na"}, "booleans"),
        (
            {
                "type": "order",
                "orders": [_ok_order(t={"limit": {"tif": "FrontendMarket"}})],
                "grouping": "na",
            },
            "tif",
        ),
        (
            {
                "type": "order",
                "orders": [_ok_order(t={"limit": {"tif": "Gtc"}, "trigger": {}})],
                "grouping": "na",
            },
            "exactly one",
        ),
        ({"type": "order", "orders": [_ok_order(c="0x1")], "grouping": "na"}, "cloid"),
        (
            {
                "type": "order",
                "orders": [_ok_order(t={"trigger": {"isMarket": True, "triggerPx": "1", "tpsl": "sl"}})],
                "grouping": "na",
            },
            "reduce-only",
        ),
        (
            {
                "type": "order",
                "orders": [
                    _ok_order(r=True, t={"trigger": {"triggerPx": "1", "isMarket": True, "tpsl": "sl"}})
                ],
                "grouping": "na",
            },
            "in that order",
        ),
        (
            {"type": "order", "orders": [_ok_order()], "grouping": "na", "builder": {"b": BUILDER, "f": 101}},
            "0..100",
        ),
        (
            {"type": "order", "orders": [_ok_order()], "grouping": "na", "builder": {"b": BUILDER, "f": -1}},
            "0..100",
        ),
        (
            {"type": "order", "orders": [_ok_order()], "grouping": "na", "builder": {"b": BUILDER, "f": 3.0}},
            "0..100",
        ),
        (
            {
                "type": "order",
                "orders": [_ok_order()],
                "grouping": "na",
                "builder": {"b": BUILDER.upper(), "f": 3},
            },
            "lowercase",
        ),
        (
            {
                "type": "order",
                "orders": [_ok_order()],
                "grouping": "na",
                "builder": {"b": BUILDER, "f": 3, "s": []},
            },
            "sub-builder",
        ),
        (
            {"type": "order", "orders": [_ok_order()], "grouping": "na", "builder": {"f": 3, "b": BUILDER}},
            "in that order",
        ),
        ({"type": "cancel", "cancels": [{"a": 1, "o": 5}]}, "HIP-3"),
        ({"type": "cancel", "cancels": [{"o": 5, "a": 110005}]}, "in that order"),
        ({"type": "cancel", "cancels": []}, "1..40"),
        ({"type": "cancel", "cancels": [{"a": 110005, "o": 5}], "f": True}, "keys"),
        ({"type": "cancelByCloid", "cancels": [{"asset": 110005, "cloid": "0xZZ"}]}, "cloid"),
        ({"type": "scheduleCancel"}, "not signed"),
        ({"type": "scheduleCancel", "time": 5}, "not signed"),
        ({"type": "updateLeverage", "asset": 110005, "isCross": False, "leverage": 2}, "not signed"),
        ("order", "not an object"),
    ],
)
def test_the_schema_refuses(action, match) -> None:
    with pytest.raises(SignRefused, match=match):
        s.sign_l1_action(SDK_TEST_KEY, action, 1, is_mainnet=True)


def _children(*kinds, side=False, size="2.5", asset=110005):
    out = []
    for k in kinds:
        out.append(
            {
                "a": asset,
                "b": side,
                "p": "190",
                "s": size,
                "r": True,
                "t": {"trigger": {"isMarket": True, "triggerPx": "190", "tpsl": k}},
            }
        )
    return out


@pytest.mark.parametrize(
    "orders, grouping, match",
    [
        ([_ok_order()], "normalTpsl", "one limit entry"),
        ([_ok_order(), *_children("tp", "sl", "tp")], "normalTpsl", "one limit entry"),
        ([*_children("tp"), _ok_order()], "normalTpsl", "one limit entry"),
        ([_ok_order(), _ok_order()], "normalTpsl", "TP/SL trigger"),
        ([_ok_order(), *_children("tp", "tp")], "normalTpsl", "at most one"),
        ([_ok_order(), *_children("tp", side=True)], "normalTpsl", "opposite side"),
        ([_ok_order(), *_children("tp", asset=110006)], "normalTpsl", "entry's asset"),
        ([_ok_order(), *_children("tp", size="1")], "normalTpsl", "size"),
        ([_ok_order(r=True), *_children("tp")], "normalTpsl", "reduce-only"),
        ([_ok_order(), *_children("tp")], "positionTpsl", "TP/SL trigger"),
        ([], "positionTpsl", "1..40"),
        ([*_children("tp", "sl", "sl")], "positionTpsl", "one or two"),
        ([*_children("tp"), *_children("sl", side=True)], "positionTpsl", "one side"),
    ],
)
def test_the_groupings_are_checked(orders, grouping, match) -> None:
    with pytest.raises(SignRefused, match=match):
        s.check_action({"type": "order", "orders": orders, "grouping": grouping})


def test_builders_refuse_bad_values() -> None:
    with pytest.raises(SignRefused, match="Decimal"):
        s.limit_order(asset=110005, is_buy=True, px=186.25, sz=D("1"), reduce_only=False, tif="Gtc")
    with pytest.raises(SignRefused, match="8 decimals"):
        s.limit_order(asset=110005, is_buy=True, px=D("1.000000001"), sz=D("1"), reduce_only=False, tif="Gtc")
    with pytest.raises(SignRefused, match="positive"):
        s.limit_order(asset=110005, is_buy=True, px=D("0"), sz=D("1"), reduce_only=False, tif="Gtc")
    with pytest.raises(SignRefused, match="tif"):
        s.limit_order(
            asset=110005, is_buy=True, px=D("1"), sz=D("1"), reduce_only=False, tif="FrontendMarket"
        )
    with pytest.raises(SignRefused, match="tpsl"):
        s.trigger_order(
            asset=110005, is_buy=False, px=D("1"), sz=D("1"), trigger_px=D("1"), is_market=True, tpsl="x"
        )
    with pytest.raises(SignRefused, match="lowercase"):
        s.builder_field("0x8C967E73E7B15087C42A10D344CFF4C96D877F1D", 30)


def test_a_trigger_built_here_is_always_reduce_only() -> None:
    assert _tp()["r"] is True and _sl()["r"] is True


def test_a_builder_fee_of_zero_is_allowed_and_signs() -> None:
    a = s.order_action(
        [s.limit_order(**ENTRY, reduce_only=False, tif="Alo")], builder=s.builder_field(BUILDER, 0)
    )
    assert (
        s.recover_signer(a, s.sign_l1_action(SDK_TEST_KEY, a, 7, is_mainnet=True), 7, is_mainnet=True) == ME
    )


def test_importing_the_signer_leaves_the_recursion_limit_alone() -> None:
    import os
    import subprocess

    import hxt

    src = str(FIXTURES.parent.parent / "src")
    assert hxt.__file__.startswith(src)
    env = {**os.environ, "PYTHONPATH": src + os.pathsep + os.environ.get("PYTHONPATH", "")}
    code = "import sys; a = sys.getrecursionlimit(); import hxt.l1sign, hxt.usersign; print(a == sys.getrecursionlimit())"
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True, env=env)
    assert out.stdout.strip() == "True"
