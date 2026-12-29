"""Order plans → actions: price and size rounding, the bracket, the builder field. Pure: nothing here sends.

**Every entry is bracketed** unless the user turns brackets off. The venue offers two ways, and they differ where it
matters (its TP/SL page):

- `normalTpsl` ties a TP and an SL to a parent order. The children of a resting parent are placed only if it fills
  **fully**; if a partly filled parent is cancelled, they are cancelled too. An IOC that fills in part is not cancelled:
  it ends filled, and its children are placed at its full size (other accounts' orders, read 2026-12-24). So it suits a
  single-shot entry that is never repriced: one action carries the entry, its bracket and the builder field.
- `positionTpsl` ties them to the position. Sent with size zero (`whole`) it follows the position and closes all of it;
  sent with a size it is fixed, and the venue lists it as a plain stop. `v1.py` sends the first; `peg.py` sends the
  second after the first fill and resizes it after each.

Triggers fire on the venue's mark price. A triggered order fills at its limit `p` or better; for a market trigger
`p` is the worst price the user accepts.
"""

from __future__ import annotations

import hashlib
import secrets
from collections.abc import Callable
from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_DOWN, ROUND_FLOOR, Decimal
from typing import Any

from hxt import l1sign
from hxt.markets import Market
from hxt.wire import SignRefused

MAX_SIG_FIGS = 5
PERP_MAX_DECIMALS = 6
MIN_NOTIONAL = Decimal(10)


class PlanRefused(ValueError):
    """A plan this tool will not turn into an action."""


def round_px(px: Decimal, sz_decimals: int, *, rounding: str) -> Decimal:
    """A valid perp price: at most 5 significant figures and 6 − szDecimals decimals; integers always pass."""
    if not isinstance(px, Decimal) or not px.is_finite() or px <= 0:
        raise PlanRefused(f"price must be a positive Decimal: {px!r}")
    if px == px.to_integral_value():
        return px.quantize(Decimal(1))
    by_sig = MAX_SIG_FIGS - 1 - px.adjusted()
    decimals = max(0, min(PERP_MAX_DECIMALS - sz_decimals, by_sig))
    out = px.quantize(Decimal(1).scaleb(-decimals), rounding=rounding)
    if out <= 0:
        raise PlanRefused(f"price {px} rounds to {out}")
    return out


def round_sz(sz: Decimal, sz_decimals: int) -> Decimal:
    if not isinstance(sz, Decimal) or not sz.is_finite():
        raise PlanRefused(f"size must be a finite Decimal: {sz!r}")
    return abs(sz).quantize(Decimal(1).scaleb(-sz_decimals), rounding=ROUND_DOWN)


def new_cloid_factory(session: str | None = None) -> Callable[[], str]:
    """Client order ids: the first 16 bytes of SHA-256 over an 8-byte random session and a counter, unique across
    restarts. The venue shows them beside every fill, so a counter in clear would mark each order this tool sends."""
    s = session if session is not None else secrets.token_hex(8)
    if len(s) != 16 or any(c not in "0123456789abcdef" for c in s):
        raise PlanRefused("session must be 16 lowercase hex characters")
    n = [0]

    def nxt() -> str:
        n[0] += 1
        return "0x" + hashlib.sha256(f"{s}:{n[0]}".encode()).hexdigest()[:32]

    return nxt


@dataclass(frozen=True)
class Trigger:
    trigger_px: Decimal
    limit_px: Decimal
    is_market: bool = True


@dataclass(frozen=True)
class Bracket:
    tp: Trigger | None
    sl: Trigger | None

    def __post_init__(self) -> None:
        if self.tp is None and self.sl is None:
            raise PlanRefused("a bracket needs a take-profit, a stop-loss, or both")


@dataclass(frozen=True)
class Builder:
    address: str
    fee_tenths_bp: int

    def field(self) -> dict[str, Any]:
        return l1sign.builder_field(self.address, self.fee_tenths_bp)


def leg_refusal(name: str, t: Trigger, *, long: bool, ref_px: Decimal) -> str | None:
    """Why one leg cannot go out against the reference price, or None. For a long (the closing orders sell): the
    take-profit above the reference, the stop-loss below, each limit at or below its trigger; mirrored for a short."""
    above = t.trigger_px > ref_px
    if (name == "tp") != (above if long else not above) or t.trigger_px == ref_px:
        side = "above" if (name == "tp") == long else "below"
        return f"{name} trigger {t.trigger_px} must be {side} {ref_px} for a {'long' if long else 'short'}"
    if (long and t.limit_px > t.trigger_px) or (not long and t.limit_px < t.trigger_px):
        return f"{name} limit {t.limit_px} would not fill when {t.trigger_px} triggers"
    return None


def check_bracket(bracket: Bracket, *, long: bool, ref_px: Decimal) -> None:
    """Both legs against the reference: the entry limit, or the position's entry price."""
    for name, t in (("tp", bracket.tp), ("sl", bracket.sl)):
        if t is not None and (why := leg_refusal(name, t, long=long, ref_px=ref_px)):
            raise PlanRefused(why)


_check_bracket = check_bracket


