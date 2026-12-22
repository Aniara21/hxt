"""The two approvals only the account's main wallet may sign: `ApproveBuilderFee` and `ApproveAgent`.

The venue's builder-codes page: `ApproveBuilderFee` "must be signed by the user's main wallet, not an agent/API
wallet"; `ApproveAgent` registers an API wallet and is likewise the main wallet's. This tool never holds the main
wallet's key, so it does **not** sign either. It **prepares** each one: the exact message, the EIP-712 typed data a
wallet signs (`eth_signTypedData_v4`), and the digest, for the user to sign in a wallet of their own. Given the
signature back, `check_signed` confirms that it recovers to the user's own account before anything is posted.

**The scheme** (the venue's "user-signed" actions, as its SDK builds them): the message is the action plus
`signatureChainId` (the chain the wallet signs on; the SDK uses `0x66eee`, the approval page the wallet's own) and `hyperliquidChain` ("Mainnet" or
"Testnet", which stops a replay on the other network), typed under the domain
`{name "HyperliquidSignTransaction", version "1", chainId int(signatureChainId), verifyingContract 0x0}`.

`_sign_for_tests` exists only to reproduce the SDK's vectors in the tests; nothing else in the package calls it.
"""

from __future__ import annotations

import copy
import re
from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from hxt._eth import Account, encode_typed_data, keccak
from hxt.wire import SignRefused, check_address, is_index

SIGNATURE_CHAIN_ID = "0x66eee"
_CHAIN_ID = re.compile(r"0x[1-9a-f][0-9a-f]{0,15}")
APPROVE_BUILDER_FEE = "HyperliquidTransaction:ApproveBuilderFee"
APPROVE_AGENT = "HyperliquidTransaction:ApproveAgent"
#: The venue's ceiling on a perp builder fee: 0.1 %, i.e. 100 tenths of a basis point.
MAX_BUILDER_FEE = 100

TYPES: dict[str, list[dict[str, str]]] = {
    APPROVE_BUILDER_FEE: [
        {"name": "hyperliquidChain", "type": "string"},
        {"name": "maxFeeRate", "type": "string"},
        {"name": "builder", "type": "address"},
        {"name": "nonce", "type": "uint64"},
    ],
    APPROVE_AGENT: [
        {"name": "hyperliquidChain", "type": "string"},
        {"name": "agentAddress", "type": "address"},
        {"name": "agentName", "type": "string"},
        {"name": "nonce", "type": "uint64"},
    ],
}
_EIP712_DOMAIN_TYPE = [
    {"name": "name", "type": "string"},
    {"name": "version", "type": "string"},
    {"name": "chainId", "type": "uint256"},
    {"name": "verifyingContract", "type": "address"},
]
_AGENT_NAME_MAX = 16  # not a venue rule: a short, plain name keeps the typed data legible in a wallet


def max_fee_rate(fee_tenths_bp: int) -> str:
    """The approval's `maxFeeRate` string for a fee in tenths of a basis point: 1 -> "0.001%", 30 -> "0.03%".

    The venue's documentation shows only "0.001%"; the minimal decimal percent is this tool's choice. A rate the
    venue does not accept is rejected by the venue and costs nothing.
    """
    if not is_index(fee_tenths_bp) or not 1 <= fee_tenths_bp <= MAX_BUILDER_FEE:
        raise SignRefused(
            f"builder fee {fee_tenths_bp!r} must be an integer 1..{MAX_BUILDER_FEE} tenths of a bp"
        )
    pct = (Decimal(fee_tenths_bp) / Decimal(1000)).normalize()
    return f"{pct:f}%"


def _chain(is_mainnet: bool) -> str:
    if not isinstance(is_mainnet, bool):
        raise SignRefused("is_mainnet must be a bool")
    return "Mainnet" if is_mainnet else "Testnet"


def approve_builder_fee_message(
    builder: str,
    fee_tenths_bp: int,
    nonce: int,
    *,
    is_mainnet: bool,
    signature_chain_id: Any = SIGNATURE_CHAIN_ID,
) -> dict[str, Any]:
    """The message to sign and post, keys in the SDK's order. `nonce` is the current time in milliseconds;
    `signature_chain_id` is the chain the wallet is on when it signs."""
    if not is_index(nonce):
        raise SignRefused("nonce must be a millisecond timestamp")
    if not isinstance(signature_chain_id, str) or not _CHAIN_ID.fullmatch(signature_chain_id):
        raise SignRefused(
            f"the signing chain must be a plain hex chain id, got {str(signature_chain_id)[:40]!r}"
        )
    return {
        "maxFeeRate": max_fee_rate(fee_tenths_bp),
        "builder": check_address(builder, "builder address"),
        "nonce": nonce,
        "type": "approveBuilderFee",
        "signatureChainId": signature_chain_id,
        "hyperliquidChain": _chain(is_mainnet),
    }


