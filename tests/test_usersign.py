"""The builder-fee approval is prepared exactly as the venue's SDK builds them, and the scheme is pinned on the SDK's
published user-signed vectors.

- **published** in the SDK's `tests/signing_test.py` at 8d8e554f: `usdSend` and `withdraw3` (testnet). This tool
  never prepares either; they pin the user-signed domain and encoding that the approval shares.
- **SDK-generated at 8d8e554f** (`fixtures/sdk_generated_8d8e554f.json`): `ApproveBuilderFee` (3 bp and the docs'
  example rate), each message rebuilt with this package and compared key for key, in order, with its typed data and
  signature. The fixture's two `ApproveAgent` vectors are here to be refused: hxt does not prepare that approval.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest

from conftest import FIXTURES, SDK_TEST_KEY, sign_typed
from hxt import usersign as u
from hxt._eth import Account
from hxt.wire import SignRefused

SDK = json.loads((FIXTURES / "sdk_generated_8d8e554f.json").read_text())
VEC = {v["name"]: v for v in SDK["vectors"]}
BUILDER = "0x8c967e73e7b15087c42a10d344cff4c96d877f1d"
AGENT = "0x5e9ee1089755c3435139848e47e6635505d5a13a"
NONCE = 1765700000000
ME = Account.from_key(SDK_TEST_KEY).address

_SEND_TYPES = [
    {"name": "hyperliquidChain", "type": "string"},
    {"name": "destination", "type": "string"},
    {"name": "amount", "type": "string"},
    {"name": "time", "type": "uint64"},
]


def _published_typed(primary):
    message = {
        "destination": "0x5e9ee1089755c3435139848e47e6635505d5a13a",
        "amount": "1",
        "time": 1687816341423,
        "signatureChainId": "0x66eee",
        "hyperliquidChain": "Testnet",
    }
    t = {
        "domain": {
            "name": "HyperliquidSignTransaction",
            "version": "1",
            "chainId": 0x66EEE,
            "verifyingContract": "0x0000000000000000000000000000000000000000",
        },
        "types": {primary: _SEND_TYPES, "EIP712Domain": u._EIP712_DOMAIN_TYPE},
        "primaryType": primary,
        "message": message,
    }
    return t


def test_published_usd_send_pins_the_user_signed_scheme() -> None:
    sig = sign_typed(SDK_TEST_KEY, _published_typed("HyperliquidTransaction:UsdSend"))
    assert (sig["r"], sig["s"], sig["v"]) == (
        "0x637b37dd731507cdd24f46532ca8ba6eec616952c56218baeff04144e4a77073",
        "0x11a6a24900e6e314136d2592e2f8d502cd89b7c15b198e1bee043c9589f9fad7",
        27,
    )


def test_published_withdraw_pins_the_user_signed_scheme() -> None:
    sig = sign_typed(SDK_TEST_KEY, _published_typed("HyperliquidTransaction:Withdraw"))
    assert (sig["r"], sig["s"], sig["v"]) == (
        "0x8363524c799e90ce9bc41022f7c39b4e9bdba786e5f9c72b20e43e1462c37cf9",
        "0x58b1411a775938b83e29182e8ef74975f9054c8e97ebf5ec2dc8d51bfc893881",
        28,
    )


def _rebuilt(name, mainnet):
    fee = {"approve_builder_fee_3bp": 30, "approve_builder_fee_doc_example": 1}[name]
    return u.approve_builder_fee_message(BUILDER, fee, NONCE, is_mainnet=mainnet)


USER_NAMES = [v["name"] for v in SDK["vectors"] if v["kind"] == "user_signed"]
FEE_NAMES = [n for n in USER_NAMES if "builder_fee" in n]
AGENT_NAMES = [n for n in USER_NAMES if "agent" in n]


def test_every_user_signed_vector_is_covered() -> None:
    assert sorted(USER_NAMES) == sorted(
        [
            "approve_builder_fee_3bp",
            "approve_builder_fee_doc_example",
            "approve_agent_named",
            "approve_agent_unnamed",
        ]
    )


@pytest.mark.parametrize("name", FEE_NAMES)
@pytest.mark.parametrize("net", ["mainnet", "testnet"])
def test_sdk_generated_approval(name, net) -> None:
    want = VEC[name]["by_network"][net]
    primary, message = u.APPROVE_BUILDER_FEE, _rebuilt(name, net == "mainnet")
    assert VEC[name]["primary_type"] == primary
    assert json.dumps(message) == json.dumps(want["signed_message"])  # keys and their order
    typed = u.typed_data(primary, message)
    assert json.dumps(typed) == json.dumps(want["typed_data"])
    sig = sign_typed(SDK_TEST_KEY, typed)
    assert sig == want["signature"]
    assert u.recover(typed, sig) == ME
    u.check_signed(typed, sig, ME.lower())


@pytest.mark.parametrize("name", AGENT_NAMES)
@pytest.mark.parametrize("net", ["mainnet", "testnet"])
def test_an_agent_approval_is_refused_even_when_the_account_signed_it(name, net) -> None:
    want = VEC[name]["by_network"][net]
    typed = want["typed_data"]
    assert u.recover(typed, want["signature"]) == ME  # a real signature of the account...
    with pytest.raises(SignRefused, match="not the approval"):
        u.check_signed(typed, want["signature"], ME.lower())  # ...and still refused
    with pytest.raises(SignRefused, match="not the approval"):
        u.typed_data(VEC[name]["primary_type"], want["signed_message"])


def test_a_signature_from_another_wallet_is_refused_before_posting() -> None:
    typed = u.typed_data(
        u.APPROVE_BUILDER_FEE, u.approve_builder_fee_message(BUILDER, 30, NONCE, is_mainnet=True)
    )
    sig = sign_typed(SDK_TEST_KEY, typed)
    with pytest.raises(SignRefused, match="not to the account"):
        u.check_signed(typed, sig, AGENT)
    other = u.typed_data(
        u.APPROVE_BUILDER_FEE, u.approve_builder_fee_message(BUILDER, 31, NONCE, is_mainnet=True)
    )
    with pytest.raises(SignRefused, match="not to the account"):
        u.check_signed(other, sig, ME.lower())  # a signature over another rate recovers to someone else


def test_the_digest_is_what_the_wallet_signs() -> None:
    message = u.approve_builder_fee_message(BUILDER, 10, NONCE, is_mainnet=True)
    typed = u.typed_data(u.APPROVE_BUILDER_FEE, message)
    d = u.digest(typed)
    assert len(d) == 32
    sig = sign_typed(SDK_TEST_KEY, typed)
    assert Account._recover_hash(d, vrs=(sig["v"], int(sig["r"], 16), int(sig["s"], 16))) == ME


@pytest.mark.parametrize(
    "fee, rate", [(1, "0.001%"), (10, "0.01%"), (15, "0.015%"), (30, "0.03%"), (100, "0.1%")]
)
def test_max_fee_rate_strings(fee, rate) -> None:
    assert u.max_fee_rate(fee) == rate


@pytest.mark.parametrize("fee", [0, 101, -1, 3.0, True, "30"])
def test_max_fee_rate_refuses(fee) -> None:
    with pytest.raises(SignRefused):
        u.max_fee_rate(fee)


def test_addresses_and_networks_are_checked() -> None:
    with pytest.raises(SignRefused, match="lowercase"):
        u.approve_builder_fee_message(BUILDER.upper().replace("0X", "0x"), 30, NONCE, is_mainnet=True)
    with pytest.raises(SignRefused, match="bool"):
        u.approve_builder_fee_message(BUILDER, 30, NONCE, is_mainnet="Mainnet")
    with pytest.raises(SignRefused, match="not the approval"):
        u.typed_data("HyperliquidTransaction:UsdSend", {"signatureChainId": "0x66eee"})


def test_the_package_signs_only_through_the_checked_signer() -> None:
    src = Path(u.__file__).parent
    callers = []
    for f in sorted(src.rglob("*.py")):
        for node in ast.walk(ast.parse(f.read_text())):
            if isinstance(node, ast.Attribute | ast.Name) and getattr(
                node, "attr", getattr(node, "id", "")
            ) in ("sign_message", "sign_typed_data", "unsafe_sign_hash", "signHash", "_sign_unchecked"):
                callers.append(f"{f.name}:{node.lineno}")
    # Allowed: `_sign_unchecked`'s own signature, and its one call, from sign_l1_action after check_action.
    assert callers == [c for c in callers if c.startswith("l1sign.py:")], callers
    assert len(callers) == 2, callers
