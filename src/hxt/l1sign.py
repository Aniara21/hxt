"""Signing of the venue's L1 actions: the trading actions this tool sends, and nothing else.

**The scheme** (the venue's documented "phantom agent" signature, as its Python SDK computes it):

    connectionId = keccak(msgpack(action) || nonce:u64be || 0x00 [no vault] [|| 0x00 || expiresAfter:u64be])
    signature    = EIP-712 signature of Agent{source: "a" mainnet / "b" testnet, connectionId}
                   under the domain {name "Exchange", version "1", chainId 1337, verifyingContract 0x0}

msgpack hashes the action's keys **in insertion order**, so every builder here emits keys in the venue SDK's order
and the schema check refuses any other order: a dict with the same content in another order signs different bytes.

**What this module signs is a schema of its own.** It is open where the job needs it and closed everywhere else:

- `order`: limit orders (`Alo`, `Gtc`, `Ioc`) and trigger orders (take-profit / stop-loss) on **HIP-3 assets only**
  (asset ids 110000 and up, below the outcome range at 100,000,000), grouped `na`, `normalTpsl` or `positionTpsl`,
  with an optional builder fee `{"b": address, "f": tenths of a basis point}` of at most `MAX_BUILDER_FEE`.
  A trigger order is always reduce-only: in this tool a trigger is only ever a bracket.
- `cancel`, `cancelByCloid`, `scheduleCancel` (the venue's dead-man switch) and `updateLeverage` (isolated only).

Everything else is refused: transfers, withdrawals, vault or sub-account actions, `modify` and `batchModify` (they
carry no builder field), TWAP (no builder field), approvals (a different scheme, signed only by the account's main
wallet: see `usersign`), and any key this schema does not name, sub-builder shares included.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any

import msgpack

from hxt._eth import Account, encode_typed_data, keccak, to_hex
from hxt.wire import SignRefused, check_address, check_cloid, decimal_to_wire, is_index, is_positive_wire

#: HIP-3 asset ids are `100000 + perp_dex_index * 10000 + index_in_meta` with perp_dex_index >= 1; outcome assets
#: start at 100,000,000 (the venue's asset-ids page).
HIP3_ASSET_MIN = 110_000
OUTCOME_ASSET_MIN = 100_000_000
#: The venue's ceiling on a perp builder fee: 0.1 %, i.e. 100 tenths of a basis point.
MAX_BUILDER_FEE = 100
MAX_ORDERS = 40  # one action stays at the venue's minimum weight (1 + floor(n / 40))
MAX_LEVERAGE = 50
TIFS = ("Alo", "Gtc", "Ioc")
GROUPINGS = ("na", "normalTpsl", "positionTpsl")
WHOLE = "0"  # the size of a TP/SL of the whole position

ORDER_KEYS = ("a", "b", "p", "s", "r", "t")
TRIGGER_KEYS = ("isMarket", "triggerPx", "tpsl")

_DOMAIN = {
    "chainId": 1337,
    "name": "Exchange",
    "verifyingContract": "0x0000000000000000000000000000000000000000",
    "version": "1",
}
_TYPES = {
    "Agent": [
        {"name": "source", "type": "string"},
        {"name": "connectionId", "type": "bytes32"},
    ],
    "EIP712Domain": [
        {"name": "name", "type": "string"},
        {"name": "version", "type": "string"},
        {"name": "chainId", "type": "uint256"},
        {"name": "verifyingContract", "type": "address"},
    ],
}


# --- builders: every dict is created in the SDK's key order -----------------------------------------------------


def check_hip3_asset(asset: Any) -> int:
    if not is_index(asset) or not (HIP3_ASSET_MIN <= asset < OUTCOME_ASSET_MIN):
        raise SignRefused(
            f"asset {asset!r} is not a HIP-3 perp ({HIP3_ASSET_MIN} <= a < {OUTCOME_ASSET_MIN}); "
            "this tool trades only builder-deployed perps"
        )
    return asset


def limit_order(
    *,
    asset: int,
    is_buy: bool,
    px: Decimal,
    sz: Decimal,
    reduce_only: bool,
    tif: str,
    cloid: str | None = None,
) -> dict[str, Any]:
    if tif not in TIFS:
        raise SignRefused(f"tif {tif!r} is not one of {TIFS}")
    order = _order_head(asset, is_buy, px, sz, reduce_only)
    order["t"] = {"limit": {"tif": tif}}
    if cloid is not None:
        order["c"] = check_cloid(cloid)
    _check_order(order)
    return order


def trigger_order(
    *,
    asset: int,
    is_buy: bool,
    px: Decimal,
    sz: Decimal,
    trigger_px: Decimal,
    is_market: bool,
    tpsl: str,
    cloid: str | None = None,
) -> dict[str, Any]:
    """A take-profit or stop-loss. Always reduce-only; `px` is the limit the triggered order may fill at. A size of
    zero means the whole position, whatever it is when the trigger fires; only a `positionTpsl` action may hold it."""
    if tpsl not in ("tp", "sl"):
        raise SignRefused(f"tpsl {tpsl!r} is not 'tp' or 'sl'")
    if not isinstance(is_market, bool):
        raise SignRefused(f"is_market must be a bool, got {is_market!r}")
    order = _order_head(asset, is_buy, px, sz, True, whole=isinstance(sz, Decimal) and sz == 0)
    order["t"] = {
        "trigger": {"isMarket": is_market, "triggerPx": _positive(trigger_px, "triggerPx"), "tpsl": tpsl}
    }
    if cloid is not None:
        order["c"] = check_cloid(cloid)
    _check_order(order)
    return order


def builder_field(address: str, fee_tenths_bp: int) -> dict[str, Any]:
    """The builder fee `{"b", "f"}`: `f` in tenths of a basis point (30 = 3 bp), at most `MAX_BUILDER_FEE`."""
    b = {"b": check_address(address, "builder address"), "f": fee_tenths_bp}
    _check_builder(b)
    return b


def order_action(
    orders: Sequence[Mapping[str, Any]], *, grouping: str = "na", builder: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    action: dict[str, Any] = {"type": "order", "orders": [dict(o) for o in orders], "grouping": grouping}
    if builder is not None:
        action["builder"] = dict(builder)
    check_action(action)
    return action


def cancel_action(cancels: Sequence[tuple[int, int]]) -> dict[str, Any]:
    action = {"type": "cancel", "cancels": [{"a": a, "o": o} for a, o in cancels]}
    check_action(action)
    return action


def cancel_by_cloid_action(cancels: Sequence[tuple[int, str]]) -> dict[str, Any]:
    action = {"type": "cancelByCloid", "cancels": [{"asset": a, "cloid": c} for a, c in cancels]}
    check_action(action)
    return action


def schedule_cancel_action(time_ms: int | None) -> dict[str, Any]:
    """The venue's dead-man switch: cancel every open order at `time_ms`; None removes it."""
    action: dict[str, Any] = {"type": "scheduleCancel"}
    if time_ms is not None:
        action["time"] = time_ms
    check_action(action)
    return action