def approve_agent_message(
    agent_address: str, name: str | None, nonce: int, *, is_mainnet: bool
) -> tuple[dict[str, Any], dict[str, Any]]:
    """(the message to sign, the action to post) for registering an API wallet.

    An unnamed agent is signed with `agentName ""` and posted **without** the key, as the venue's SDK does. A new
    unnamed agent deregisters the previous unnamed one, and a deregistered agent's nonces may be pruned: generate a
    fresh agent address every time, never reuse one (the venue's nonces page).
    """
    if not is_index(nonce):
        raise SignRefused("nonce must be a millisecond timestamp")
    if name is not None and not (
        isinstance(name, str) and 1 <= len(name) <= _AGENT_NAME_MAX and name.isascii() and name.isalnum()
    ):
        raise SignRefused(f"agent name must be 1..{_AGENT_NAME_MAX} ASCII letters or digits, got {name!r}")
    signed = {
        "type": "approveAgent",
        "agentAddress": check_address(agent_address, "agent address"),
        "agentName": name if name is not None else "",
        "nonce": nonce,
        "signatureChainId": SIGNATURE_CHAIN_ID,
        "hyperliquidChain": _chain(is_mainnet),
    }
    posted = copy.deepcopy(signed)
    if name is None:
        del posted["agentName"]
    return signed, posted


def typed_data(primary_type: str, message: Mapping[str, Any]) -> dict[str, Any]:
    """The EIP-712 typed data a wallet signs for `message` (the JSON `eth_signTypedData_v4` takes)."""
    if primary_type not in TYPES:
        raise SignRefused(f"{primary_type!r} is not one of the approvals this tool prepares")
    return {
        "domain": {
            "name": "HyperliquidSignTransaction",
            "version": "1",
            "chainId": int(message["signatureChainId"], 16),
            "verifyingContract": "0x0000000000000000000000000000000000000000",
        },
        "types": {primary_type: TYPES[primary_type], "EIP712Domain": _EIP712_DOMAIN_TYPE},
        "primaryType": primary_type,
        "message": dict(message),
    }


def digest(typed: Mapping[str, Any]) -> bytes:
    """The 32-byte EIP-712 digest a wallet signs, shown so the user can compare it with their wallet's display."""
    sm = encode_typed_data(full_message=dict(typed))
    return keccak(b"\x19" + sm.version + sm.header + sm.body)


def recover(typed: Mapping[str, Any], signature: Mapping[str, Any]) -> str:
    return Account.recover_message(
        encode_typed_data(full_message=dict(typed)), vrs=(signature["v"], signature["r"], signature["s"])
    )


_MESSAGE = {
    APPROVE_BUILDER_FEE: (
        "approveBuilderFee",
        ("maxFeeRate", "builder", "nonce", "type", "signatureChainId", "hyperliquidChain"),
    ),
    APPROVE_AGENT: (
        "approveAgent",
        ("type", "agentAddress", "agentName", "nonce", "signatureChainId", "hyperliquidChain"),
    ),
}


def check_signed(typed: Mapping[str, Any], signature: Mapping[str, Any], account_address: str) -> None:
    """Refuse anything but one of the two approvals this tool prepares, exactly as `typed_data` builds it, signed
    by the user's own account (the main wallet, which must sign). A transfer or any other typed data the account
    signed is refused, and so is a message with a key its type does not hash."""
    want = check_address(account_address, "account address")
    primary = typed.get("primaryType") if isinstance(typed, Mapping) else None
    if primary not in _MESSAGE:
        raise SignRefused(f"{primary!r} is not one of the approvals this tool prepares")
    message = typed.get("message")
    action_type, keys = _MESSAGE[primary]
    if not isinstance(message, Mapping) or tuple(message) != keys or message["type"] != action_type:
        raise SignRefused(f"{primary}: the message must have exactly the keys {keys}")
    if dict(typed) != typed_data(primary, message):
        raise SignRefused(f"{primary}: the typed data is not the one this tool builds for that message")
    try:
        got = recover(typed, signature).lower()
    except Exception as exc:  # eth-account raises several types for a malformed signature
        raise SignRefused(f"the signature cannot be recovered ({type(exc).__name__})") from exc
    if got != want:
        raise SignRefused(f"the signature recovers to {got}, not to the account {want}: not posting it")


def _sign_for_tests(private_key: str, typed: Mapping[str, Any]) -> dict[str, Any]:
    """Test-only: sign typed data with a key, to reproduce the SDK's vectors. The tool never calls it."""
    from hxt._eth import to_hex

    signed = Account.sign_message(encode_typed_data(full_message=dict(typed)), private_key)
    return {"r": to_hex(signed.r), "s": to_hex(signed.s), "v": signed.v}
