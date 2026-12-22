"""Wire formats shared by both signers: decimals, client order ids and addresses.

Every function raises `SignRefused` on an input it will not encode; none of them rounds a value silently.
"""

from __future__ import annotations

import re
from decimal import Decimal
from typing import Any

WIRE_DECIMALS = 8
_ADDRESS = re.compile(r"0x[0-9a-f]{40}")


class SignRefused(ValueError):
    """An action, field or value this package will not build or sign."""


def decimal_to_wire(x: Any) -> str:
    """A positive or zero Decimal as the venue's wire string: at most 8 decimals, normalised, never "-0".

    The venue's own SDK does the same from a float (`float_to_wire`); a Decimal avoids the float round trip.
    """
    if not isinstance(x, Decimal) or not x.is_finite():
        raise SignRefused(f"not a finite Decimal: {x!r}")
    q = x.quantize(Decimal(1).scaleb(-WIRE_DECIMALS))
    if q != x:
        raise SignRefused(f"{x} has more than {WIRE_DECIMALS} decimals")
    if q == 0:
        return "0"
    return f"{q.normalize():f}"


def is_positive_wire(x: Any) -> bool:
    """True for a string `decimal_to_wire` would produce from a positive Decimal."""
    if not isinstance(x, str):
        return False
    try:
        d = Decimal(x)
    except ArithmeticError:
        return False
    if not d.is_finite() or d <= 0:
        return False
    try:
        return decimal_to_wire(d) == x
    except SignRefused:
        return False


def check_cloid(cloid: Any) -> str:
    """A client order id: 0x and 32 lowercase hex characters (the venue's 128-bit id). Returned unchanged."""
    if not (isinstance(cloid, str) and len(cloid) == 34 and re.fullmatch(r"0x[0-9a-f]{32}", cloid)):
        raise SignRefused(f"cloid must be 0x + 32 lowercase hex characters: {cloid!r}")
    return cloid


ZERO_ADDRESS = "0x" + "0" * 40


def check_address(addr: Any, what: str = "address") -> str:
    """An address in the lowercase form the venue's SDK sends (it lowercases the builder before signing). The zero
    address is nobody's and is refused."""
    if not (isinstance(addr, str) and _ADDRESS.fullmatch(addr)):
        raise SignRefused(f"{what} must be 0x + 40 lowercase hex characters: {addr!r}")
    if addr == ZERO_ADDRESS:
        raise SignRefused(f"{what} is the zero address")
    return addr


U64_MAX = 2**64 - 1


def is_index(x: Any) -> bool:
    """A non-negative integer that fits the wire's u64 (a nonce, an order id, a fee, a timestamp)."""
    return isinstance(x, int) and not isinstance(x, bool) and 0 <= x <= U64_MAX
