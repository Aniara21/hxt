"""Whose key is it? The file check compares the key with one address, the configured account. The venue knows the rest:
a main wallet's key, or another account's agent, would trade an account this tool is not reading."""

from __future__ import annotations

import json
from decimal import Decimal as D
from pathlib import Path

import httpx
import pytest
from tests.test_cli import ORDER, PEG, run, write_config
from tests.test_request_budget import Clock, World

from hxt import cli, v1
from hxt import config as cf
from hxt.keys import check_role

OTHER = "0x" + "4" * 40
WRONG = [
    pytest.param({"role": "user"}, "main wallet", id="a main wallet"),
    pytest.param({"role": "vault"}, "main wallet", id="a vault"),
    pytest.param({"role": "subAccount", "data": {"master": OTHER}}, "main wallet", id="a sub-account"),
    pytest.param({"role": "agent", "data": {"user": OTHER}}, "another account", id="another account's agent"),
    pytest.param({"role": "missing"}, "not approved", id="unknown to the venue"),
]
UNREADABLE = [{"role": "agent"}, {"role": "agent", "data": {}}, {"role": "new"}, {}, [], None, "agent"]
HOLDING = {
    "close": [],
    "protect": ["--sl", "340"],
    "cancel": ["--cloid", "0x" + "c" * 32, "--sl", "340"],
}


def _world(role=None, *, held=False) -> World:
    w = World(Clock())
    if role is not None:
        w.role = role
    if held:
        w.pos = D(1)
    return w


def _argv(tmp_path, command, *extra):
    return [
        command,
        "--config",
        str(write_config(tmp_path, live=True)),
        "--coin",
        "xyz:TSLA",
        *extra,
        "--live",
    ]


def _order(tmp_path):
    return ["order", "--config", str(write_config(tmp_path, live=True)), *ORDER, "--live"]


def _down(world, status=500):
    real = world.info

    def info(request):
        if json.loads(request.content)["type"] == "userRole":
            return httpx.Response(status, json={"err": "down"})
        return real(request)

    world.info = info
    return world


@pytest.mark.parametrize(("role", "why"), WRONG)
def test_a_live_order_with_the_wrong_key_sends_nothing(tmp_path, role, why):
    code, lines, world = run(tmp_path, _order(tmp_path), world=_world(role))
    assert code == cli.REFUSED_EXIT and world.exchange_log == [] and why in "\n".join(lines)


@pytest.mark.parametrize("command", HOLDING)
@pytest.mark.parametrize(("role", "why"), WRONG)
def test_no_other_command_signs_with_the_wrong_key(tmp_path, command, role, why):
    world = _world(role, held=True)
    code, lines, world = run(tmp_path, _argv(tmp_path, command, *HOLDING[command]), world=world)
    assert code != 0 and world.exchange_log == [] and why in "\n".join(lines)


@pytest.mark.parametrize(("role", "why"), WRONG)
def test_check_refuses_the_wrong_key(tmp_path, role, why):
    code, lines, _ = run(tmp_path, ["check", "--config", str(write_config(tmp_path))], world=_world(role))
    assert code == cli.REFUSED_EXIT and why in "\n".join(lines)


def test_check_says_the_key_is_this_accounts_agent(tmp_path):
    code, lines, _ = run(tmp_path, ["check", "--config", str(write_config(tmp_path))])
    assert code == 0 and any("API wallet of this account" in x for x in lines)


@pytest.mark.parametrize("role", UNREADABLE, ids=str)
def test_an_answer_it_cannot_read_opens_nothing(tmp_path, role):
    world = _world()
    world.role = role
    code, _, world = run(tmp_path, _order(tmp_path), world=world)
    assert code == cli.REFUSED_EXIT and world.exchange_log == []


@pytest.mark.parametrize("status", [429, 500])
def test_a_lookup_that_fails_opens_nothing(tmp_path, status):
    code, lines, world = run(tmp_path, _order(tmp_path), world=_down(_world(), status))
    assert code == cli.REFUSED_EXIT and world.exchange_log == [] and "was not read" in "\n".join(lines)


@pytest.mark.parametrize("command", ["close", "protect"])
@pytest.mark.parametrize("status", [429, 500])
def test_a_lookup_that_fails_never_holds_back_a_stop_or_a_close(tmp_path, command, status):
    world = _down(_world(held=True), status)
    code, lines, world = run(tmp_path, _argv(tmp_path, command, *HOLDING[command]), world=world)
    assert code == v1.OK and len(world.actions) == 1 and "was not read" in "\n".join(lines)


def test_the_account_is_compared_without_regard_to_case():
    mixed = "0xAbCdEf" + "0" * 34
    for a, b in ((mixed, mixed.lower()), (mixed.lower(), mixed)):
        check_role({"role": "agent", "data": {"user": a}}, b)


@pytest.mark.parametrize("status", [429, 500])
def test_a_lookup_that_fails_does_not_hold_back_a_cancel(tmp_path, status):
    world, cloid = _down(_world(), status), "0x" + "c" * 32
    world.orders[cloid], world.size[cloid] = "open", "1"
    world.entries.append(cloid)
    argv = _argv(tmp_path, "cancel", "--cloid", cloid)
    code, lines, world = run(tmp_path, argv, world=world)
    assert code == v1.OK and world.orders[cloid] != "open" and "was not read" in "\n".join(lines)


def _peg(tmp_path):
    return ["peg", "--config", str(write_config(tmp_path, live=True)), *PEG, "--live"]


@pytest.mark.parametrize(("role", "why"), WRONG)
def test_a_live_peg_with_the_wrong_key_sends_nothing(tmp_path, role, why):
    code, lines, world = run(tmp_path, _peg(tmp_path), world=_world(role))
    assert code == cli.REFUSED_EXIT and world.exchange_log == [] and why in "\n".join(lines)


def test_a_live_peg_opens_nothing_when_the_lookup_fails(tmp_path):
    code, _, world = run(tmp_path, _peg(tmp_path), world=_down(_world()))
    assert code == cli.REFUSED_EXIT and world.exchange_log == []


def test_a_dry_order_asks_nothing_about_the_key(tmp_path):
    _, _, world = run(tmp_path, ["order", "--config", str(write_config(tmp_path)), *ORDER])
    assert "userRole" not in world.seq


@pytest.mark.parametrize("command", ["order", *HOLDING])
@pytest.mark.parametrize("damaged", ["not json", '{"nonce": -1}'])
def test_a_damaged_nonce_file_is_a_refusal_that_says_what_to_do(tmp_path, command, damaged):
    world = _world(held=command != "order")
    argv = _order(tmp_path) if command == "order" else _argv(tmp_path, command, *HOLDING[command])
    nonce_file = cf.load(Path(argv[2])).nonce_file
    nonce_file.parent.mkdir(parents=True, exist_ok=True)
    nonce_file.write_text(damaged)
    code, lines, world = run(tmp_path, argv, world=world)
    assert code != 0 and world.exchange_log == [] and "delete it" in "\n".join(lines)
