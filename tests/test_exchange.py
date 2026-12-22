"""exchange.py: the documented answer shapes parse; everything else is unconfirmed or stops."""

from __future__ import annotations

from decimal import Decimal as D

import pytest

from hxt import exchange as ex
from hxt.status import StatusStop


def ok(statuses):
    return {"status": "ok", "response": {"type": "order", "data": {"statuses": statuses}}}


def test_documented_order_statuses():
    got = ex.parse_order_answer(
        ok([{"resting": {"oid": 77738308}}, {"filled": {"totalSz": "0.02", "avgPx": "1891.4", "oid": 77747314}},
            {"error": "Order must have minimum value of $10."}]),
        3,
    )  # fmt: skip
    assert got == [
        ex.Resting(77738308),
        ex.Filled(77747314, D("0.02"), D("1891.4")),
        ex.Rejected(got[2].message),
    ]


@pytest.mark.parametrize(
    "status",
    [
        "waitingForFill",
        {"resting": {}},
        {"filled": {"totalSz": "x", "avgPx": "1", "oid": 1}},
        {"a": 1, "b": 2},
        None,
    ],
)
def test_other_shapes_are_unconfirmed(status):
    assert isinstance(ex.parse_order_answer(ok([status]), 1)[0], ex.Unconfirmed)


def test_wrong_count_or_shape_is_unconfirmed_and_a_refusal_is_definite():
    assert all(isinstance(o, ex.Unconfirmed) for o in ex.parse_order_answer(ok([]), 2))
    with pytest.raises(ex.VenueRefused):
        ex.parse_order_answer({"status": "err", "response": "no"}, 1)
    with pytest.raises(ex.TransportUnknown):
        ex.parse_order_answer("<html>", 1)


def test_cancel_answers():
    assert (
        ex.parse_cancel_answer(
            ok(["success", {"error": "Order was never placed, already canceled, or filled."}]), 2
        )[0]
        is None
    )
    with pytest.raises(ex.TransportUnknown):
        ex.parse_cancel_answer(ok(["maybe"]), 1)


def test_order_status_answers():
    body = {"status": "order", "order": {"order": {"sz": "0.0", "origSz": "0.0076"}, "status": "filled"}}
    assert ex.parse_order_status(body) == ex.OrderState("filled", D("0.0"), D("0.0076"))
    assert ex.parse_order_status({"status": "unknownOid"}) is None
    with pytest.raises(StatusStop):
        ex.parse_order_status(
            {"status": "order", "order": {"order": {"sz": "0", "origSz": "1"}, "status": "halted"}}
        )
    for bad in ({}, {"status": "order"}, {"status": "x", "order": {"order": {}, "status": "open"}}):
        with pytest.raises(ex.TransportUnknown):
            ex.parse_order_status(bad)
    assert ex.order_status_request("0x" + "ab" * 20, "0x" + "0" * 32)["type"] == "orderStatus"
