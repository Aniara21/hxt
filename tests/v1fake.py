"""A fake venue for v1's commands (README, "Every position under a live stop"), with the venue's rules
that v1 depends on and a true state the invariants are checked against.

The rules it keeps:
- a `normalTpsl` group's children are untriggered until the parent fully fills, and are cancelled with a parent
  cancelled while partly filled; the children are listed at the top level, sized to the parent, which is the worst case
  for a parser;
- an IOC that fills in part is not such a cancel: it ends `filled`, its `sz` the part that did not fill, and its children
  go live at the parent's size (86 of 86 such entries of other accounts, read 2026-12-24);
- a stop already through the mark is refused (`BadTriggerPx`), and in a group only that leg is refused;
- a lost answer that lands later, but never after its expiry;
- a fill between two reads;
- a prior position on either side, a stop-limit that has triggered and rests as a limit, a position stop with a small
  explicit size.

Every call is numbered from 1; `faults` maps a call number to what goes wrong at it:
- on a read: "error" (TransportUnknown);
- on any call: "fill" or "fill_part" (a resting entry fills, in full or by half, before the call is answered);
- on a send: "lost_applied", "lost_dropped", "lost_late" (applied four calls later, after one read of the book, if
  its expiry has not passed; or after the command exits, by `after_exit`), "refused" (the whole action refused),
  "garbled" (applied, answered `ok` with a body of unknown shape), "garbled_late" (the same answer, applied four calls
  later as "lost_late"), "waiting_late" (every status "waitingForFill", applied four calls later), "nonobject_late"
  (an HTTP 200 body that is not an object, applied four calls later), "key_refused" (the sender refuses before it
  draws a nonce: nothing is posted), "interrupt" (applied, then Ctrl-C before the answer is read),
  "interrupt_before" (Ctrl-C before the nonce is drawn: nothing is posted), "interrupt_unposted" (the nonce is drawn,
  then Ctrl-C before the POST: nothing reaches the venue, but the send's expiry is set), "ok_late" (answered `ok` with every
  status `resting`, a definite answer, but applied four calls later, if its expiry has not passed), "tp_refused_late"
  (a group's first leg refused at once, the rest answered resting and applied four calls later);
- on a read: "interrupt_read" (Ctrl-C during the read).

The venue can also answer in ways it is trusted not to (T1 to T12 in v1.py): an entry listed
without its client id or under another one, a listing that drops the entry's row once or every time, and an
`orderStatus` that answers unknownOid for an order that rests.

The scenario can also make a cancelled parent's children linger in the listing, untriggered (the fourth round's
finding 1); put the nonce ahead of the clock, which moves every expiry; set the kill switch or press Ctrl-C at a given
poll.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from hxt import exchange as ex
from hxt.keys import KeyRefused
from hxt.markets import Market

D = Decimal
COIN = "xyz:TSLA"
ASSET = 110000
CALL_MS = 50
T0 = 1_766_000_000_000
ZERO, ONE, MARK = D(0), D(1), D(350)

READS = ("market", "held", "open_orders", "order_state", "venue_time_ms")


def market(mark: Decimal) -> Market:
    return Market(
        dex="xyz", coin=COIN, asset=ASSET, index_in_meta=0, sz_decimals=3, max_leverage=10, margin_table_id=0,
        margin_mode=None, only_isolated=False, delisted=False, collateral_token=0, oracle_px=mark, mark_px=mark,
        mid_px=mark, open_interest=D(1000),
    )  # fmt: skip


@dataclass
class FOrder:
    oid: int
    cloid: str | None
    is_buy: bool
    sz: Decimal  # remaining
    orig_sz: Decimal
    reduce_only: bool
    kind: str  # "limit", "sl" or "tp"
    px: Decimal
    tif: str | None = None
    trigger_px: Decimal | None = None
    is_market: bool = True
    position_tpsl: bool = False
    parent: int | None = None  # the parent's oid, for a group's child
    status: str = (
        "open"  # open, waiting (an untriggered child), triggered (a stop-limit resting), filled, canceled
    )
    filled: Decimal = ZERO

    @property
    def whole(self) -> bool:
        """A TP/SL sent with size zero: of the whole position, whatever that becomes. The only kind the venue lists
        with `isPositionTpsl` true; one sent with a size is fixed and listed as a plain stop (other accounts' orders, read 2026-12-22)."""
        return self.kind != "limit" and self.orig_sz == 0

    @property
    def live(self) -> bool:
        return self.status in ("open", "waiting", "triggered")


@dataclass
class Scenario:
    name: str
    mark: Decimal = MARK
    prior: Decimal = ZERO  # a position held before the command, signed
    prior_stop: Decimal | None = None  # a live stop of this size on the prior position; zero: of the whole
    prior_triggered_stop: bool = False  # a stop-limit on the prior position that has triggered and rests
    ioc_fill: Decimal = ONE  # the fraction an IOC entry fills at once
    rest_fill_at: dict[int, Decimal] = field(
        default_factory=dict
    )  # poll number -> fraction of a resting entry
    clock_skew_ms: int = 0  # the venue's clock minus the local one
    children_linger: bool = False  # a cancelled parent's untriggered children stay listed, never live
    ioc_part_canceled: bool = (
        False  # a part-filled IOC ends `canceled` and takes its children with it (never seen)
    )
    ioc_rests: bool = (
        False  # an IOC's unfilled remainder rests: the venue's own rule forbids it, v1 must not trust it
    )
    nonce_ahead_ms: int = 0  # the nonce source runs ahead of the clock: every expiry moves with it
    kill_at_poll: int | None = None  # the kill switch is set from this poll on
    interrupt_at_sleep: int | None = None  # Ctrl-C arrives during this sleep (counting every sleep)
    listing_no_cloid: bool = False  # the listing shows an entry without its client id
    drop_entry_at_poll: int | None = (
        None  # the first listing read after this many sleeps omits the entry's row
    )
    drop_entry_always: bool = False  # every listing omits every order that is not reduce-only (T1 false)
    listing_wrong_cloid: bool = False  # the listing shows an entry under another client id (T2 false)
    status_unknown: bool = False  # `orderStatus` answers unknownOid for every client id (T1 and T8 false)
    answer_filled_full: bool = False  # a part-filled entry is answered filled at its full size (T3 false)
    answer_rejected: bool = False  # an entry that was applied is answered with a per-order error (T3 false)
    status_as: str | None = None  # `orderStatus` names a live order by this status, not "open" (T8 false)


class FakeV1:
    def __init__(self, sc: Scenario, faults: dict[int, str] | None = None) -> None:
        self.sc = sc
        self.faults = dict(faults or {})
        self.n = 0
        self.now = T0
        self.pos = sc.prior
        self.entry_px: Decimal | None = sc.mark if sc.prior else None
        self.orders: dict[int, FOrder] = {}
        self._oid = 1000
        self.sent: list[dict[str, Any]] = []  # every action that reached the venue (applied or not)
        self.attempts: list[dict[str, Any]] = []  # every action the command tried to send, refused or not
        self.read_errors = 0  # reads that failed
        self.unsent: list[
            dict[str, Any]
        ] = []  # interrupted before the nonce: tried by the command, never posted
        self.unposted: list[dict[str, Any]] = []  # a nonce drawn, then Ctrl-C before the POST: never posted
        self._dropped = False
        self.applied: list[dict[str, Any]] = []
        self.expiries: list[int] = []
        self.expires_in: list[int] = []
        self.sleeps = 0
        self.pending: list[tuple[int, dict[str, Any], int]] = []  # (apply at call, action, expiry)
        self.send_calls: set[int] = set()  # the call numbers that were sends; every other call was a read
        self.bare_sleeps: list[tuple[int, int]] = []  # (call before it, ms) of each sleep that began bare
        self.added = D(0)  # size added by entries in this run, unsigned
        self.polls = 0
        self.killed = False
        self.bare_since: int | None = None
        self.max_bare_ms = 0
        if sc.prior and sc.prior_stop is not None:
            self._new(is_buy=sc.prior < 0, sz=sc.prior_stop, reduce_only=True, kind="sl", px=sc.mark,
                      trigger_px=sc.mark * (D("0.9") if sc.prior > 0 else D("1.1")), position_tpsl=True, cloid=None)  # fmt: skip
        if sc.prior and sc.prior_triggered_stop:
            o = self._new(is_buy=sc.prior < 0, sz=abs(sc.prior), reduce_only=True, kind="sl", px=sc.mark * D("0.8"),
                          trigger_px=sc.mark * D("0.9"), is_market=False, cloid=None)  # fmt: skip
            o.status = "triggered"

    # --- the venue's state ----------------------------------------------------------------------------------------

    def _new(self, **kw: Any) -> FOrder:
        self._oid += 1
        o = FOrder(oid=self._oid, orig_sz=kw["sz"], **kw)
        self.orders[o.oid] = o
        return o

    def covered(self) -> bool:
        """The true state: a live stop on the closing side, at least the position. An entry's own legs do not count, as
        they do not for hxt: a run that ends 0 on them alone is a failure."""
        if self.pos == 0:
            return True
        return any(
            o.status == "open" and o.kind == "sl" and o.reduce_only and o.parent is None and o.is_buy == (self.pos < 0)
            and (o.sz >= abs(self.pos) or o.whole)
            for o in self.orders.values()
        )  # fmt: skip

    def _fill(self, o: FOrder, frac: Decimal) -> None:
        q = min(o.sz, (o.orig_sz * frac).quantize(D("0.001")))
        if o.reduce_only:
            q = min(q, abs(self.pos)) if o.is_buy == (self.pos < 0) else ZERO
        if q <= 0:
            return
        o.sz -= q
        o.filled += q
        signed = q if o.is_buy else -q
        if not o.reduce_only:
            self.added += q
        self.pos += signed
        self.entry_px = self.entry_px or o.px
        if o.reduce_only and self.pos == 0:  # closed: the venue cancels its stops (testnet, 2026-12-22)
            for c in self.orders.values():
                if c.reduce_only and c.live and c is not o:
                    c.status = "canceled"
            o.status = "filled"  # one larger than the position does not rest on after it
        if o.sz == 0:
            o.status = "filled"
            for c in self.orders.values():  # the parent filled in full: its children go live
                if c.parent == o.oid and c.status == "waiting":
                    c.status = "open"

    def _cancel(self, o: FOrder) -> None:
        o.status = "canceled"
        if self.sc.children_linger:  # still listed, untriggered, and never live: they protect nothing
            return
        for c in self.orders.values():  # a cancelled parent takes its untriggered children with it
            if c.parent == o.oid and c.status == "waiting":
                c.status = "canceled"

    def _entries(self) -> list[FOrder]:
        return [
            o for o in self.orders.values() if o.status == "open" and not o.reduce_only and o.kind == "limit"
        ]

    def _tick(self) -> str | None:
        self.n += 1
        self.now += CALL_MS
        for at, action, expiry in list(self.pending):
            if self.n >= at:
                self.pending.remove((at, action, expiry))
                if self.now <= expiry:
                    self._apply(action)
        f = self.faults.get(self.n)
        if f in ("fill", "fill_part"):
            for o in self._entries():
                self._fill(o, D(1) if f == "fill" else D("0.5"))
        self._watch_bare()
        return f

    def _watch_bare(self) -> None:
        if self.covered():
            if (
                self.bare_since is not None
            ):  # bare until now: a sleep that ends in cover counts whole (18th read)
                self.max_bare_ms = max(self.max_bare_ms, self.now - self.bare_since)
            self.bare_since = None
            return
        if self.bare_since is None:
            self.bare_since = self.now
        else:
            self.max_bare_ms = max(self.max_bare_ms, self.now - self.bare_since)

    def _read(self) -> None:
        f = self._tick()
        if f == "error":
            self.read_errors += 1
            raise ex.TransportUnknown(f"fake: read {self.n} lost")
        if f == "interrupt_read":
            self.read_errors += 1  # a read that did not complete: the sweep's posted-nothing case counts it
            raise KeyboardInterrupt

    def after_exit(self) -> None:
        """Time goes on after the command returns: what was lost and has not expired lands now."""
        for _, action, expiry in list(self.pending):
            self.pending.clear()
            if self.now <= expiry:
                self._apply(action)

    # --- reads ----------------------------------------------------------------------------------------------------

    def market(self, coin: str) -> Market:
        self._read()
        return market(self.sc.mark)

    def held(self, coin: str) -> tuple[Decimal, Decimal | None]:
        self._read()
        return self.pos, (self.entry_px if self.pos else None)

    def open_orders(self, coin: str) -> list[dict[str, Any]]:
        """`frontendOpenOrders` as the venue answers it."""
        self._read()
        out = []
        drop = (
            not self._dropped
            and self.sc.drop_entry_at_poll is not None
            and self.polls >= self.sc.drop_entry_at_poll
        )
        self._dropped = self._dropped or drop
        for o in self.orders.values():
            if not o.live or ((drop or self.sc.drop_entry_always) and not o.reduce_only):
                continue
            trig = o.kind in ("sl", "tp") and o.status != "triggered"
            otype = (
                "Limit" if not trig
                else ("Stop" if o.kind == "sl" else "Take Profit") + (" Market" if o.is_market else " Limit")
            )  # fmt: skip
            row = {
                "coin": coin, "isPositionTpsl": o.whole, "isTrigger": trig, "limitPx": str(o.px),
                "oid": o.oid, "orderType": otype, "origSz": str(o.orig_sz), "reduceOnly": o.reduce_only,
                "side": "B" if o.is_buy else "A", "sz": str(o.sz), "timestamp": self.now,
                "triggerCondition": "N/A", "triggerPx": str(o.trigger_px or 0),
            }  # fmt: skip
            row["children"] = [
                {"oid": c.oid} for c in self.orders.values() if c.parent == o.oid and c.status == "waiting"
            ]
            if o.cloid is not None and not (self.sc.listing_no_cloid and not o.reduce_only):
                row["cloid"] = (
                    "0x" + "f" * 32 if self.sc.listing_wrong_cloid and not o.reduce_only else o.cloid
                )
            out.append(row)
        return out

    def order_state(self, cloid: str) -> ex.OrderState | None:
        self._read()
        if self.sc.status_unknown:
            return None
        for o in self.orders.values():
            if o.cloid == cloid:
                status = {"waiting": "open"}.get(o.status, o.status)
                if self.sc.status_as and status == "open":
                    status = self.sc.status_as
                return ex.OrderState(status=status, remaining_sz=o.sz, orig_sz=o.orig_sz)
        return None

    def venue_time_ms(self, coin: str) -> int:
        self._read()
        return self.now + self.sc.clock_skew_ms

    # --- the local side -------------------------------------------------------------------------------------------

    def now_ms(self) -> int:
        return self.now

    def sleep(self, s: float) -> None:
        self.sleeps += 1
        bare = not self.covered()
        if self.sleeps == self.sc.interrupt_at_sleep:
            self.now += int(s * 500)  # half the sleep passes, then Ctrl-C
            if bare:
                self.bare_sleeps.append((self.n, int(s * 500)))
            raise KeyboardInterrupt
        self.now += int(s * 1000)
        if bare:
            self.bare_sleeps.append((self.n, int(s * 1000)))
        self.polls += 1
        frac = self.sc.rest_fill_at.get(self.polls)
        if frac is not None:
            for o in self._entries():
                self._fill(o, frac)
        self._watch_bare()

    def kill_set(self) -> bool:
        return self.killed or (self.sc.kill_at_poll is not None and self.polls >= self.sc.kill_at_poll)

    def last_expires_after(self) -> int:
        return self.expiries[-1] if self.expiries else 0

    # --- sends ----------------------------------------------------------------------------------------------------

    def send(self, action: dict[str, Any], expires_in_ms: int) -> Any:
        """The nonce is drawn here, as the sender draws it: the expiry is the nonce plus `expires_in_ms`."""
        f = self._tick()
        self.send_calls.add(self.n)
        self.attempts.append(action)
        if f == "key_refused":
            raise KeyRefused("fake: the key is refused before any nonce")
        if f == "interrupt_before":
            self.unsent.append(action)
            raise KeyboardInterrupt
        if f == "interrupt_unposted":
            self.expiries.append(self.now + self.sc.nonce_ahead_ms + expires_in_ms)
            self.unposted.append(action)
            raise KeyboardInterrupt
        self.sent.append(action)
        self.expires_in.append(expires_in_ms)
        expires_after = self.now + self.sc.nonce_ahead_ms + expires_in_ms
        self.expiries.append(expires_after)
        if f == "refused":
            return {"status": "err", "response": "fake: refused"}
        if f == "lost_dropped":
            raise ex.TransportUnknown("fake: lost, never applied")
        if f == "lost_late":
            self.pending.append((self.n + 4, action, expires_after))  # after one read of the book
            raise ex.TransportUnknown("fake: lost, lands later")
        if f == "garbled_late":
            self.pending.append((self.n + 4, action, expires_after))
            return {"status": "ok", "response": "fake: a body of unknown shape"}
        if f == "garbled":
            self._apply(action)
            return {"status": "ok", "response": "fake: a body of unknown shape"}
        if f == "waiting_late":
            self.pending.append((self.n + 4, action, expires_after))
            n = len(action.get("orders", action.get("cancels", [])))
            return {
                "status": "ok",
                "response": {"type": "order", "data": {"statuses": ["waitingForFill"] * n}},
            }
        if f == "ok_late":
            self.pending.append((self.n + 4, action, expires_after))
            n = len(action.get("orders", action.get("cancels", [])))
            if action["type"] == "cancelByCloid":
                return {"status": "ok", "response": {"type": "cancel", "data": {"statuses": ["success"] * n}}}
            return {
                "status": "ok",
                "response": {"type": "order", "data": {"statuses": [{"resting": {"oid": 9_999}}] * n}},
            }
        if f == "tp_refused_late" and action["type"] == "order" and len(action["orders"]) > 1:
            # the first leg refused at once, the rest answered resting and applied later
            late = {**action, "orders": action["orders"][1:]}
            self.pending.append((self.n + 4, late, expires_after))
            rest = [{"resting": {"oid": 9_999}}] * (len(action["orders"]) - 1)
            statuses = [{"error": "Invalid TP/SL price. asset=110000"}, *rest]
            return {"status": "ok", "response": {"type": "order", "data": {"statuses": statuses}}}
        if f == "nonobject_late":
            self.pending.append((self.n + 4, action, expires_after))
            return []
        if f == "interrupt":
            self._apply(action)
            raise KeyboardInterrupt
        if (
            f == "err_applied"
        ):  # T7 false: applied, answered err (a test fault, not in the sweep: T7 is on the list)
            self._apply(action)
            return {"status": "err", "response": "fake: T7 false, applied"}
        answer = self._apply(action)
        if f == "lost_applied":
            raise ex.TransportUnknown("fake: lost, applied")
        return answer

    def _apply(self, action: dict[str, Any]) -> Any:
        self.applied.append(action)
        if action["type"] == "cancelByCloid":
            out = []
            for c in action["cancels"]:
                hit = [o for o in self.orders.values() if o.cloid == c["cloid"] and o.live]
                if hit:
                    self._cancel(hit[0])
                    out.append("success")
                else:
                    out.append({"error": "Order was never placed, already canceled, or filled."})
            self._watch_bare()
            return {"status": "ok", "response": {"type": "cancel", "data": {"statuses": out}}}
        assert action["type"] == "order", action
        grouping = action["grouping"]
        statuses: list[Any] = []
        parent: FOrder | None = None
        for w in action["orders"]:
            is_buy, px, sz = w["b"], D(w["p"]), D(w["s"])
            if "trigger" in w["t"]:
                t = w["t"]["trigger"]
                kind, trig = t["tpsl"], D(t["triggerPx"])
                long = not is_buy
                through = (trig >= self.sc.mark) if (kind == "sl") == long else (trig <= self.sc.mark)
                if through:
                    statuses.append({"error": "Invalid TP/SL price. asset=110000"})
                    continue
                o = self._new(is_buy=is_buy, sz=sz, reduce_only=True, kind=kind, px=px, trigger_px=trig,
                              is_market=t["isMarket"], position_tpsl=grouping == "positionTpsl", cloid=w.get("c"),
                              parent=parent.oid if parent and grouping == "normalTpsl" else None)  # fmt: skip
                if o.parent is not None and parent is not None and parent.status != "filled":
                    lingers = parent.status == "canceled" and not self.sc.children_linger
                    o.status = "canceled" if lingers else "waiting"
                statuses.append({"resting": {"oid": o.oid}} if o.status == "open" else "waitingForFill")
                continue
            tif = w["t"]["limit"]["tif"]
            o = self._new(
                is_buy=is_buy, sz=sz, reduce_only=w["r"], kind="limit", px=px, tif=tif, cloid=w.get("c")
            )
            parent = o
            if tif == "Ioc":
                self._fill(o, self.sc.ioc_fill)
                if o.sz > 0 and not self.sc.ioc_rests:
                    if o.filled and not self.sc.ioc_part_canceled:
                        o.status = "filled"
                    else:
                        self._cancel(o)
            if self.sc.answer_rejected and not o.reduce_only:
                statuses.append({"error": "Order could not immediately match against any resting orders."})
            elif self.sc.answer_filled_full and o.filled:
                statuses.append({"filled": {"totalSz": str(o.orig_sz), "avgPx": str(o.px), "oid": o.oid}})
            elif o.filled and o.status == "filled":
                statuses.append({"filled": {"totalSz": str(o.filled), "avgPx": str(o.px), "oid": o.oid}})
            elif o.status == "open":
                statuses.append({"resting": {"oid": o.oid}})
            elif o.filled:
                statuses.append({"filled": {"totalSz": str(o.filled), "avgPx": str(o.px), "oid": o.oid}})
            elif o.status == "canceled":
                statuses.append({"error": "Order could not immediately match against any resting orders."})
            else:
                statuses.append({"resting": {"oid": o.oid}})
        self._watch_bare()
        return {"status": "ok", "response": {"type": "order", "data": {"statuses": statuses}}}
