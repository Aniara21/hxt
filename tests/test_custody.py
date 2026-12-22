"""keys.py, nonce.py and killswitch.py: the agent key file, the master-key refusal, nonces across processes, and
the kill switch outside the process."""

from __future__ import annotations

import json
import multiprocessing as mp
import os
import pickle
from pathlib import Path

import pytest
from tests.conftest import SDK_TEST_KEY

from hxt import l1sign
from hxt._eth import Account
from hxt.keys import AgentKey, KeyRefused, load_agent_key
from hxt.killswitch import KillSwitch, KillSwitchSet
from hxt.nonce import DAY_MS, NonceRefused, NonceSource

# Fixed, meaningless keys built at run time (no key is generated, and none appears as a literal).
OTHER_KEY = "0x" + "22" * 32
SDK_ADDR = Account.from_key(SDK_TEST_KEY).address.lower()
OTHER_ADDR = Account.from_key(OTHER_KEY).address.lower()


def keyfile(tmp_path: Path, text: str, mode: int = 0o600, name: str = "agent.key") -> Path:
    p = tmp_path / name
    p.write_text(text)
    p.chmod(mode)
    return p


# --- keys --------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("mode", [0o600, 0o400])
def test_an_owner_only_agent_key_loads(tmp_path, mode):
    k = load_agent_key(keyfile(tmp_path, SDK_TEST_KEY + "\n", mode), account_address=OTHER_ADDR)
    assert k.address == SDK_ADDR


def test_a_key_without_its_prefix_is_the_same_key(tmp_path):
    k = load_agent_key(keyfile(tmp_path, SDK_TEST_KEY[2:]), account_address=OTHER_ADDR)
    assert k.address == SDK_ADDR


def test_the_master_key_is_refused(tmp_path):
    with pytest.raises(KeyRefused, match="master"):
        load_agent_key(keyfile(tmp_path, SDK_TEST_KEY), account_address=SDK_ADDR)
    upper = "0x" + SDK_ADDR[2:].upper()
    with pytest.raises(KeyRefused, match="master"):
        load_agent_key(keyfile(tmp_path, SDK_TEST_KEY, name="k2"), account_address=upper)


@pytest.mark.parametrize("mode", [0o640, 0o604, 0o660, 0o644, 0o700 | 0o020])
def test_group_or_other_bits_are_refused(tmp_path, mode):
    with pytest.raises(KeyRefused, match="owner-only"):
        load_agent_key(keyfile(tmp_path, SDK_TEST_KEY, mode), account_address=OTHER_ADDR)


@pytest.mark.parametrize(
    "text", ["", "0x1234", SDK_TEST_KEY + "00", "zz" * 32, SDK_TEST_KEY + "\n" + OTHER_KEY]
)
def test_malformed_key_files_are_refused_without_echoing(tmp_path, text):
    with pytest.raises(KeyRefused) as exc:
        load_agent_key(keyfile(tmp_path, text), account_address=OTHER_ADDR)
    assert SDK_TEST_KEY[4:20] not in str(exc.value)


def test_links_directories_and_missing_files_are_refused(tmp_path):
    real = keyfile(tmp_path, SDK_TEST_KEY)
    link = tmp_path / "link.key"
    link.symlink_to(real)
    with pytest.raises(KeyRefused, match="regular file"):
        load_agent_key(link, account_address=OTHER_ADDR)
    d = tmp_path / "dir"
    d.mkdir(mode=0o700)
    with pytest.raises(KeyRefused, match="regular file"):
        load_agent_key(d, account_address=OTHER_ADDR)
    with pytest.raises(KeyRefused, match="no such file"):
        load_agent_key(tmp_path / "nope", account_address=OTHER_ADDR)
    with pytest.raises(KeyRefused, match="too large"):
        load_agent_key(keyfile(tmp_path, "0" * 500, name="big"), account_address=OTHER_ADDR)


def test_the_key_never_shows(tmp_path):
    k = load_agent_key(keyfile(tmp_path, SDK_TEST_KEY), account_address=OTHER_ADDR)
    for text in (repr(k), str(k), f"{k}", repr(vars(type(k)))):
        assert SDK_TEST_KEY[2:] not in text.lower()
    with pytest.raises(AttributeError):
        k.__dict__  # noqa: B018
    with pytest.raises(TypeError):
        pickle.dumps(k)


