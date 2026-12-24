"""send.py against a mock transport: the guard on each limit order, the kill switch, the payload, the answers."""

from __future__ import annotations

import json
from decimal import Decimal as D

import httpx
import pytest
from tests.conftest import SDK_TEST_KEY

import hxt
from hxt import exchange as ex
from hxt import l1sign
from hxt import orders as od
from hxt import send as sd
from hxt.guard import GuardLimits, GuardRefused
from hxt.keys import load_agent_key
from hxt.killswitch import KillSwitch, KillSwitchSet
from hxt.markets import Market
from hxt.nonce import NonceSource
from hxt.sessions import Phase
from hxt.wire import SignRefused

ACCOUNT = "0x" + "1" * 40
LIMITS = GuardLimits(max_mark_gap_bps=D(50), max_limit_gap_bps=D(100), max_exit_band_bps=D(300))


def market(mark="186.30", oracle="186.25") -> Market:
    return Market(
        dex="xyz", coin="xyz:TSLA", asset=110005, index_in_meta=5, sz_decimals=3, max_leverage=10,
        margin_table_id=10, margin_mode="noCross", only_isolated=True, delisted=False, collateral_token=0,
        oracle_px=D(oracle), mark_px=D(mark), mid_px=D(mark), open_interest=D(1),
    )  # fmt: skip


def cl():
    return od.new_cloid_factory("00000000000000cc")


def entry(px="186.25", bracket=True):
    b = od.Bracket(tp=od.Trigger(D(220), D(220)), sl=od.Trigger(D(150), D(149))) if bracket else None
    return od.single_shot(
        market(), is_buy=True, size=D(1), limit_px=D(px), tif="Gtc", bracket=b, builder=None, cloid=cl()
    )


def test_the_guard_checks_entries_and_skips_bracket_children():
    # the children sit 18 % away; only the entry is measured
    assert (
        len(sd.guard_action(entry(), limits=LIMITS, market=market(), phase=Phase.REGULAR, position=D(0))) == 1
    )
    with pytest.raises(GuardRefused, match="limit"):
        sd.guard_action(entry(px="190"), limits=LIMITS, market=market(), phase=Phase.REGULAR, position=D(0))
    with pytest.raises(GuardRefused, match="reduce-only mode"):
        sd.guard_action(entry(), limits=LIMITS, market=market(), phase=Phase.INTERNAL, position=D(0))
    with pytest.raises(GuardRefused, match="bp from the oracle"):
        sd.guard_action(entry(), limits=LIMITS, market=market(mark="190"), phase=Phase.REGULAR, position=D(0))


def test_a_flatten_passes_off_hours_and_a_mislabelled_order_does_not():
    flat = od.flatten(market(), position=D(-1), band_bps=D(50), builder=None, cloid=cl())
    (d,) = sd.guard_action(
        flat, limits=LIMITS, market=market(mark="190"), phase=Phase.INTERNAL, position=D(-1)
    )
    assert d.reduce_only
    # the same buy when nothing is held adds exposure but says reduce-only
    with pytest.raises(GuardRefused, match="marked reduce-only"):
        sd.guard_action(flat, limits=LIMITS, market=market(), phase=Phase.REGULAR, position=D(0))
    # an entry against a short of equal size reduces, but is not marked reduce-only
    with pytest.raises(GuardRefused, match="not marked"):
        sd.guard_action(
            entry(bracket=False), limits=LIMITS, market=market(), phase=Phase.REGULAR, position=D(-5)
        )


def test_the_guard_refuses_an_order_for_another_market():
    other = l1sign.order_action(
        [l1sign.limit_order(asset=110006, is_buy=True, px=D(186), sz=D(1), reduce_only=False, tif="Gtc")]
    )
    with pytest.raises(GuardRefused, match="asset"):
        sd.guard_action(other, limits=LIMITS, market=market(), phase=Phase.REGULAR, position=D(0))


@pytest.fixture
def sender_parts(tmp_path):
    key_file = tmp_path / "agent.key"
    key_file.write_text(SDK_TEST_KEY)
    key_file.chmod(0o600)
    key = load_agent_key(key_file, account_address=ACCOUNT)
    nonces = NonceSource(clock_ms=lambda: 1_700_000_000_000)
    return key, nonces, KillSwitch(tmp_path / "STOP"), tmp_path


class FakeReads:
    def __init__(self, mark="186.30", position="0", phase=Phase.REGULAR, fail=False):
        self.mark, self.pos, self.ph, self.fail = mark, D(position), phase, fail

    def market_by_asset(self, asset):
        if self.fail:
            raise ex.TransportUnknown("info down")
        if asset != 110005:
            raise GuardRefused(f"asset {asset} is not listed on xyz")
        return market(mark=self.mark)

    def position(self, coin):
        return self.pos

    def phase(self, coin):
        return self.ph

    def check_dex(self):
        self.dex_checks = getattr(self, "dex_checks", 0) + 1

    def asset_doubt(self):
        return None


