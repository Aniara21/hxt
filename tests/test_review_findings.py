"""Each finding of the adversarial read of the signer (2026-12-14), pinned fixed.

The reviewer's tests showed the old behaviour; these assert the behaviour after the fix, on the same inputs.
"""

from __future__ import annotations

from decimal import Decimal as D

import pytest
from tests.conftest import SDK_TEST_KEY
from tests.test_usersign import _published_typed

from hxt import l1sign
from hxt import usersign as u
from hxt.wire import SignRefused

BUILDER = "0x8c967e73e7b15087c42a10d344cff4c96d877f1d"
NONCE = 1_700_000_000_000


def _account() -> str:
    from eth_account import Account

    return Account.from_key(SDK_TEST_KEY).address.lower()


@pytest.mark.parametrize("flag", ["False", "True", 1, 0, None])
def test_l1_network_flag_must_be_a_bool(flag):
    action = l1sign.schedule_cancel_action(None)
    with pytest.raises(SignRefused, match="bool"):
        l1sign.sign_l1_action(SDK_TEST_KEY, action, NONCE, is_mainnet=flag)
    with pytest.raises(SignRefused, match="bool"):
        l1sign.recover_signer(action, {"r": "0x1", "s": "0x1", "v": 27}, NONCE, is_mainnet=flag)


def test_u64_bounds_refuse_instead_of_crashing():
    action = l1sign.schedule_cancel_action(None)
    l1sign.sign_l1_action(SDK_TEST_KEY, action, 2**64 - 1, is_mainnet=True)  # the largest u64 signs
    for nonce, exp in ((2**64, None), (NONCE, 2**64)):
        with pytest.raises(SignRefused):
            l1sign.sign_l1_action(SDK_TEST_KEY, action, nonce, is_mainnet=True, expires_after=exp)
    with pytest.raises(SignRefused):
        u.approve_builder_fee_message(BUILDER, 30, 2**64, is_mainnet=True)
    with pytest.raises(SignRefused):
        u.approve_agent_message(BUILDER, None, 2**64, is_mainnet=True)
    with pytest.raises(SignRefused):
        l1sign.schedule_cancel_action(2**64)


def test_check_signed_refuses_a_transfer_the_account_signed():
    typed = _published_typed("HyperliquidTransaction:UsdSend")
    sig = u._sign_for_tests(SDK_TEST_KEY, typed)
    assert u.recover(typed, sig).lower() == _account()  # it does recover to the account...
    with pytest.raises(SignRefused, match="not one of the approvals"):
        u.check_signed(typed, sig, _account())  # ...and is still refused


def test_check_signed_refuses_extra_or_missing_message_keys_and_a_changed_domain():
    msg = u.approve_builder_fee_message(BUILDER, 30, NONCE, is_mainnet=True)
    typed = u.typed_data(u.APPROVE_BUILDER_FEE, msg)
    sig = u._sign_for_tests(SDK_TEST_KEY, typed)
    u.check_signed(typed, sig, _account())  # the real one passes
    extra = {**typed, "message": {**msg, "destination": BUILDER}}
    missing = {**typed, "message": {k: v for k, v in msg.items() if k != "type"}}
    other_domain = {**typed, "domain": {**typed["domain"], "chainId": 1}}
    for bad in (extra, missing, other_domain):
        with pytest.raises(SignRefused):
            u.check_signed(bad, sig, _account())


def test_check_signed_garbage_is_sign_refused():
    msg = u.approve_builder_fee_message(BUILDER, 30, NONCE, is_mainnet=True)
    typed = u.typed_data(u.APPROVE_BUILDER_FEE, msg)
    for sig in ({"v": 27, "r": "0x00", "s": "0x00"}, {"v": 99, "r": "0x1", "s": "0x1"}, {}):
        with pytest.raises(SignRefused):
            u.check_signed(typed, sig, _account())


def test_position_tpsl_children_share_one_size():
    def child(tpsl, sz, px):
        return l1sign.trigger_order(
            asset=110005, is_buy=False, px=D(px), sz=D(sz), trigger_px=D(px), is_market=True, tpsl=tpsl
        )

    l1sign.order_action([child("tp", "2.5", "195"), child("sl", "2.5", "178")], grouping="positionTpsl")
    with pytest.raises(SignRefused, match="one size"):
        l1sign.order_action([child("tp", "1", "195"), child("sl", "2.5", "178")], grouping="positionTpsl")


def test_the_zero_address_is_nobodys_builder():
    with pytest.raises(SignRefused, match="zero address"):
        l1sign.builder_field("0x" + "0" * 40, 1)
