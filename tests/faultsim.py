"""A simulated venue for fault injection: it keeps the true book, orders and position itself, and can give any call the
engine makes (a market, position, book or order-status read, an order or a cancel) one of a fixed set of answers.

The test never sets the position or an order's state by hand: fills come from the book (a scenario's market moves),
from a fault that fills the resting entry between two calls, and from triggers the mark crosses. What the engine
believes is never consulted; the invariants read this object's state."""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from decimal import Decimal as D
from typing import Any

from hxt import exchange as ex
from hxt.guard import GuardLimits, GuardRefused
from hxt.killswitch import KillSwitchSet, is_position_bracket
from hxt.markets import Market
from hxt.send import guard_action
from hxt.sessions import Phase
from hxt.status import StatusStop

COIN = "xyz:TSLA"
ASSET = 110005
LIMITS = GuardLimits(max_mark_gap_bps=D(50), max_limit_gap_bps=D(100), max_exit_band_bps=D(300))

#: Every answer a call can be given. A read that is lost or errs raises TransportUnknown (a read has no effect to
#: apply); "stale" answers a read with the state as it stood at the previous call, and is the plain answer to a send.
#: "hidden" answers an order-status read "no such order" for an order that is there (the venue's unknownOid while it
#: is live). "stop_dead" answers a position bracket's stop-loss "filled" while it neither rests nor reduces the
#: position (a stop the venue says fired, with the position still there). Each is the plain answer elsewhere.
FAULTS = (
    "plain",
    "lost_applied",
    "lost_dropped",
    "error",
    "fill_part",
    "fill_full",
    "stale",
    "hidden",
    "stop_dead",
)


@dataclass
class SimOrder:
    cloid: str
    action_no: int  # which POST placed it
    is_buy: bool
    px: D
    sz: D
    reduce_only: bool
    tpsl: str | None  # "tp" / "sl" for a trigger
    trigger_px: D | None
    status: str = "open"
    filled: D = D(0)

    @property
    def left(self) -> D:
        return self.sz - self.filled


@dataclass
class _State:
    pos: D = D(0)
    cost: D = D(0)
    mark: D = D("186.30")
    bid: D = D("186.25")
    ask: D = D("186.35")
    orders: dict[str, SimOrder] = field(default_factory=dict)


@dataclass
class Post:
    action: dict[str, Any]
    after_stop: bool  # sent after the market stopped (a halt): only a position bracket may be
    pos: D  # the true position when it was sent


