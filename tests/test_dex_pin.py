"""Where the asset id is pinned (the design rule on findings 11 and E): the first entry of a run is
preceded by a dex check made in that run, a position bracket sent long after the last check re-checks first (a failed
read does not hold the stop back; a moved dex refuses it), and a run whose asset id is in doubt says which bracket
rests and that the tool cannot move it."""

from __future__ import annotations

import copy
from decimal import Decimal as D

import httpx
import pytest
from tests.conftest import SDK_TEST_KEY
from tests.test_cli import ORDER, run, write_config
from tests.test_request_budget import SNAP, build
from tests.test_send import ACCOUNT, FakeReads, _ok, make_sender, market

from hxt import exchange as ex
from hxt import markets as mk
from hxt import orders as od
from hxt.guard import GuardRefused
from hxt.keys import load_agent_key
from hxt.killswitch import KillSwitch
from hxt.nonce import NonceSource
from hxt.peg import End
from hxt.send import DEX_CHECK_S
from hxt.status import StatusWatch


def test_the_first_order_of_a_run_follows_a_dex_check_made_in_that_run(tmp_path):
    code, _, world = run(
        tmp_path, ["order", "--config", str(write_config(tmp_path, live=True)), *ORDER, "--live"]
    )
    assert code == 0
    first = world.seq.index("order")
    assert (
        world.seq[:first].count("perpDexs") == 2
    )  # the start-up read, then the check before the order itself


@pytest.fixture
def parts(tmp_path):
    key_file = tmp_path / "agent.key"
    key_file.write_text(SDK_TEST_KEY)
    key_file.chmod(0o600)
    key = load_agent_key(key_file, account_address=ACCOUNT)
    return key, NonceSource(clock_ms=lambda: 1_700_000_000_000), KillSwitch(tmp_path / "STOP"), tmp_path


def _bracket():
    return od.position_bracket(
        market(), position=D(1), entry_px=D("186.25"), bracket=od.Bracket(tp=None, sl=od.Trigger(D(170), D(169))),
        builder=None, cloid=od.new_cloid_factory("00000000000000ab"),
    )  # fmt: skip


class Checking(FakeReads):
    def __init__(self, outcome=None):
        super().__init__(fail=True)  # the market cannot be read: the bracket must not need it
        self.outcome, self.checks, self.doubt = outcome, 0, None

    def check_dex(self):
        self.checks += 1
        if isinstance(self.outcome, mk.VenueChanged):
            self.doubt = str(self.outcome)
        if self.outcome is not None:
            raise self.outcome

    def asset_doubt(self):
        return self.doubt


def test_a_position_bracket_asks_for_the_dex_check_and_a_failed_read_does_not_hold_it_back(parts):
    sent = []
    reads = Checking(ex.TransportUnknown("perpDexs lost"))
    make_sender(parts, _ok(sent), reads=reads).send(_bracket())
    assert reads.checks == 1 and len(sent) == 1


def test_a_position_bracket_is_refused_when_its_dex_check_finds_the_dex_moved(parts):
    sent = []
    reads = Checking(mk.VenueChanged("perpDexs: 'xyz' moved from 1 to 2; every asset id would be wrong"))
    with pytest.raises(GuardRefused, match="asset id"):
        make_sender(parts, _ok(sent), reads=reads).send(_bracket())
    assert sent == []


def test_a_bracket_long_after_the_last_check_reads_perp_dexs_first(tmp_path):
    clock, world, _, e = build(tmp_path, budget=600)
    e.step()  # the entry rests (its own check)
    clock.t += DEX_CHECK_S + 1
    world.fill(D(1))
    mark = len(world.seq)
    e.step()  # the fill's bracket
    assert world.seq[mark:].index("perpDexs") < world.seq[mark:].index("order")


def test_an_asset_id_in_doubt_ends_naming_the_resting_bracket_that_the_tool_cannot_move(tmp_path):
    _, world, venue, e = build(tmp_path, budget=600)
    venue.reads.watch = StatusWatch(frozenset({"xyz:TSLA"}))
    e.step()
    world.fill(D(1))
    e.step()  # the bracket on 1 rests
    legs = [o["c"] for o in world.actions[-1]["orders"]]
    meta = copy.deepcopy(SNAP["metaAndAssetCtxs"]["xyz"])
    u = meta[0]["universe"]
    i = next(k for k, r in enumerate(u) if r["name"] == "xyz:TSLA")
    u[i - 1], u[i] = u[i], u[i - 1]
    meta[1][i - 1], meta[1][i] = meta[1][i], meta[1][i - 1]
    world.meta = meta
    assert e.step() is End.STOPPED
    said = e.log[-1]
    assert "asset id" in said and "cannot be moved by the tool" in said and all(c in said for c in legs)
    assert httpx  # used through the fixtures