def test_an_agent_key_signs_through_the_checked_schema(tmp_path):
    k = load_agent_key(keyfile(tmp_path, SDK_TEST_KEY), account_address=OTHER_ADDR)
    action = l1sign.cancel_action([(110005, 42)])
    sig = k.sign_l1(action, 1765700000000, is_mainnet=True)
    assert l1sign.recover_signer(action, sig, 1765700000000, is_mainnet=True).lower() == SDK_ADDR
    with pytest.raises(l1sign.SignRefused):
        k.sign_l1({"type": "withdraw3", "destination": OTHER_ADDR}, 1765700000000, is_mainnet=True)
    for bad in (1765700000000, 1765699999999, "1765700060000"):
        with pytest.raises(KeyRefused, match="expires_after"):
            k.sign_l1(action, 1765700000000, is_mainnet=True, expires_after=bad)
    assert k.sign_l1(action, 1765700000000, is_mainnet=True, expires_after=1765700060000)


def test_agent_key_is_constructed_only_by_the_loader():
    """`AgentKey(...)` takes a key as given; the package builds one only in `load_agent_key`."""
    from tests.conftest import SRC

    callers = [p.name for p in SRC.rglob("*.py") if "AgentKey(" in p.read_text() and p.name != "keys.py"]
    assert callers == []
    assert "AgentKey(text, address)" in (SRC / "keys.py").read_text()
    assert AgentKey.__slots__


# --- nonces ------------------------------------------------------------------------------------------------


def test_nonces_increase_within_one_millisecond():
    src = NonceSource(clock_ms=lambda: 1_000)
    assert [src.next() for _ in range(3)] == [1_000, 1_001, 1_002]


def test_nonces_follow_the_clock_and_survive_a_restart(tmp_path):
    p = tmp_path / "state" / "nonce.json"
    t = [5_000]
    a = NonceSource(path=p, clock_ms=lambda: t[0])
    assert a.next() == 5_000
    assert oct(p.stat().st_mode & 0o777) == "0o600"
    t[0] = 4_000  # the clock went back a little; a new process starts
    b = NonceSource(path=p, clock_ms=lambda: t[0])
    assert b.next() == 5_001


def test_an_unreadable_or_bad_nonce_file_stops(tmp_path):
    p = tmp_path / "nonce.json"
    for text in ("not json", json.dumps({"n": 1}), json.dumps({"nonce": -1}), json.dumps({"nonce": "5"})):
        p.write_text(text)
        with pytest.raises(NonceRefused):
            NonceSource(path=p, clock_ms=lambda: 1).next()


def test_a_nonce_a_day_ahead_of_the_clock_stops(tmp_path):
    p = tmp_path / "nonce.json"
    p.write_text(json.dumps({"nonce": 10 * DAY_MS}))
    with pytest.raises(NonceRefused, match="ahead"):
        NonceSource(path=p, clock_ms=lambda: 9 * DAY_MS).next()


def _draw(path: str, n: int, q) -> None:
    src = NonceSource(path=Path(path), clock_ms=lambda: 1_000_000)
    q.put([src.next() for _ in range(n)])


def test_processes_sharing_the_file_never_draw_the_same_nonce(tmp_path):
    ctx = mp.get_context("spawn")
    q = ctx.Queue()
    procs = [ctx.Process(target=_draw, args=(str(tmp_path / "nonce.json"), 25, q)) for _ in range(4)]
    for pr in procs:
        pr.start()
    got = [x for _ in procs for x in q.get(timeout=60)]
    for pr in procs:
        pr.join(timeout=60)
    assert len(got) == 100 and len(set(got)) == 100


# --- kill switch -------------------------------------------------------------------------------------------


def test_kill_switch_refuses_everything_but_cancels(tmp_path):
    ks = KillSwitch(tmp_path / "STOP")
    order = {"type": "order", "orders": [], "grouping": "na"}
    ks.check(order)  # not set
    (tmp_path / "STOP").touch()
    with pytest.raises(KillSwitchSet):
        ks.check(order)
    for kind in ("updateLeverage", "scheduleCancel", "approveAgent", None):
        with pytest.raises(KillSwitchSet):
            ks.check({"type": kind})
    ks.check({"type": "cancel", "cancels": []})
    ks.check({"type": "cancelByCloid", "cancels": []})
    (tmp_path / "STOP").unlink()
    ks.check(order)


