"""v1's commands from the command line, over the mock venue: status, protect, cancel and a live order, the action's
expiry on the wire, and the clock check."""

from __future__ import annotations

import json
from decimal import Decimal as D

import httpx
from tests.test_cli import ORDER, run, write_config
from tests.test_request_budget import Clock, World

from hxt import v1


def _cfg(tmp_path, live=True):
    return str(write_config(tmp_path, live=live))


def _bare(world: World) -> World:
    world.pos = D(1)
    return world


def test_status_reads_only_and_says_unprotected(tmp_path):
    code, lines, world = run(tmp_path, ["status", "--config", _cfg(tmp_path), "--coin", "xyz:TSLA"],
                             world=_bare(World(Clock())))  # fmt: skip
    assert (
        code == v1.UNPROTECTED
        and any(x.startswith("UNPROTECTED") for x in lines)
        and world.exchange_log == []
    )


def test_protect_sends_one_position_stop_then_nothing(tmp_path):
    world = _bare(World(Clock()))
    argv = ["protect", "--config", _cfg(tmp_path), "--coin", "xyz:TSLA", "--sl", "340", "--live"]
    code, _, world = run(tmp_path, argv, world=world)
    assert code == v1.OK and [a["grouping"] for a in world.actions] == ["positionTpsl"]
    assert world.actions[0]["orders"][0]["t"]["trigger"]["isMarket"] is True  # TRIGGER alone is a market stop
    code, _, world = run(tmp_path, argv, world=world)
    assert code == v1.OK and len(world.actions) == 1


def test_protect_is_dry_without_live(tmp_path):
    argv = ["protect", "--config", _cfg(tmp_path, live=False), "--coin", "xyz:TSLA", "--sl", "340"]
    code, lines, world = run(tmp_path, argv, world=_bare(World(Clock())))
    assert world.exchange_log == [] and any("dry run" in x for x in lines) and code == v1.UNPROTECTED


def test_a_live_order_carries_its_expiry_on_the_wire(tmp_path):
    world = World(Clock())
    payloads = []
    real = world.exchange

    def capture(request):
        payloads.append(json.loads(request.content))
        return real(request)

    world.exchange = capture
    code, _, _ = run(tmp_path, ["order", "--config", _cfg(tmp_path), *ORDER, "--live"], world=world)
    assert code == v1.OK and [p["action"].get("grouping") for p in payloads] == ["normalTpsl", "positionTpsl"]
    assert all(type(p["expiresAfter"]) is int for p in payloads)


def test_a_clock_off_the_venues_sends_nothing(tmp_path):
    world = World(Clock())
    world.time_ms += v1.SKEW_MS + 1_000
    code, lines, world = run(tmp_path, ["order", "--config", _cfg(tmp_path), *ORDER, "--live"], world=world)
    assert code == v1.REFUSED and world.exchange_log == [] and any("clock" in x for x in lines)


def test_a_resting_order_without_watch_is_refused_before_any_read(tmp_path):
    code, lines, world = run(
        tmp_path, ["order", "--config", _cfg(tmp_path), *ORDER, "--tif", "Alo", "--live"]
    )
    assert (
        code == v1.REFUSED
        and "untriggered" in lines[-1]
        and world.exchange_log == []
        and world.info_log == []
    )


def test_cancel_takes_a_resting_entry_and_reads_it_back(tmp_path):
    world = World(Clock())
    cloid = "0x" + "c" * 32
    world.orders[cloid] = "open"
    world.size[cloid] = "1"
    world.entries.append(cloid)
    argv = ["cancel", "--config", _cfg(tmp_path), "--coin", "xyz:TSLA", "--cloid", cloid, "--live"]
    code, _, world = run(tmp_path, argv, world=world)
    assert (
        code == v1.OK
        and world.orders[cloid] == "canceled"
        and [t for _, t in world.exchange_log] == ["cancelByCloid"]
    )


def test_the_watch_refuses_an_interval_above_its_maximum(tmp_path):
    argv = ["order", "--config", _cfg(tmp_path), *ORDER, "--tif", "Alo", "--watch", "--every", "9", "--live"]
    try:
        code, _, world = run(tmp_path, argv)
    except SystemExit as exc:  # argparse refuses it before the command runs
        assert exc.code == 2
        return
    assert code == v1.REFUSED and world.exchange_log == []


def test_status_answers_unknown_on_a_lost_read(tmp_path):
    world = World(Clock())
    real = world.info

    def lose_open_orders(request):
        if json.loads(request.content)["type"] == "frontendOpenOrders":
            return httpx.Response(503)
        return real(request)

    world.info = lose_open_orders
    code, lines, _ = run(tmp_path, ["status", "--config", _cfg(tmp_path), "--coin", "xyz:TSLA"], world=world)
    assert code == v1.UNKNOWN and any(x.startswith("UNKNOWN") for x in lines)