def make_sender(parts, handler, reads=None):
    key, nonces, kill, _ = parts
    return sd.Sender(
        key=key, nonces=nonces, kill=kill, mainnet=True, limits=LIMITS, reads=reads or FakeReads(),
        transport=httpx.MockTransport(handler),
    )  # fmt: skip


def test_the_payload_is_signed_by_the_agent_and_posted_to_the_exchange(sender_parts):
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200, json={"status": "ok", "response": {"type": "order", "data": {"statuses": []}}}
        )

    s = make_sender(sender_parts, handler)
    action = entry()
    s.send(action)
    (req,) = seen
    assert str(req.url) == sd.MAINNET_EXCHANGE and req.headers["user-agent"] == f"hxt/{hxt.__version__}"
    body = json.loads(req.content)
    assert list(body) == ["action", "nonce", "signature", "vaultAddress", "expiresAfter"]
    assert body["action"] == action and body["vaultAddress"] is None and body["expiresAfter"] is None
    signer = l1sign.recover_signer(action, body["signature"], body["nonce"], is_mainnet=True)
    assert signer.lower() == sender_parts[0].address


def test_the_kill_switch_stops_orders_but_not_cancels(sender_parts):
    sent = []
    s = make_sender(sender_parts, lambda r: sent.append(r) or httpx.Response(200, json={"status": "ok"}))
    (sender_parts[3] / "STOP").touch()
    with pytest.raises(KillSwitchSet):
        s.send(entry())
    s.send(l1sign.cancel_by_cloid_action([(110005, "0x" + "0" * 31 + "1")]))
    assert len(sent) == 1


@pytest.mark.parametrize(
    "handler",
    [
        lambda r: httpx.Response(429),
        lambda r: httpx.Response(502),
        lambda r: httpx.Response(200, text="<html>challenge</html>"),
        lambda r: (_ for _ in ()).throw(httpx.ReadTimeout("slow", request=r)),
    ],
)
def test_every_transport_failure_is_unknown(sender_parts, handler):
    with pytest.raises(ex.TransportUnknown):
        make_sender(sender_parts, handler).send(entry())


def test_only_the_actions_this_tool_sends(sender_parts):
    s = make_sender(sender_parts, lambda r: httpx.Response(200, json={}))
    with pytest.raises(SignRefused):  # the tool's own refusal, before the POST: not the venue's
        s.send({"type": "usdSend", "destination": ACCOUNT, "amount": "1"})


def test_position_and_touch_parsers():
    state = {"assetPositions": [{"position": {"coin": "xyz:TSLA", "szi": "-1.5"}, "type": "oneWay"}]}
    assert sd.parse_position(state, "xyz:TSLA") == D("-1.5")
    assert sd.parse_position(state, "xyz:NVDA") == 0
    with pytest.raises(ex.TransportUnknown):
        sd.parse_position({"assetPositions": [state["assetPositions"][0]] * 2}, "xyz:TSLA")
    with pytest.raises(ex.TransportUnknown):
        sd.parse_position({}, "xyz:TSLA")
    book = {
        "coin": "xyz:TSLA",
        "levels": [[{"px": "186.2", "sz": "1", "n": 1}], [{"px": "186.3", "sz": "2", "n": 1}]],
    }
    assert sd.parse_touch(book, "xyz:TSLA") == (D("186.2"), D("186.3"))
    for bad in (
        {**book, "levels": [[], book["levels"][1]]},  # an empty side
        {**book, "levels": [book["levels"][1], book["levels"][0]]},  # crossed
        {**book, "coin": "xyz:NVDA"},
    ):
        with pytest.raises(ex.TransportUnknown):
            sd.parse_touch(bad, "xyz:TSLA")


# --- the guard cannot be skipped (finding 1) ------------------------------------------------------


def _ok(sent):
    def handler(request):
        sent.append(request)
        return httpx.Response(200, json={"status": "ok"})

    return handler


@pytest.mark.parametrize(
    ("reads", "action", "match"),
    [
        (FakeReads(), lambda: entry(px="190"), "limit"),  # limit 2 % from the oracle
        (FakeReads(mark="190"), lambda: entry(), "bp from the oracle"),  # mark gap
        (FakeReads(phase=Phase.INTERNAL), lambda: entry(), "reduce-only mode"),  # off hours
        (FakeReads(fail=True), lambda: entry(), "could not read"),  # no reads, no order
    ],
)
def test_every_public_path_runs_the_guard_before_the_post(sender_parts, reads, action, match):
    sent = []
    s = make_sender(sender_parts, _ok(sent), reads=reads)
    venue = sd.LiveVenue(reads=None, sender=s)  # the venue adds nothing: it posts through the sender
    for path in (s.send, venue.send):
        with pytest.raises(GuardRefused, match=match):
            path(action())
    assert sent == []


def test_a_guarded_order_is_posted_and_cancels_need_no_guard(sender_parts):
    sent = []
    s = make_sender(sender_parts, _ok(sent), reads=FakeReads(fail=True))
    s.send(l1sign.cancel_by_cloid_action([(110005, "0x" + "0" * 31 + "1")]))  # no reads needed
    assert len(sent) == 1
    s = make_sender(sender_parts, _ok(sent))
    s.send(entry())
    assert len(sent) == 2