def test_kill_switch_fails_closed(tmp_path):
    d = tmp_path / "locked"
    d.mkdir()
    ks = KillSwitch(d / "STOP")
    d.chmod(0o000)
    try:
        if os.access(d, os.X_OK):  # running as a user that ignores modes: nothing to test here
            pytest.skip("permissions are not enforced for this user")
        assert ks.is_set()
        with pytest.raises(KillSwitchSet):
            ks.check({"type": "order"})
    finally:
        d.chmod(0o700)


def test_a_dangling_link_counts_as_set(tmp_path):
    (tmp_path / "STOP").symlink_to(tmp_path / "missing")
    assert KillSwitch(tmp_path / "STOP").is_set()


def test_a_set_switch_passes_a_position_bracket_and_nothing_that_could_add_or_cross(tmp_path):
    from decimal import Decimal as D

    from hxt import l1sign

    ks = KillSwitch(tmp_path / "STOP")
    (tmp_path / "STOP").touch()

    def trig(tpsl, px):
        return l1sign.trigger_order(
            asset=110005, is_buy=False, px=D(px), sz=D(1), trigger_px=D(px), is_market=True, tpsl=tpsl
        )

    ks.check(l1sign.order_action([trig("tp", "195"), trig("sl", "178")], grouping="positionTpsl"))
    entry = l1sign.limit_order(asset=110005, is_buy=True, px=D(186), sz=D(1), reduce_only=False, tif="Gtc")
    flatten = l1sign.limit_order(asset=110005, is_buy=False, px=D(185), sz=D(1), reduce_only=True, tif="Ioc")
    refused = [
        l1sign.order_action([entry]),
        l1sign.order_action([flatten]),  # reduce-only, but it crosses the book
        l1sign.order_action([entry, trig("tp", "195"), trig("sl", "178")], grouping="normalTpsl"),
        l1sign.order_action([trig("sl", "178")]),  # a lone trigger without the position grouping
        {"type": "order", "grouping": "positionTpsl", "orders": [{**trig("sl", "178"), "r": False}]},
        {"type": "order", "grouping": "positionTpsl", "orders": []},
    ]
    for action in refused:
        with pytest.raises(KillSwitchSet):
            ks.check(action)


def test_a_fifo_is_refused_without_hanging(tmp_path):
    fifo = tmp_path / "agent.key"
    os.mkfifo(fifo, 0o600)
    with pytest.raises(KeyRefused, match="FIFO"):
        load_agent_key(fifo, account_address=OTHER_ADDR)


def test_a_file_swapped_after_the_open_is_not_the_one_read(tmp_path, monkeypatch):
    """The checks and the read use one descriptor: replacing the path after the open changes nothing."""
    path = keyfile(tmp_path, SDK_TEST_KEY)
    impostor = keyfile(tmp_path, OTHER_KEY, mode=0o644, name="impostor.key")  # loose mode, another key
    real_fstat = os.fstat

    def fstat_then_swap(fd):
        st = real_fstat(fd)
        if impostor.exists():  # once: pytest may call fstat too
            impostor.replace(path)  # swap between the check and the read
        return st

    monkeypatch.setattr(os, "fstat", fstat_then_swap)
    key = load_agent_key(path, account_address="0x" + "3" * 40)
    assert not impostor.exists()  # the swap did happen
    assert key.address == SDK_ADDR  # the opened file, not the impostor


def test_a_closing_switch_passes_only_what_can_only_reduce(tmp_path):
    from decimal import Decimal as D

    from hxt import l1sign

    ks = KillSwitch(tmp_path / "STOP", closing=True)
    (tmp_path / "STOP").touch()

    def ioc(reduce_only):
        return l1sign.limit_order(
            asset=110005, is_buy=False, px=D(185), sz=D(1), reduce_only=reduce_only, tif="Ioc"
        )

    ks.check(l1sign.order_action([ioc(True)], grouping="na"))
    for action in (
        l1sign.order_action([ioc(False)], grouping="na"),
        {"type": "order", "orders": [], "grouping": "na"},
        {"type": "order", "orders": [ioc(True), ioc(False)], "grouping": "na"},
        {"type": "updateLeverage"},
    ):
        with pytest.raises(KillSwitchSet):
            ks.check(action)