def _children(market: Market, bracket: Bracket, *, close_is_buy: bool, size: Decimal, cloid) -> list[dict]:
    """Each trigger is rounded toward the entry (it fires no later than asked) and each limit toward a fill."""
    long = not close_is_buy
    out = []
    for name, t in (("tp", bracket.tp), ("sl", bracket.sl)):
        if t is None:
            continue
        toward_entry = ROUND_FLOOR if (name == "tp") == long else ROUND_CEILING
        toward_fill = ROUND_CEILING if close_is_buy else ROUND_FLOOR
        out.append(
            l1sign.trigger_order(
                asset=market.asset,
                is_buy=close_is_buy,
                px=round_px(t.limit_px, market.sz_decimals, rounding=toward_fill),
                sz=size,
                trigger_px=round_px(t.trigger_px, market.sz_decimals, rounding=toward_entry),
                is_market=t.is_market,
                tpsl=name,
                cloid=cloid(),
            )
        )
    return out


def _sized(market: Market, size: Decimal, px: Decimal) -> Decimal:
    sz = round_sz(size, market.sz_decimals)
    if sz <= 0:
        raise PlanRefused(f"size {size} rounds to zero at {market.sz_decimals} decimals")
    if sz * px < MIN_NOTIONAL:
        raise PlanRefused(f"notional {sz * px} is below the venue's minimum of {MIN_NOTIONAL} USD")
    return sz


def single_shot(
    market: Market,
    *,
    is_buy: bool,
    size: Decimal,
    limit_px: Decimal,
    tif: str,
    bracket: Bracket | None,
    builder: Builder | None,
    cloid: Callable[[], str],
) -> dict[str, Any]:
    """One entry with its bracket (`normalTpsl`) in one action; `bracket=None` is the user's explicit opt-out."""
    px = round_px(limit_px, market.sz_decimals, rounding=ROUND_FLOOR if is_buy else ROUND_CEILING)
    sz = _sized(market, size, px)
    entry = l1sign.limit_order(
        asset=market.asset, is_buy=is_buy, px=px, sz=sz, reduce_only=False, tif=tif, cloid=cloid()
    )
    if bracket is None:
        return l1sign.order_action(
            [entry], grouping="na", builder=None if builder is None else builder.field()
        )
    _check_bracket(bracket, long=is_buy, ref_px=px)
    children = _children(market, bracket, close_is_buy=not is_buy, size=sz, cloid=cloid)
    try:
        return l1sign.order_action(
            [entry, *children], grouping="normalTpsl", builder=None if builder is None else builder.field()
        )
    except SignRefused as exc:
        raise PlanRefused(str(exc)) from exc


def position_bracket(
    market: Market,
    *,
    position: Decimal,
    entry_px: Decimal,
    bracket: Bracket,
    builder: Builder | None,
    cloid: Callable[[], str],
    whole: bool = False,
) -> dict[str, Any]:
    """A `positionTpsl` bracket sized to the whole position (`position` signed: positive long). `whole` sends size
    zero instead: the venue then closes whatever is held when it fires, and lists it as a position TP/SL."""
    if not isinstance(position, Decimal) or position == 0:
        raise PlanRefused("a position bracket needs a non-zero position")
    long = position > 0
    _check_bracket(bracket, long=long, ref_px=entry_px)
    sz = round_sz(position, market.sz_decimals)
    if sz != abs(position):
        raise PlanRefused(f"position {position} is not a multiple of the lot ({market.sz_decimals} decimals)")
    children = _children(
        market, bracket, close_is_buy=not long, size=Decimal(0) if whole else sz, cloid=cloid
    )
    return l1sign.order_action(
        children, grouping="positionTpsl", builder=None if builder is None else builder.field()
    )


def flatten(
    market: Market,
    *,
    position: Decimal,
    band_bps: Decimal,
    builder: Builder | None,
    cloid: Callable[[], str],
) -> dict[str, Any]:
    """A reduce-only IOC for the whole position, at the most aggressive valid tick inside the band around the mark."""
    if not isinstance(position, Decimal) or position == 0:
        raise PlanRefused("nothing to flatten")
    if not isinstance(band_bps, Decimal) or not (0 < band_bps <= 1000):
        raise PlanRefused("the flatten band must be in (0, 1000] basis points")
    is_buy = position < 0
    band = band_bps / Decimal(10_000)
    mark = market.mark_px
    if is_buy:
        px = round_px(mark * (1 + band), market.sz_decimals, rounding=ROUND_FLOOR)
        if px < mark:
            raise PlanRefused(f"no valid tick in [{mark}, {mark * (1 + band)}]")
    else:
        px = round_px(mark * (1 - band), market.sz_decimals, rounding=ROUND_CEILING)
        if px > mark:
            raise PlanRefused(f"no valid tick in [{mark * (1 - band)}, {mark}]")
    sz = round_sz(position, market.sz_decimals)
    order = l1sign.limit_order(
        asset=market.asset, is_buy=is_buy, px=px, sz=sz, reduce_only=True, tif="Ioc", cloid=cloid()
    )
    return l1sign.order_action([order], grouping="na", builder=None if builder is None else builder.field())
