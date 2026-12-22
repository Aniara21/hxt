"""The venue's answers to an order, a cancel and an `orderStatus` read, parsed into outcomes. Pure.

An order answer carries one status per order. The exchange page documents three shapes: `{"resting": {"oid"}}`,
`{"filled": {"totalSz", "avgPx", "oid"}}` and `{"error": "..."}`. Any other shape (the children of a bracket may
answer with a plain string) is **unconfirmed**: the caller reconciles it by `orderStatus` on the order's client id
before it does anything else, and never sends it again blind. A transport failure is unconfirmed for every order in
the action, for the same reason.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from hxt.status import classify


class VenueRefused(RuntimeError):
    """The venue refused the whole action (`status` not `ok`). A definite answer: nothing was placed."""


class TransportUnknown(RuntimeError):
    """The action may or may not have reached the venue. Reconcile; never resend blind."""


@dataclass(frozen=True)
class Resting:
    oid: int


@dataclass(frozen=True)
class Filled:
    oid: int
    total_sz: Decimal
    avg_px: Decimal


@dataclass(frozen=True)
class Rejected:
    message: str


@dataclass(frozen=True)
class Unconfirmed:
    raw: str


Outcome = Resting | Filled | Rejected | Unconfirmed


def _statuses(answer: Any, n: int, what: str) -> list[Any]:
    if not isinstance(answer, Mapping):
        raise TransportUnknown(f"{what}: the answer is not an object")
    if answer.get("status") != "ok":
        raise VenueRefused(f"{what}: refused: {str(answer.get('response'))[:300]}")
    resp = answer.get("response")
    data = resp.get("data") if isinstance(resp, Mapping) else None
    statuses = data.get("statuses") if isinstance(data, Mapping) else None
    if not isinstance(statuses, list) or len(statuses) != n:
        return [None] * n  # an ok answer of an unexpected shape: every order unconfirmed
    return statuses


def _dec(v: Any) -> Decimal | None:
    try:
        d = Decimal(v) if isinstance(v, str) else None
    except InvalidOperation:
        return None
    return d if d is not None and d.is_finite() else None


def parse_order_answer(answer: Any, n: int) -> list[Outcome]:
    out: list[Outcome] = []
    for s in _statuses(answer, n, "order"):
        if isinstance(s, Mapping) and len(s) == 1:
            ((k, v),) = s.items()
            if k == "error" and isinstance(v, str):
                out.append(Rejected(v))
                continue
            if k == "resting" and isinstance(v, Mapping) and type(v.get("oid")) is int:
                out.append(Resting(v["oid"]))
                continue
            if k == "filled" and isinstance(v, Mapping) and type(v.get("oid")) is int:
                sz, px = _dec(v.get("totalSz")), _dec(v.get("avgPx"))
                if sz is not None and px is not None and sz > 0 and px > 0:
                    out.append(Filled(v["oid"], sz, px))
                    continue
        out.append(Unconfirmed(str(s)[:200]))
    return out


def parse_cancel_answer(answer: Any, n: int) -> list[str | None]:
    """Per cancel: None when the venue says "success", else its error (an order already filled or cancelled is a
    definite answer too). An unexpected shape is unconfirmed."""
    out: list[str | None] = []
    for s in _statuses(answer, n, "cancel"):
        if s == "success":
            out.append(None)
        elif isinstance(s, Mapping) and isinstance(s.get("error"), str):
            out.append(s["error"])
        else:
            raise TransportUnknown(f"cancel: unexpected status {str(s)[:200]}")
    return out


@dataclass(frozen=True)
class OrderState:
    status: str  # one of the venue's documented statuses (status.ORDER_STATUSES)
    remaining_sz: Decimal
    orig_sz: Decimal


def parse_order_status(answer: Any) -> OrderState | None:
    """`orderStatus` → the order's state, or None when the venue has no such order (`unknownOid`)."""
    if isinstance(answer, Mapping) and answer.get("status") == "unknownOid":
        return None
    try:
        outer = answer["order"]
        inner = outer["order"]
        status = outer["status"]
    except (KeyError, TypeError) as exc:
        raise TransportUnknown(f"orderStatus: unexpected shape ({exc})") from exc
    if not (isinstance(answer, Mapping) and answer.get("status") == "order"):
        raise TransportUnknown("orderStatus: unexpected shape")
    classify(status)  # an undocumented status stops the tool
    sz, orig = _dec(inner.get("sz")), _dec(inner.get("origSz"))
    if sz is None or orig is None:
        raise TransportUnknown("orderStatus: sizes are not decimals")
    return OrderState(status=status, remaining_sz=sz, orig_sz=orig)


def order_status_request(user: str, cloid: str) -> dict[str, Any]:
    return {"type": "orderStatus", "user": user, "oid": cloid}


def cloids_of(action: Mapping[str, Any]) -> Sequence[str | None]:
    return [o.get("c") for o in action.get("orders", [])]