def test_the_one_post_sits_after_the_guard_in_the_source():
    import ast
    import inspect

    tree = ast.parse(inspect.getsource(sd))
    posting = [
        f.name
        for f in ast.walk(tree)
        if isinstance(f, ast.FunctionDef)
        and any(
            isinstance(n, ast.Attribute) and n.attr == "post" and "_client" in ast.unparse(n)
            for n in ast.walk(f)
        )
    ]
    assert posting == ["send"]
    src = inspect.getsource(sd.Sender.send)
    assert src.index("self._guard(action)") < src.index("self._client.post")


# --- named refusals on the market lookup (finding 3) ---------------------------------------------


def test_an_action_for_two_markets_is_a_named_refusal(sender_parts):
    sent = []
    s = make_sender(sender_parts, _ok(sent))
    two = l1sign.order_action(
        [
            l1sign.limit_order(asset=110005, is_buy=True, px=D(186), sz=D(1), reduce_only=False, tif="Gtc"),
            l1sign.limit_order(asset=110006, is_buy=True, px=D(186), sz=D(1), reduce_only=False, tif="Gtc"),
        ]
    )
    with pytest.raises(GuardRefused, match="one market"):
        s.send(two)
    assert sent == []


class SnapshotInfo:
    def __init__(self):
        from tests.conftest import FIXTURES

        self.snap = json.loads((FIXTURES / "venue_snapshot.json").read_text())

    def post(self, request):
        if request["type"] == "metaAndAssetCtxs":
            return self.snap["metaAndAssetCtxs"][request["dex"]]
        if request["type"] == "clearinghouseState":
            return {"assetPositions": []}
        if request["type"] == "perpDexs":
            return self.snap["perpDexs"]
        raise AssertionError(request)


def snapshot_reads():
    from hxt import markets as mk

    info = SnapshotInfo()
    idx = mk.dex_index(info.snap["perpDexs"], "xyz")
    return sd.InfoReads(
        info=info, account=ACCOUNT, dex="xyz", perp_dex_index=idx, phase_of=lambda c: Phase.REGULAR
    )


def test_an_asset_the_dex_does_not_list_is_a_named_refusal(sender_parts):
    reads = snapshot_reads()
    assert reads.market_by_asset(110001).coin == "xyz:TSLA"
    with pytest.raises(GuardRefused, match="asset 119999 is not listed on xyz"):
        reads.market_by_asset(119999)
    with pytest.raises(GuardRefused, match="xyz:NOPE is not listed on xyz"):
        reads.market("xyz:NOPE")
    sent = []
    s = make_sender(sender_parts, _ok(sent), reads=reads)
    unlisted = l1sign.order_action(
        [l1sign.limit_order(asset=119999, is_buy=True, px=D(186), sz=D(1), reduce_only=False, tif="Gtc")]
    )
    with pytest.raises(GuardRefused, match="not listed"):
        s.send(unlisted)
    assert sent == []


def test_a_watched_market_never_listed_is_refused_and_one_that_leaves_stops():
    import copy

    from hxt.status import StatusStop, StatusWatch

    reads = snapshot_reads()
    reads.watch = StatusWatch(frozenset({"xyz:NOPE"}))
    with pytest.raises(GuardRefused, match="xyz:NOPE is not listed on xyz"):
        reads.markets()  # never there: a refusal (the command line exits 2, nothing sent)
    reads.watch = StatusWatch(frozenset({"xyz:TSLA"}))
    reads.markets()
    gone = copy.deepcopy(reads.info.snap["metaAndAssetCtxs"]["xyz"])
    i = next(i for i, r in enumerate(gone[0]["universe"]) if r["name"] == "xyz:TSLA")
    gone[0]["universe"][i]["name"] = "xyz:GONE"
    reads.info.snap["metaAndAssetCtxs"]["xyz"] = gone
    with pytest.raises(StatusStop, match="no longer"):
        reads.markets()  # seen, then gone: a stop


def test_a_position_bracket_needs_no_guard_reads_and_goes_out_when_the_market_cannot_be_read(sender_parts):
    """Reduce-only triggers only: the guard checks none of them, so the sender reads nothing for it (the engine's
    wind-down after a status stop must still be able to protect the position)."""
    sent = []
    s = make_sender(sender_parts, _ok(sent), reads=FakeReads(fail=True))
    action = od.position_bracket(
        market(), position=D(1), entry_px=D("186.25"), bracket=od.Bracket(tp=None, sl=od.Trigger(D(170), D(169))),
        builder=None, cloid=od.new_cloid_factory("00000000000000ab"),
    )  # fmt: skip
    s.send(action)
    assert len(sent) == 1
    entry = l1sign.order_action(
        [l1sign.limit_order(asset=110005, is_buy=True, px=D("186.25"), sz=D(1), reduce_only=False, tif="Alo")]
    )
    with pytest.raises(GuardRefused, match="could not read"):
        s.send(entry)
    assert len(sent) == 1