def update_leverage_action(asset: int, leverage: int) -> dict[str, Any]:
    action = {"type": "updateLeverage", "asset": asset, "isCross": False, "leverage": leverage}
    check_action(action)
    return action


def _positive(x: Any, what: str) -> str:
    if not isinstance(x, Decimal) or not x.is_finite() or x <= 0:
        raise SignRefused(f"{what} must be a finite positive Decimal, got {x!r}")
    return decimal_to_wire(x)


def _order_head(
    asset: Any, is_buy: Any, px: Any, sz: Any, reduce_only: Any, whole: bool = False
) -> dict[str, Any]:
    if not isinstance(is_buy, bool) or not isinstance(reduce_only, bool):
        raise SignRefused("is_buy and reduce_only must be bools")
    return {
        "a": check_hip3_asset(asset),
        "b": is_buy,
        "p": _positive(px, "px"),
        "s": WHOLE if whole else _positive(sz, "sz"),
        "r": reduce_only,
    }


# --- the schema --------------------------------------------------------------------------------------------------


def _keys(m: Mapping[str, Any], expected: Sequence[str], what: str) -> None:
    if list(m.keys()) != list(expected):
        raise SignRefused(f"{what}: keys {list(m.keys())} are not exactly {list(expected)}, in that order")


def _check_order(o: Any) -> None:
    if not isinstance(o, Mapping):
        raise SignRefused(f"order {o!r} is not an object")
    _keys(o, (*ORDER_KEYS, "c") if "c" in o else ORDER_KEYS, "order")
    check_hip3_asset(o["a"])
    if not isinstance(o["b"], bool) or not isinstance(o["r"], bool):
        raise SignRefused(f"order {o!r}: b and r must be booleans")
    whole = o["s"] == WHOLE and isinstance(o["t"], Mapping) and "trigger" in o["t"]
    if not (is_positive_wire(o["p"]) and (whole or is_positive_wire(o["s"]))):
        raise SignRefused(f"order {o!r}: p and s must be positive wire decimals")
    t = o["t"]
    if not isinstance(t, Mapping) or len(t) != 1:
        raise SignRefused(f"order type {t!r} must hold exactly one of limit, trigger")
    if "limit" in t:
        lim = t["limit"]
        if not isinstance(lim, Mapping):
            raise SignRefused(f"order type {t!r}: limit is not an object")
        _keys(lim, ("tif",), "limit")
        if lim["tif"] not in TIFS:
            raise SignRefused(f"order type {t!r}: tif must be one of {TIFS}")
    elif "trigger" in t:
        trg = t["trigger"]
        if not isinstance(trg, Mapping):
            raise SignRefused(f"order type {t!r}: trigger is not an object")
        _keys(trg, TRIGGER_KEYS, "trigger")
        if not isinstance(trg["isMarket"], bool) or trg["tpsl"] not in ("tp", "sl"):
            raise SignRefused(f"trigger {trg!r}: isMarket must be a bool and tpsl 'tp' or 'sl'")
        if not is_positive_wire(trg["triggerPx"]):
            raise SignRefused(f"trigger {trg!r}: triggerPx must be a positive wire decimal")
        if o["r"] is not True:
            raise SignRefused("a trigger order must be reduce-only: in this tool a trigger is only a bracket")
    else:
        raise SignRefused(f"order type {t!r} must hold exactly one of limit, trigger")
    if "c" in o:
        check_cloid(o["c"])