class SimVenue:
    def __init__(self, faults: dict[int, str] | None = None) -> None:
        self.s = _State()
        self.prev = copy.deepcopy(self.s)  # the state at the start of the previous call, for a stale read
        self.faults = dict(faults or {})
        self.calls: list[tuple[int, str, str]] = []  # (index, what, fault)
        self.posts: list[Post] = []  # every action the venue received (applied or not)
        self.halted = False  # the market's status flag stops the run (a deployer's halt: the asset id stays)
        self.kill_set = False
        self.kill = _Kill(self)
        self.max_exposure = D(0)
        self.entry_cloids: set[str] = set()
        self.pos_changed_at = 0  # how many actions the venue had received when the position last changed

    # --- bookkeeping --------------------------------------------------------------------------------------------

    def _call(self, what: str) -> str:
        k = len(self.calls)
        fault = self.faults.get(k, "plain")
        self.calls.append((k, what, fault))
        snapshot = copy.deepcopy(self.s)
        stale, self.prev = self.prev, snapshot
        self._stale = stale
        if fault == "fill_part":
            self.fill_entry(half=True)
        elif fault == "fill_full":
            self.fill_entry(half=False)
        return fault

    def _exposure(self) -> D:
        """Entry exposure: what the run's entries filled plus what they still work."""
        out = D(0)
        for o in self.s.orders.values():
            if not o.reduce_only:
                out += o.filled + (o.left if o.status == "open" else D(0))
        return out

    def _note(self) -> None:
        self.max_exposure = max(self.max_exposure, self._exposure())

    def _trade(self, signed: D, px: D) -> None:
        self.pos_changed_at = len(self.posts)
        new = self.s.pos + signed
        if new == 0:
            self.s.cost = D(0)
        elif self.s.pos == 0 or (self.s.pos > 0) == (signed > 0):
            self.s.cost += signed * px
        else:
            self.s.cost = self.s.cost / self.s.pos * new
        self.s.pos = new

    # --- the market: what a scenario moves -----------------------------------------------------------------------

    def fill_entry(self, *, half: bool) -> None:
        """The newest resting entry fills half of what it has left (or all of it) between two calls."""
        live = [o for o in self.s.orders.values() if not o.reduce_only and o.status == "open"]
        if not live:
            return
        o = live[-1]
        q = o.left
        if half and q > D("0.001"):
            q = (q / 2).quantize(D("0.001"))
        o.filled += q
        self._trade(q if o.is_buy else -q, o.px)
        if o.left == 0:
            o.status = "filled"
        self._note()

    def move(self, mark: str, bid: str | None = None, ask: str | None = None) -> None:
        """The mark moves (triggers it crosses fire); the touch moves with it unless given."""
        m = D(mark)
        self.s.mark = m
        self.s.bid = D(bid) if bid else m - D("0.05")
        self.s.ask = D(ask) if ask else m + D("0.05")
        for o in self.s.orders.values():  # a resting entry the book traded through fills
            if (
                o.status == "open"
                and not o.reduce_only
                and ((o.is_buy and o.px >= self.s.ask) or (not o.is_buy and o.px <= self.s.bid))
            ):
                self._trade(o.left if o.is_buy else -o.left, o.px)
                o.filled, o.status = o.sz, "filled"
        self._note()
        self._fire()

    def _fire(self) -> None:
        for o in list(self.s.orders.values()):
            if o.status != "open" or o.tpsl is None:
                continue
            closes_long = not o.is_buy
            if o.tpsl == "sl":
                hit = self.s.mark <= o.trigger_px if closes_long else self.s.mark >= o.trigger_px
            else:
                hit = self.s.mark >= o.trigger_px if closes_long else self.s.mark <= o.trigger_px
            if hit:
                self._trigger(o)

    def _trigger(self, o: SimOrder) -> None:
        reducible = self.s.pos if not o.is_buy else -self.s.pos
        if reducible <= 0:
            o.status = "reduceOnlyCanceled"
            return
        q = min(o.sz, reducible)
        o.filled = q
        o.status = "filled"
        self._trade(-q if not o.is_buy else q, o.px)

    # --- the engine's protocol ----------------------------------------------------------------------------------

    def _src(self, fault: str) -> _State:
        if fault in ("lost_applied", "lost_dropped", "error"):
            raise ex.TransportUnknown(f"sim: read {fault}")
        return self._stale if fault == "stale" else self.s

    def market(self, coin: str) -> Market:
        fault = self._call("market")
        if self.halted:
            raise StatusStop(f"{COIN}: isDelisted changed from False to True (sim halt)")
        s = self._src(fault)
        return Market(
            dex="xyz", coin=COIN, asset=ASSET, index_in_meta=5, sz_decimals=3, max_leverage=10,
            margin_table_id=10, margin_mode="noCross", only_isolated=True, delisted=False, collateral_token=0,
            oracle_px=s.mark - D("0.05"), mark_px=s.mark, mid_px=s.mark, open_interest=D(1),
        )  # fmt: skip

    def held(self, coin: str) -> tuple[D, D | None]:
        s = self._src(self._call("held"))
        return s.pos, (abs(s.cost / s.pos) if s.pos else None)

    def touch(self, coin: str) -> tuple[D, D]:
        s = self._src(self._call("touch"))
        return s.bid, s.ask

    def asset_doubt(self) -> str | None:
        return None

    def open_cloids(self, coin: str) -> set[str | None]:
        s = self._src(self._call("openOrders"))
        return {o.cloid for o in s.orders.values() if o.status == "open"}

    def order_state(self, cloid: str) -> ex.OrderState | None:
        fault = self._call("orderStatus")
        s = self._src(fault)
        if fault == "hidden":
            return None
        o = s.orders.get(cloid)
        if o is None:
            return None
        return ex.OrderState(status=o.status, remaining_sz=o.left, orig_sz=o.sz)

    def send(self, action: dict[str, Any]) -> Any:
        fault = self._call(action["type"])
        bracket = is_position_bracket(action)
        if action["type"] == "order":  # what the real sender runs before the POST, in its order
            if self.kill_set and not bracket:
                raise KillSwitchSet("sim: the kill switch is set")
            if not bracket:
                if self.halted:
                    raise GuardRefused("the guard could not read the market: sim halt")
                guard_action(
                    action, limits=LIMITS, market=self.market_now(), phase=Phase.REGULAR, position=self.s.pos
                )
        self.posts.append(Post(copy.deepcopy(action), self.halted, self.s.pos))
        if fault == "lost_dropped":
            raise ex.TransportUnknown("sim: lost, not applied")
        if fault == "error":
            n = len(action["orders"] if action["type"] == "order" else action["cancels"])
            return _ok(action["type"], [{"error": "sim: refused, nothing done"}] * n)
        answer = self._apply(action, stop_dead=fault == "stop_dead")
        self._note()
        if fault == "lost_applied":
            raise ex.TransportUnknown("sim: lost after it was applied")
        return answer

    def market_now(self) -> Market:
        s = self.s
        return Market(
            dex="xyz", coin=COIN, asset=ASSET, index_in_meta=5, sz_decimals=3, max_leverage=10,
            margin_table_id=10, margin_mode="noCross", only_isolated=True, delisted=False, collateral_token=0,
            oracle_px=s.mark - D("0.05"), mark_px=s.mark, mid_px=s.mark, open_interest=D(1),
        )  # fmt: skip

    def _apply(self, action: dict[str, Any], *, stop_dead: bool = False) -> Any:
        if action["type"] == "cancelByCloid":
            out: list[Any] = []
            for c in action["cancels"]:
                o = self.s.orders.get(c["cloid"])
                if o is not None and o.status == "open":
                    o.status = "canceled"
                    out.append("success")
                else:
                    out.append({"error": "Order was never placed, already canceled, or filled."})
            return _ok("cancel", out)
        no = len(self.posts)
        out = []
        for w in action["orders"]:
            trig = w["t"].get("trigger")
            o = SimOrder(
                cloid=w["c"], action_no=no, is_buy=w["b"], px=D(w["p"]), sz=D(w["s"]), reduce_only=w["r"],
                tpsl=trig["tpsl"] if trig else None, trigger_px=D(trig["triggerPx"]) if trig else None,
            )  # fmt: skip
            tif = w["t"].get("limit", {}).get("tif")
            if trig is not None:
                self.s.orders[o.cloid] = o
                if stop_dead and o.tpsl == "sl":  # answered filled; nothing rests, nothing traded
                    o.status = "filled"
                    out.append({"filled": {"totalSz": str(o.sz), "avgPx": str(o.px), "oid": no}})
                    continue
                self._fire()
                if o.status == "filled":
                    out.append({"filled": {"totalSz": str(o.filled), "avgPx": str(o.px), "oid": no}})
                else:
                    out.append({"resting": {"oid": no}})
                continue
            if tif == "Ioc":
                reducible = abs(self.s.pos)
                px = self.s.ask if o.is_buy else self.s.bid
                ok_px = (o.is_buy and px <= o.px) or (not o.is_buy and px >= o.px)
                if (o.reduce_only and reducible == 0) or not ok_px:
                    out.append({"error": "Order could not immediately match"})
                    continue
                q = min(o.sz, reducible) if o.reduce_only else o.sz
                self._trade(q if o.is_buy else -q, px)
                out.append({"filled": {"totalSz": str(q), "avgPx": str(px), "oid": no}})
                continue
            if (o.is_buy and o.px >= self.s.ask) or (not o.is_buy and o.px <= self.s.bid):
                out.append({"error": "Post only order would have immediately matched"})
                continue
            self.s.orders[o.cloid] = o
            self.entry_cloids.add(o.cloid)
            out.append({"resting": {"oid": no}})
        return _ok("order", out)

    # --- what the invariants read ---------------------------------------------------------------------------------

    def live(self) -> list[SimOrder]:
        return [o for o in self.s.orders.values() if o.status == "open"]

    def live_bracket_posts(self) -> set[int]:
        return {o.action_no for o in self.live() if o.tpsl is not None}

    def fired(self) -> bool:
        """A take-profit or a stop truly traded (it reduced the position)."""
        return any(
            o.tpsl is not None and o.status == "filled" and o.filled > 0 for o in self.s.orders.values()
        )

    def bracket_tried_since_the_position_changed(self) -> bool:
        return any(is_position_bracket(p.action) for p in self.posts[self.pos_changed_at :])

    def blind_at_end(self) -> bool:
        """The engine's last position read was lost or refused: it cannot know what is held."""
        held = [f for _, what, f in self.calls if what == "held"]
        return bool(held) and held[-1] in ("lost_applied", "lost_dropped", "error")

    def stop_covers(self) -> bool:
        """A live stop-loss covers the whole position (or there is nothing to cover)."""
        if self.s.pos == 0:
            return True
        need = abs(self.s.pos)
        return any(o.tpsl == "sl" and o.status == "open" and o.sz >= need for o in self.s.orders.values())


class _Kill:
    def __init__(self, v: SimVenue) -> None:
        self.v = v

    def is_set(self) -> bool:
        return self.v.kill_set


def _ok(kind: str, statuses: list[Any]) -> dict[str, Any]:
    return {"status": "ok", "response": {"type": kind, "data": {"statuses": statuses}}}
