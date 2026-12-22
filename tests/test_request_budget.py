"""What one order and one pegged step cost in `/info` weight, measured on the real client, sender and engine over
mock transports and a fake clock; and that a client capped at 60 weight a minute keeps the pegged loop inside it."""

from __future__ import annotations

import itertools
import json
from decimal import Decimal as D

import httpx
import pytest
from tests.conftest import FIXTURES, SDK_TEST_KEY

from hxt import markets as mk
from hxt import orders as od
from hxt import send as sd
from hxt.guard import GuardLimits
from hxt.info import InfoClient, weight
from hxt.keys import load_agent_key
from hxt.killswitch import KillSwitch
from hxt.nonce import NonceSource
from hxt.peg import End, HoldAndAlert, PeggedEntry, PegPlan
from hxt.sessions import Phase

ACCOUNT = "0x" + "3" * 40
COIN = "xyz:TSLA"  # asset 110001 in the snapshot: oracle 353.86, mark 353.77
SNAP = json.loads((FIXTURES / "venue_snapshot.json").read_text())


class Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.t += s


class World:
    """The venue as the mocks see it: a book, a position, the orders by client id, and a log of every request."""

    def __init__(self, clock: Clock) -> None:
        self.clock = clock
        self.bid, self.ask = D("353.70"), D("353.80")
        self.pos = D(0)
        self.orders: dict[str, str] = {}
        self.info_log: list[tuple[float, str, int]] = []
        self.exchange_log: list[tuple[float, str]] = []
        self.actions: list[dict] = []  # every exchange action, as sent
        self.seq: list[str] = []  # every request, info and exchange, in the order it came
        self.meta = None  # a replacement metaAndAssetCtxs answer, to change the venue mid-run
        self.dexs = None  # a replacement perpDexs answer
        self.max_fee = 10  # maxBuilderFee: what the account approved, in tenths of a basis point
        # userRole of the key: an agent of the tests' account
        self.role: object = {"role": "agent", "data": {"user": "0x" + "3" * 40}}
        self.size: dict[str, str] = {}  # cloid -> original size
        self.filled: dict[str, D] = {}  # cloid -> size filled
        self.entries: list[str] = []  # the client ids of orders that add exposure, in order
        self.time_ms = (
            1_797_346_800_000  # the venue's clock at the start: 2026-12-15T15:00Z, the tests' REGULAR
        )
        self.rows: dict[str, dict] = {}  # cloid -> the order's frontendOpenOrders fields

    def fill(self, size: D) -> None:
        """The open entry fills `size` more: the position grows and the entry's own status says so."""
        c = next(c for c in reversed(self.entries) if self.orders[c] == "open")
        self.filled[c] = self.filled.get(c, D(0)) + size
        self.pos += size
        if self.filled[c] == D(self.size[c]):
            self.orders[c] = "filled"

    def info(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.info_log.append((self.clock(), body["type"], weight(body)))
        self.seq.append(body["type"])
        kind = body["type"]
        if kind == "perpDexs":
            return httpx.Response(200, json=self.dexs or SNAP["perpDexs"])
        if kind == "maxBuilderFee":
            return httpx.Response(200, json=self.max_fee)
        if kind == "userRole":
            return httpx.Response(200, json=self.role)
        if kind == "metaAndAssetCtxs":
            return httpx.Response(200, json=self.meta or SNAP["metaAndAssetCtxs"][body["dex"]])
        if kind == "clearinghouseState":
            position = {"coin": COIN, "szi": str(self.pos), "entryPx": "353.7"}
            held = [{"position": position, "type": "oneWay"}] if self.pos else []
            return httpx.Response(200, json={"assetPositions": held})
        if kind == "l2Book":
            levels = [[{"px": str(self.bid), "sz": "5", "n": 1}], [{"px": str(self.ask), "sz": "5", "n": 1}]]
            t = self.time_ms + int(self.clock() * 1000)
            return httpx.Response(200, json={"coin": COIN, "time": t, "levels": levels})
        if kind == "frontendOpenOrders":
            live = [c for c, s in self.orders.items() if s == "open"]
            return httpx.Response(
                200,
                json=[
                    {
                        "coin": COIN,
                        "cloid": c,
                        "oid": i + 1,
                        "isTrigger": False,
                        "side": "B",
                        "sz": "1",
                        "reduceOnly": False,
                        "orderType": "Limit",
                        "isPositionTpsl": False,
                        **self.rows.get(c, {}),
                    }
                    for i, c in enumerate(live)
                ],
            )
        if kind == "orderStatus":
            s = self.orders.get(body["oid"])
            if s is None:
                return httpx.Response(200, json={"status": "unknownOid"})
            orig = self.size.get(body["oid"], "1")
            left = D(0) if s == "filled" else D(orig) - self.filled.get(body["oid"], D(0))
            inner = {"sz": str(left), "origSz": orig}
            return httpx.Response(200, json={"status": "order", "order": {"order": inner, "status": s}})
        raise AssertionError(kind)

    def exchange(self, request: httpx.Request) -> httpx.Response:
        action = json.loads(request.content)["action"]
        self.exchange_log.append((self.clock(), action["type"]))
        self.actions.append(action)
        self.seq.append(action["type"])
        if action["type"] == "order":
            statuses = []
            for i, o in enumerate(action["orders"]):
                self.orders[o["c"]] = "open"
                self.size[o["c"]] = o["s"]
                trig = o["t"].get("trigger")
                self.rows[o["c"]] = {
                    "side": "B" if o["b"] else "A", "sz": o["s"], "origSz": o["s"], "reduceOnly": o["r"],
                    "isTrigger": bool(trig),
                    "orderType": ("Stop" if trig["tpsl"] == "sl" else "Take Profit") + " Market" if trig else "Limit",
                    "isPositionTpsl": bool(trig) and float(o["s"]) == 0,
                }  # fmt: skip
                if not o["r"]:
                    self.entries.append(o["c"])
                if o["t"].get("limit", {}).get("tif") == "Ioc" and o["r"]:  # a close fills at once, in full
                    self.orders[o["c"]] = "filled"
                    closing_side = o["b"] == (self.pos < 0)
                    q = min(D(o["s"]), abs(self.pos)) if closing_side else D(0)
                    self.pos += q if o["b"] else -q
                    statuses.append({"filled": {"totalSz": str(q), "avgPx": o["p"], "oid": i + 1}})
                elif o["t"].get("limit", {}).get("tif") == "Ioc":  # a marketable entry fills at once, in full
                    self.fill(D(o["s"]) if o["b"] else -D(o["s"]))
                    statuses.append({"filled": {"totalSz": o["s"], "avgPx": o["p"], "oid": i + 1}})
                else:
                    statuses.append({"resting": {"oid": i + 1}})
        else:
            statuses = []
            for c in action["cancels"]:
                if self.orders.get(c["cloid"]) == "open":
                    self.orders[c["cloid"]] = "canceled"
                    statuses.append("success")
                else:
                    statuses.append({"error": "Order was never placed, already canceled, or filled."})
        return httpx.Response(
            200, json={"status": "ok", "response": {"type": action["type"], "data": {"statuses": statuses}}}
        )

    def weight_since(self, mark: int) -> int:
        return sum(w for _, _, w in self.info_log[mark:])


def build(tmp_path, budget: int):
    clock = Clock()
    world = World(clock)
    info = InfoClient(
        budget_per_minute=budget, transport=httpx.MockTransport(world.info), clock=clock, sleep=clock.sleep
    )
    idx = mk.dex_index(SNAP["perpDexs"], "xyz")
    reads = sd.InfoReads(
        info=info, account=ACCOUNT, dex="xyz", perp_dex_index=idx, phase_of=lambda c: Phase.REGULAR,
        clock=clock, dex_checked_at=None,  # as the command line builds it: the run's first order checks the dex
    )  # fmt: skip
    key_file = tmp_path / "agent.key"
    key_file.write_text(SDK_TEST_KEY)
    key_file.chmod(0o600)
    sender = sd.Sender(
        key=load_agent_key(key_file, account_address=ACCOUNT), nonces=NonceSource(clock_ms=lambda: 1_700_000_000_000),
        kill=KillSwitch(tmp_path / "STOP"), mainnet=True,
        limits=GuardLimits(max_mark_gap_bps=D(50), max_limit_gap_bps=D(100), max_exit_band_bps=D(300)),
        reads=reads, transport=httpx.MockTransport(world.exchange),
    )  # fmt: skip
    venue = sd.LiveVenue(reads=reads, sender=sender)
    plan = PegPlan(
        coin=COIN, is_buy=True, total_size=D(2), on_bracket_failure=HoldAndAlert(),
        bracket=od.Bracket(tp=od.Trigger(D(370), D(370)), sl=od.Trigger(D(340), D(339))),
    )  # fmt: skip
    engine = PeggedEntry(
        plan=plan,
        venue=venue,
        builder=None,
        cloid=od.new_cloid_factory("00000000000000dd"),
        alert=lambda m: None,
    )
    return clock, world, venue, engine


#: The measured cost of each operation in `/info` weight.
SINGLE_SHOT_ORDER = 22  # the guard's reads in Sender.send: metaAndAssetCtxs 20 + clearinghouseState 2
QUIET_STEP = (
    26  # the step's market read 20 (it feeds the status watch), the entry's status 2, position 2, book 2
)
REPRICE_STEP = (
    52  # a quiet step's 26, the old entry read back after its cancel 2, the position read again after the cancel 2
    # (a fill can show there first), the guard's 22 for the new one
)
FILL_STEP_EXTRA = 0  # bracketing a fill: a position bracket needs no guard reads (send.py), so nothing more
DEX_CHECK = 20  # perpDexs, before new exposure, at most once every send.DEX_CHECK_S seconds


def test_one_single_shot_order_costs_the_guards_reads(tmp_path):
    _, world, venue, _ = build(tmp_path, budget=600)
    market = venue.market(COIN)
    mark = len(world.info_log)
    action = od.single_shot(
        market, is_buy=True, size=D(1), limit_px=D("353.70"), tif="Gtc", builder=None,
        bracket=od.Bracket(tp=od.Trigger(D(370), D(370)), sl=od.Trigger(D(340), D(339))),
        cloid=od.new_cloid_factory("00000000000000ee"),
    )  # fmt: skip
    venue.send(action)  # the run's first order: it checks the dex itself first, once a run
    assert world.weight_since(mark) == DEX_CHECK + SINGLE_SHOT_ORDER
    assert [t for _, t, _ in world.info_log[mark:]] == ["perpDexs", "metaAndAssetCtxs", "clearinghouseState"]
    mark = len(world.info_log)
    venue.send(
        {**action, "orders": [{**o, "c": "0x" + "f" * 32} for o in action["orders"][:1]], "grouping": "na"}
    )
    assert world.weight_since(mark) == SINGLE_SHOT_ORDER  # within DEX_CHECK_S: the guard's reads only


def test_the_pegged_steps_cost_what_the_table_says(tmp_path):
    clock, world, _, e = build(tmp_path, budget=600)
    e.step()  # first step places the entry
    mark = len(world.info_log)
    e.step()
    assert world.weight_since(mark) == QUIET_STEP
    world.bid = D("353.65")
    mark = len(world.info_log)
    e.step()  # cancel the stale entry, read it back as cancelled, place the new one
    assert world.weight_since(mark) == REPRICE_STEP
    world.fill(D(1))  # a fill
    mark = len(world.info_log)
    e.step()
    assert world.weight_since(mark) == QUIET_STEP + FILL_STEP_EXTRA
    clock.t += sd.DEX_CHECK_S + 1
    world.bid = D("353.60")
    mark = len(world.info_log)
    e.step()  # a reprice more than DEX_CHECK_S after the last perpDexs read re-checks the dex first
    assert world.weight_since(mark) == REPRICE_STEP + DEX_CHECK
    assert "perpDexs" in [t for _, t, _ in world.info_log[mark:]]


def test_the_dex_check_costs_at_most_40_a_minute(tmp_path):
    """The fastest cadence: a reprice every step for ten simulated minutes; perpDexs is read at most twice a minute."""
    clock, world, _, e = build(tmp_path, budget=1200)
    for i in range(400):
        world.bid = D("353.70") - D("0.01") * (i % 7)
        clock.t += 1.5
        e.step()
        if e.end is not None:
            break
    stamps = [t for t, kind, _ in world.info_log if kind == "perpDexs"]
    assert len(stamps) >= 3 and all(b - a >= sd.DEX_CHECK_S for a, b in itertools.pairwise(stamps))
    worst = max(sum(DEX_CHECK for s in stamps if t - 60 <= s <= t) for t in stamps)
    assert worst <= 2 * DEX_CHECK


@pytest.mark.parametrize("budget", [60, 600])
def test_a_capped_client_keeps_the_pegged_loop_inside_its_budget(tmp_path, budget):
    """The fastest cadence there is: step() called back to back, the touch moving every other step (a reprice each
    time), and fills. The client sleeps rather than exceed its budget; no 60-second window ever holds more."""
    clock, world, _, e = build(tmp_path, budget=budget)
    for i in range(40):
        if i % 2:
            world.bid = D("353.70") - D("0.01") * (i % 5)
        if i in (15, 30):
            world.fill(D(1))
        if e.step() is not None:
            break
    assert e.end is End.DONE
    times = [(t, w) for t, _, w in world.info_log]
    worst = max(sum(w for t2, w in times if t - 60 <= t2 <= t) for t, _ in times)  # a closed window
    assert worst <= budget
    if budget == 60:
        # the cap is what binds: the run took simulated minutes, not milliseconds
        assert clock.t > 60 * (sum(w for _, w in times) // 60 - 1)