def _is_trigger(o: Mapping[str, Any]) -> bool:
    return "trigger" in o["t"]


def _check_grouping(orders: Sequence[Mapping[str, Any]], grouping: Any) -> None:
    if grouping not in GROUPINGS:
        raise SignRefused(f"grouping {grouping!r} is not one of {GROUPINGS}")
    if grouping != "positionTpsl" and any(o["s"] == WHOLE for o in orders):
        raise SignRefused(f"{grouping}: a size of zero, the whole position, belongs to a positionTpsl only")
    if grouping == "na":
        return
    if grouping == "normalTpsl":
        entry, children = orders[0], list(orders[1:])
        if _is_trigger(entry) or not children or len(children) > 2:
            raise SignRefused("normalTpsl: one limit entry followed by one or two TP/SL triggers")
        if entry["r"]:
            raise SignRefused("normalTpsl: the entry must not be reduce-only")
    else:  # positionTpsl
        children = list(orders)
        if not 1 <= len(children) <= 2:
            raise SignRefused("positionTpsl: one or two TP/SL triggers and nothing else")
    if not all(_is_trigger(c) for c in children):
        raise SignRefused(f"{grouping}: every child must be a TP/SL trigger")
    kinds = [c["t"]["trigger"]["tpsl"] for c in children]
    if len(set(kinds)) != len(kinds):
        raise SignRefused(f"{grouping}: at most one take-profit and one stop-loss")
    assets = {c["a"] for c in children}
    sides = {c["b"] for c in children}
    if len(assets) != 1 or len(sides) != 1:
        raise SignRefused(f"{grouping}: the children must be on one asset and one side")
    if grouping == "normalTpsl":
        if orders[0]["a"] not in assets or orders[0]["b"] in sides:
            raise SignRefused(
                "normalTpsl: the children must be on the entry's asset and on the opposite side"
            )
        if any(c["s"] != orders[0]["s"] for c in children):
            raise SignRefused("normalTpsl: each child's size must equal the entry's")
    elif len({c["s"] for c in children}) != 1:
        raise SignRefused(
            "positionTpsl: the take-profit and the stop-loss must have one size, the position's"
        )


def _check_builder(b: Any) -> None:
    if not isinstance(b, Mapping):
        raise SignRefused(f"builder {b!r} is not an object")
    _keys(b, ("b", "f"), "builder (sub-builder shares are not supported)")
    check_address(b["b"], "builder address")
    f = b["f"]
    if not is_index(f) or f > MAX_BUILDER_FEE:
        raise SignRefused(
            f"builder fee {f!r} must be an integer 0..{MAX_BUILDER_FEE} (tenths of a basis point)"
        )


def check_action(action: Any) -> None:
    """Refuse anything that is not exactly one of this module's action shapes."""
    if not isinstance(action, Mapping):
        raise SignRefused("action is not an object")
    kind = action.get("type")
    if kind == "order":
        _keys(
            action,
            ("type", "orders", "grouping", "builder")
            if "builder" in action
            else ("type", "orders", "grouping"),
            "order action",
        )
        orders = action["orders"]
        if not isinstance(orders, list) or not 1 <= len(orders) <= MAX_ORDERS:
            raise SignRefused(f"order action: orders must be a list of 1..{MAX_ORDERS}")
        for o in orders:
            _check_order(o)
        _check_grouping(orders, action["grouping"])
        if "builder" in action:
            _check_builder(action["builder"])
    elif kind == "cancel":
        _keys(action, ("type", "cancels"), "cancel action")
        cancels = action["cancels"]
        if not isinstance(cancels, list) or not 1 <= len(cancels) <= MAX_ORDERS:
            raise SignRefused(f"cancel action: cancels must be a list of 1..{MAX_ORDERS}")
        for c in cancels:
            if not isinstance(c, Mapping):
                raise SignRefused(f"cancel {c!r} is not an object")
            _keys(c, ("a", "o"), "cancel")
            check_hip3_asset(c["a"])
            if not is_index(c["o"]):
                raise SignRefused(f"cancel {c!r}: o must be an order id")
    elif kind == "cancelByCloid":
        _keys(action, ("type", "cancels"), "cancelByCloid action")
        cancels = action["cancels"]
        if not isinstance(cancels, list) or not 1 <= len(cancels) <= MAX_ORDERS:
            raise SignRefused(f"cancelByCloid action: cancels must be a list of 1..{MAX_ORDERS}")
        for c in cancels:
            if not isinstance(c, Mapping):
                raise SignRefused(f"cancelByCloid {c!r} is not an object")
            _keys(c, ("asset", "cloid"), "cancelByCloid")
            check_hip3_asset(c["asset"])
            check_cloid(c["cloid"])
    elif kind == "scheduleCancel":
        if list(action.keys()) not in (["type"], ["type", "time"]):
            raise SignRefused("scheduleCancel: exactly type, and an optional time")
        if "time" in action and not is_index(action["time"]):
            raise SignRefused("scheduleCancel: time must be a millisecond timestamp")
    elif kind == "updateLeverage":
        _keys(action, ("type", "asset", "isCross", "leverage"), "updateLeverage")
        check_hip3_asset(action["asset"])
        if action["isCross"] is not False:
            raise SignRefused("updateLeverage: isolated margin only")
        lev = action["leverage"]
        if not is_index(lev) or not 1 <= lev <= MAX_LEVERAGE:
            raise SignRefused(f"updateLeverage: leverage {lev!r} outside 1..{MAX_LEVERAGE}")
    else:
        raise SignRefused(f"action type {kind!r} is not signed by this tool")


# --- hashing and signing -----------------------------------------------------------------------------------------


def action_hash(action: Mapping[str, Any], nonce: int, expires_after: int | None = None) -> bytes:
    """keccak(msgpack(action) || nonce || no vault [|| expiresAfter]), as the venue's SDK computes it."""
    if not is_index(nonce) or (expires_after is not None and not is_index(expires_after)):
        raise SignRefused("nonce and expires_after must be integers in 0..2**64-1")
    data = msgpack.packb(action)
    data += nonce.to_bytes(8, "big")
    data += b"\x00"
    if expires_after is not None:
        data += b"\x00"
        data += expires_after.to_bytes(8, "big")
    return keccak(data)


def _typed(connection_id: bytes, is_mainnet: bool) -> Any:
    if not isinstance(is_mainnet, bool):
        raise SignRefused(f"is_mainnet must be a bool, got {is_mainnet!r}")  # "False" is truthy
    return encode_typed_data(
        full_message={
            "domain": _DOMAIN,
            "types": _TYPES,
            "primaryType": "Agent",
            "message": {"source": "a" if is_mainnet else "b", "connectionId": connection_id},
        }
    )


def _sign_unchecked(
    private_key: str,
    action: Mapping[str, Any],
    nonce: int,
    *,
    is_mainnet: bool,
    expires_after: int | None = None,
) -> dict[str, Any]:
    """Sign any L1 action, unchecked. Its one caller in the package is `sign_l1_action`, after `check_action`; the
    tests call it directly to reproduce the SDK's vectors on actions this tool never sends (a crypto-perp order, a
    dummy action)."""
    signed = Account.sign_message(_typed(action_hash(action, nonce, expires_after), is_mainnet), private_key)
    return {"r": to_hex(signed.r), "s": to_hex(signed.s), "v": signed.v}


def sign_l1_action(
    private_key: str,
    action: Mapping[str, Any],
    nonce: int,
    *,
    is_mainnet: bool,
    expires_after: int | None = None,
) -> dict[str, Any]:
    check_action(action)
    return _sign_unchecked(private_key, action, nonce, is_mainnet=is_mainnet, expires_after=expires_after)


def recover_signer(
    action: Mapping[str, Any],
    signature: Mapping[str, Any],
    nonce: int,
    *,
    is_mainnet: bool,
    expires_after: int | None = None,
) -> str:
    """The address the venue would recover from this signature."""
    msg = _typed(action_hash(action, nonce, expires_after), is_mainnet)
    return Account.recover_message(msg, vrs=(signature["v"], signature["r"], signature["s"]))
