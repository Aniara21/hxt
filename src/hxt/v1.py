"""v1: stateless commands that read the venue before and after their one send.

The design is README's "Every position under a live stop":
- no command keeps a model of the venue across sends;
- each step reads the position and the open orders, decides from what it read, sends at most one action, reads
  back, and reports what the venue holds;
- the watch is a loop of such steps.

Exit codes: 0 every position covered and nothing can still land; 2 refused; 5 UNPROTECTED (a position has no live
whole-position stop); 6 UNKNOWN; 7 COVERED_WOUND_DOWN (`--watch` only: a protect step did not end covered, so the
watch could not run, and the command wound down with a stop still resting on the whole position; the rest of the
order was cancelled, so the end differs from the request and wants a look, though the position is protected). The
final read decides 5 vs 7: the same wind-down ends 5 if it leaves the position bare, 7 if a stop rests. `close` ends 0
only flat: what it could not close ends 7 under a stop and 5 without one, or 2 when the venue took none of it.

What v1 trusts the venue for (the comments and tests name these):
- T1: one `frontendOpenOrders` answer lists every open order on the coin;
- T2: an order sent with a client id is listed with it;
- T3: an order answered `resting` or `filled` shows in the next read after its expiry;
- T4: a TP/SL sent with size zero is of the whole position, whatever that becomes: it is listed with `isPositionTpsl`
  true and `sz` and `origSz` zero. One sent with a size is listed with `isPositionTpsl` false. A zero-size leg of an
  entry that still rests looks like the first, and is named in the entry's `children`; when that entry is cancelled, its
  legs go with it. hxt's own legs carry a size and never look like cover (other accounts' orders, read 2026-12-22);
- T5: a stop's `orderType` is "Stop Market" or "Stop Limit";
- T6: no action is applied after its `expiresAfter`;
- T7: an answer whose `status` is not `ok` applied nothing;
- T8: `orderStatus` names a resting order "open", and answers unknownOid only when no such order exists. An order that
  filled in part and ended at once, as an IOC does, is "filled" with the rest as its `sz` (other accounts' orders, read
  2026-12-24): that is believed only when the entry's own answer in this run gives the same fill;
- T9: two equal position reads around the listing bound a consistent book;
- T10: `l2Book`'s `time` is the venue's clock;
- T11: a cancel answered `success` is applied by the next read after its expiry;
- T12: a position's size is on the market's size grid.
"""

from __future__ import annotations

import json
import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any, Protocol

from hxt import exchange as ex
from hxt import markets as mk
from hxt import orders as od
from hxt.guard import GuardRefused
from hxt.info import InfoStop
from hxt.keys import KeyRefused
from hxt.killswitch import KillSwitchSet
from hxt.nonce import NonceRefused
from hxt.status import StatusStop
from hxt.wire import SignRefused

OK, REFUSED, UNPROTECTED, UNKNOWN, COVERED_WOUND_DOWN = 0, 2, 5, 6, 7
EXPIRES_MS = 10_000  # every action carries its nonce + this as expiresAfter
SKEW_MS = 2_000  # the local clock may differ from the venue's by at most this, or nothing is sent
OWED_READS = (
    5  # while a wind-down still owes a stop, the end reads the book this many more times before it gives up
)
OWED_READ_GAP_S = 2.0
ALERT_UNSIZED = (
    "ALERT: a fill may be bare; no read sized a stop for what is held now: run hxt status, then hxt protect"
)
ALERT_RESENT = (  # the resend's bound: OWED_READS sends after the first, every one lost or cut
    "ALERT: a stop or cancel was sent again and never reached the venue: run hxt status, then hxt protect or hxt cancel"
)
BOOK_TRIES = 3  # a read of the book whose two position reads disagree this many times is UNKNOWN
POLL_WEIGHT = 26  # one read of the book (24) and the entry's orderStatus (2)
MAX_EVERY_S = 5
BUDGET_SHARE = Decimal("0.6")
STOP_TYPES = ("Stop Market", "Stop Limit")
RULE = (
    "a resting entry needs --watch: the venue's TP/SL page says a partly filled parent's TP/SL \"enter an "
    'untriggered state" and are cancelled with the parent, so a resting entry left alone can hold a fill without a '
    "stop"
)
ALERT = "ALERT position held, stop refused by the venue: close it or set a stop by hand"
ALERT_NOT_SENT = (
    "ALERT position held, its stop was never sent: close it or set a stop by hand (or fix the cause above and run "
    "hxt protect)"
)
REFUSALS = (GuardRefused, KillSwitchSet, KeyRefused, NonceRefused, SignRefused, od.PlanRefused)
READ_ERRORS = (ex.TransportUnknown, InfoStop, StatusStop, mk.VenueChanged)


class Unknown(Exception):
    """What the venue holds is not established."""


class _Refused(Exception):
    pass


class _Unsent(KeyboardInterrupt):
    """Ctrl-C before the sender drew a nonce: nothing was signed or posted, so nothing is waited out."""


@dataclass(frozen=True)
class Watch:
    every_s: float
    max_minutes: float


def watch_every(budget_per_minute: int) -> int:
    """The shortest poll interval the tool's own budget carries with its polls at no more than 60 % of it."""
    need = POLL_WEIGHT * 60 / (BUDGET_SHARE * budget_per_minute)
    every = max(1, math.ceil(need))
    if every > MAX_EVERY_S:
        least = math.ceil(POLL_WEIGHT * 60 / (BUDGET_SHARE * MAX_EVERY_S))
        raise od.PlanRefused(
            f"--watch polls every {MAX_EVERY_S} s at most, which needs [info] budget_per_minute of at least {least}"
        )
    return every


# --- the book --------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class OpenOrder:
    oid: int
    cloid: str | None
    is_buy: bool
    sz: Decimal
    reduce_only: bool
    is_trigger: bool
    order_type: str
    is_position_tpsl: bool
    orig_sz: Decimal | None = None  # None: not listed, or not a number
    dormant: bool = (
        False  # a leg waiting on an entry that still rests, or a trigger that has fired: protects nothing
    )

    @property
    def whole_position(self) -> bool:
        """A TP/SL of the entire position: the venue lists it at size zero and it follows the position's size. A zero
        whose original size is not zero is an order with nothing left, not this."""
        return self.is_position_tpsl and self.sz == 0 and self.orig_sz == 0

    def line(self) -> str:
        kind = "position TP/SL " if self.is_position_tpsl else ""
        ro = ", reduce-only" if self.reduce_only else ""
        return (
            f"{kind}{self.order_type} {'buy' if self.is_buy else 'sell'} "
            f"{'the whole position' if self.whole_position else self.sz}{ro}, oid {self.oid}, "
            f"{'client id ' + self.cloid if self.cloid else 'no client id'}"
        )


def _field(o: Mapping[str, Any], key: str, kind: type) -> Any:
    v = o.get(key)
    if type(v) is not kind:
        raise ex.TransportUnknown(f"frontendOpenOrders: {key} is not a {kind.__name__}: {str(o)[:120]}")
    return v


def _waiting_legs(answer: Any) -> set[int]:
    """The oids listed as `children` of another order: the legs of an entry that has not filled."""
    legs = set()
    for o in answer if isinstance(answer, list) else ():
        children = o.get("children") if isinstance(o, Mapping) else None
        if children is None:
            continue
        if not isinstance(children, list) or not all(isinstance(c, Mapping) for c in children):
            raise ex.TransportUnknown(f"frontendOpenOrders: children {children!r}")
        legs |= {_field(c, "oid", int) for c in children}
    return legs


def parse_open_orders(answer: Any, coin: str) -> list[OpenOrder]:
    """`frontendOpenOrders` (with `dex`) → the open orders on `coin`. An unexpected shape is unknown, never cover."""
    if not isinstance(answer, list):
        raise ex.TransportUnknown(f"frontendOpenOrders: not a list: {str(answer)[:100]}")
    legs = _waiting_legs(answer)
    out = []
    for o in answer:
        if not isinstance(o, Mapping) or not isinstance(o.get("coin"), str):
            raise ex.TransportUnknown(f"frontendOpenOrders: an order without a coin: {str(o)[:100]}")
        if o["coin"] != coin:
            continue
        side = o.get("side")
        if side not in ("A", "B"):
            raise ex.TransportUnknown(f"frontendOpenOrders: side {side!r}")
        try:
            sz = Decimal(_field(o, "sz", str))
        except InvalidOperation:
            sz = Decimal("NaN")
        if not sz.is_finite() or sz < 0:
            raise ex.TransportUnknown(f"frontendOpenOrders: sz {o.get('sz')!r}")
        try:
            orig = Decimal(o["origSz"]) if isinstance(o.get("origSz"), str) else None
        except InvalidOperation:
            orig = None
        if orig is not None and not orig.is_finite():
            orig = None
        cloid = o.get("cloid")
        if cloid is not None and not isinstance(cloid, str):
            raise ex.TransportUnknown(f"frontendOpenOrders: cloid {cloid!r}")
        out.append(
            OpenOrder(
                oid=_field(o, "oid", int), cloid=cloid, is_buy=side == "B", sz=sz,
                reduce_only=_field(o, "reduceOnly", bool), is_trigger=_field(o, "isTrigger", bool),
                order_type=_field(o, "orderType", str), is_position_tpsl=_field(o, "isPositionTpsl", bool),
                orig_sz=orig, dormant=o["oid"] in legs or str(o.get("triggerCondition")).lower() == "triggered",
            )
        )  # fmt: skip
    return out


@dataclass(frozen=True)
class Book:
    position: Decimal
    entry_px: Decimal | None
    orders: tuple[OpenOrder, ...]

    @property
    def cover(self) -> OpenOrder | None:
        """A stop-loss of the whole position on the closing side, reduce-only and live. A stop with a size is never
        cover: it does not follow the position, and the listing cannot tell a live one from an order's own leg, which
        stays untriggered while its parent rests and may stay listed after the parent has gone."""
        if self.position == 0:
            return None
        for o in self.orders:
            if (
                o.is_trigger and o.order_type in STOP_TYPES and o.reduce_only and o.is_buy == (self.position < 0)
                and o.whole_position and not o.dormant
            ):  # fmt: skip
                return o
        return None

    @property
    def covered(self) -> bool:
        return self.position == 0 or self.cover is not None

    @property
    def fixed_stops(self) -> list[OpenOrder]:
        """Live closing stops with a size of their own: shown when nothing covers the position, never counted."""
        return [
            o for o in self.orders
            if o.is_trigger and o.order_type in STOP_TYPES and o.reduce_only and o.is_buy == (self.position < 0)
            and o.sz > 0 and not o.dormant
        ]  # fmt: skip

    def cloids(self) -> set[str | None]:
        return {o.cloid for o in self.orders}

    def lines(self) -> list[str]:
        held = "nothing held" if not self.position else f"position {self.position} (entry {self.entry_px})"
        out = [held, *(f"  open: {o.line()}" for o in self.orders)]
        if self.position:
            c = self.cover
            out.append(
                f"  covered by oid {c.oid}"
                if c
                else f"UNPROTECTED: position {self.position} has no live stop of the whole position"
            )
            if c is None:
                out += [
                    f"  not counted: the stop of a fixed size {o.sz}, oid {o.oid}: it does not follow the position"
                    for o in self.fixed_stops
                ]
        return out


class Venue(Protocol):
    def market(self, coin: str) -> mk.Market: ...
    def held(self, coin: str) -> tuple[Decimal, Decimal | None]: ...
    def open_orders(self, coin: str) -> Any: ...
    def order_state(self, cloid: str) -> ex.OrderState | None: ...
    def venue_time_ms(self, coin: str) -> int: ...
    def now_ms(self) -> int: ...
    def sleep(self, s: float) -> None: ...
    def kill_set(self) -> bool: ...
    def send(self, action: dict[str, Any], expires_in_ms: int) -> Any: ...
    def last_expires_after(self) -> int: ...


def read_book(v: Venue, coin: str) -> Book:
    """The position, the open orders, the position again: the two position reads must agree."""
    for _ in range(BOOK_TRIES):
        first = v.held(coin)
        raw = v.open_orders(coin)
        size, entry_px = v.held(coin)
        if first[0] == size:
            return Book(size, entry_px, tuple(parse_open_orders(raw, coin)))
    raise Unknown(f"the position moved between its reads {BOOK_TRIES} times")


# --- one run of a command ----------------------------------------------------------------------------------------


@dataclass
class Result:
    code: int
    lines: list[str]


_LOST = object()
WAITING = ("waitingForFill", "waitingForTrigger")  # the venue's definite answers for a stop leg


def _indefinite(outcomes: list[ex.Outcome], *, legs_from: int) -> bool:
    """An answer of a shape this tool does not know says nothing definite: it is waited out as if lost. The waiting
    strings are definite only for a stop leg (index `legs_from` on): an entry is `resting`, `filled` or `error`."""
    return any(
        isinstance(o, ex.Unconfirmed) and (i < legs_from or o.raw not in WAITING)
        for i, o in enumerate(outcomes)
    )


@dataclass
class _Run:
    v: Venue
    coin: str
    lines: list[str] = field(default_factory=list)
    sent_ids: list[str] = field(default_factory=list)
    settle_at: int = 0  # local ms after which every lost send has expired
    alert: str = ""  # the ALERT line the end prints when a position is bare: the venue refused, or never sent
    interrupted: bool = False  # Ctrl-C arrived during an expiry wait: the watch ends at its next step
    read: bool = False  # a read of the book was taken: a refusal after it reports what is held
    entry: str | None = (
        None  # the client id of the entry this command sent or cancels: every end reads it gone
    )
    entry_oid: int | None = None  # the entry's oid from its answer: the listing is also matched on it
    entry_filled: Decimal | None = None  # the size its answer said was filled at once
    entry_sent: bool = False  # this run sent the entry (an `order`, not a `cancel` of one named by the user)
    entry_done: bool = False  # the whole action was refused (T7): no orderStatus at the end
    live_ids: set[str] = field(
        default_factory=set
    )  # ids whose orderStatus, read for the report, can still fill
    cancel_until: int = 0  # a cancel the venue accepted: final once the book no longer lists the entry
    owed: tuple | None = (
        None  # (market, sl, tp, cloid, tried) once a wind-down runs: the end may still owe a stop
    )
    cancelled: bool = False  # the entry's cancel was posted (one per run, unless it was not confirmed)
    cancel_unconfirmed: bool = False  # the cancel's send was cut after its nonce, or its answer lost
    # sizes whose stop's send was cut or its answer lost
    stops_unconfirmed: set[Decimal] = field(default_factory=set)
    stops_resent: int = 0  # stops sent again after a settled read showed an unconfirmed one absent
    cancels_resent: int = 0  # the same for the entry's cancel
    waiting_until: int = 0  # a stop answered waiting is definite once listed; until then, its expiry

    def out(self, line: str) -> None:
        self.lines.append(line)

    def check_clock(self) -> None:
        skew = self.v.venue_time_ms(self.coin) - self.v.now_ms()
        if abs(skew) > SKEW_MS:
            raise _Refused(
                f"the local clock is {skew / 1000:+.1f} s off the venue's (at most {SKEW_MS / 1000:.0f} s): fix it"
            )

    def send(self, action: dict[str, Any]) -> Any:
        """One POST, which the sender signs to expire EXPIRES_MS after its nonce. A lost answer returns _LOST and
        sets when the action can no longer land."""
        ids = [c for c in ex.cloids_of(action) if c] + [c["cloid"] for c in action.get("cancels", [])]
        before = self.v.last_expires_after()
        try:
            answer = self.v.send(action, EXPIRES_MS)
        except REFUSALS:
            raise  # refused before any POST: not a send
        except KeyboardInterrupt:
            if self.v.last_expires_after() == before:  # no nonce drawn: nothing signed, nothing posted
                self.out(f"interrupted before {action['type']} was signed: not sent")
                raise _Unsent from None
            self.sent_ids += ids
            self.lost(f"interrupted while sending {action['type']}")
            raise
        except ex.TransportUnknown as exc:
            self.sent_ids += ids
            self.lost(f"the answer to {action['type']} was lost ({exc})")
            return _LOST
        self.sent_ids += ids
        return answer

    def lost(self, why: str) -> None:
        """The last send's answer is not definite: no read before its expiry is final."""
        self.settle_at = max(self.settle_at, self.v.last_expires_after() + SKEW_MS + 1_000)
        self.out(f"{why}: reading back after it expires")

    def settle(self) -> None:
        """Wait until every send whose answer was not definite has expired. Ctrl-C does not shorten the wait: only
        the read after it is final."""
        while (wait := self.settle_at - self.v.now_ms()) > 0:
            try:
                self.v.sleep(wait / 1000)
            except KeyboardInterrupt:
                self.interrupted = True
                self.out("interrupted while a send can still land: waiting until it expires, then reading")

    def rests(self, b: Book) -> bool:
        """Whether the run's entry is listed: by client id, or by the oid its answer gave. When this run sent it and its
        oid is unknown, any order without a client id that is not reduce-only may be it, and counts."""
        if self.entry is None:
            return False
        if self.entry in b.cloids() or (
            self.entry_oid is not None and self.entry_oid in {o.oid for o in b.orders if not o.reduce_only}
        ):
            return True
        return (
            self.entry_sent
            and self.entry_oid is None
            and any(not o.reduce_only and o.cloid is None for o in b.orders)
        )

    def doubts(self, st: ex.OrderState) -> bool:
        """Whether "filled" is not believed for this run's entry. With nothing left it is. With a part left it is the
        end of an order that filled in part at once (T8), believed only when the entry's answer gave the same fill. After a
        `resting` or a lost answer, and for an entry only named to `cancel`, it is not: that entry may rest."""
        if st.status != "filled" or st.remaining_sz == 0:
            return False
        if not 0 < st.remaining_sz < st.orig_sz:
            return True
        return self.entry_filled != st.orig_sz - st.remaining_sz

    def owe_wait(self) -> None:
        until = max(self.waiting_until, self.cancel_until)
        if until:
            self.settle_at = max(self.settle_at, until + SKEW_MS + 1_000)
        self.waiting_until = self.cancel_until = 0

    def book(self) -> Book:
        self.settle()
        # a failed read leaves an accepted stop or cancel owed: to the next read, or to the unknown end's wait. Waiting
        # here would hold back the next step, which may be the stop for a fill
        b = read_book(self.v, self.coin)
        # accepted, not listed yet: it can still land. Listed, it covers whatever has filled since
        stop = not b.covered and self.waiting_until
        cancel = self.cancel_until and self.rests(b)  # accepted, the entry still listed: it can still land
        if stop or cancel:
            # only what this read can still be wrong about is waited out: a cancel whose entry is no longer listed
            # does not hold back the stop (T11; the full sweep)
            until = max(self.waiting_until if stop else 0, self.cancel_until if cancel else 0)
            self.settle_at = max(self.settle_at, until + SKEW_MS + 1_000)
            self.out(
                f"the {'stop' if stop else 'cancel'} was accepted and is not applied yet: reading after it expires"
            )
            self.settle()
            b = read_book(self.v, self.coin)
        self.waiting_until = self.cancel_until = 0
        self.read = True
        return b

    def report_ids(self, ids: list[str]) -> None:
        for c in ids:
            try:
                st = self.v.order_state(c)
                self.out(f"  {c}: {'unknown to the venue' if st is None else st.status}")
                # a leg that is "filled" with a size left is not one this run knows the end of
                left = st is not None and st.status == "filled" and st.remaining_sz != 0
                if st is not None and (
                    not _gone(st.status) or (self.doubts(st) if c == self.entry else left)
                ):
                    self.live_ids.add(c)
            except (*READ_ERRORS, ValueError) as exc:
                self.out(f"  {c}: not read ({type(exc).__name__})")
                self.live_ids.add(c)  # unread counts as open (T1; the eighteenth round)

    def protect(
        self,
        market: mk.Market,
        b: Book,
        sl: od.Trigger | None,
        tp: od.Trigger | None,
        cloid,
        tried: set[Decimal] | None = None,
    ) -> bool:
        """At most one positionTpsl for the position this read shows. True when it was sent and not refused. `tried`
        records the position as tried; a Ctrl-C before the stop's nonce takes it out again, since nothing was sent."""
        if b.covered:
            return True
        if tried is not None:
            tried.add(b.position)
        if sl is None:
            self.out(
                f"UNPROTECTED: position {b.position} has no live stop of the whole position; give --sl to protect it"
            )
            return False
        long = b.position > 0
        if why := od.leg_refusal("sl", sl, long=long, ref_px=market.mark_px):
            self.alert = ALERT_NOT_SENT
            self.out(f"the stop is not sent: {why} (the mark)")
            return False
        if tp is not None and (why := od.leg_refusal("tp", tp, long=long, ref_px=market.mark_px)):
            self.out(f"the take-profit is left out: {why} (the mark)")
            tp = None
        try:  # a size off the market's grid (T12) cannot be built: the stop is not sent, and the end says so
            action = od.position_bracket(
                market, position=b.position, entry_px=market.mark_px, bracket=od.Bracket(tp=tp, sl=sl),
                builder=None, cloid=cloid, whole=True,
            )  # fmt: skip
        except od.PlanRefused as exc:
            self.alert = ALERT_NOT_SENT
            self.out(f"the stop is not sent: {exc}")
            return False
        try:
            answer = self.send(action)
        except _Unsent:
            if tried is not None:
                tried.discard(b.position)
            raise
        except REFUSALS as exc:
            self.alert = ALERT_NOT_SENT
            self.out(f"the stop is not sent, refused before sending: {exc}")
            return False
        except KeyboardInterrupt:  # after the nonce: it may or may not have been posted
            self.unconfirmed_stop(b.position, market, sl, tp, cloid, tried)
            raise
        if answer is _LOST:
            self.unconfirmed_stop(b.position, market, sl, tp, cloid, tried)
            return True
        try:
            outcomes = ex.parse_order_answer(answer, len(action["orders"]))
        except ex.VenueRefused as exc:
            self.alert = ALERT
            self.out(f"the stop was refused by the venue: {exc}")
            return False
        except ex.TransportUnknown as exc:
            self.lost(f"the answer to the stop is not one this tool reads ({exc})")
            self.unconfirmed_stop(b.position, market, sl, tp, cloid, tried)
            return True
        for o in outcomes:
            self.out(f"  protect: {o}")
        # every order of a position bracket is a stop leg. An answer that accepts it (resting, filled or a waiting
        # string) is final once the book lists the stop: if the read after it shows no cover, that read waits out the
        # stop's expiry and reads again
        if any(not isinstance(o, ex.Rejected) for o in outcomes):  # a leg refused beside it changes nothing
            self.waiting_until = self.v.last_expires_after()
        if _indefinite(outcomes, legs_from=0):
            self.lost("the answer to the stop is of a shape this tool does not know")
            self.unconfirmed_stop(b.position, market, sl, tp, cloid, tried)
            return True
        if any(isinstance(o, ex.Rejected) for o in outcomes[-1:]):  # the stop is the last leg
            self.alert = ALERT
            return False
        return True

    def unconfirmed_stop(self, size: Decimal, market, sl, tp, cloid, tried: set[Decimal] | None) -> None:
        """A stop whose send was cut after its nonce, or whose answer was lost or unreadable. The run now owes a read
        that shows it, even with no wind-down: the end reads after its expiry and sends it again if that size is bare.
        `hxt protect` (no `tried`) never sends one again."""
        self.stops_unconfirmed.add(size)
        if self.owed is None and tried is not None:
            self.owed = (market, sl, tp, cloid, tried)

    def owes_stop(self, b: Book, tried: set[Decimal]) -> bool:
        """Whether this read owes a stop. A size is tried once; but a stop whose send was cut after its nonce, or whose
        answer was lost, is not confirmed. Every read waits until each such send has expired, so a read that shows the
        size bare says it never landed (T3, T6), and the stop is owed again."""
        if b.covered:
            return False
        if b.position in tried and b.position in self.stops_unconfirmed:
            tried.discard(b.position)
            self.stops_unconfirmed.discard(b.position)
            self.stops_resent += 1
            self.out(
                f"the stop for {b.position} was not confirmed and this read shows none: it is sent again"
            )
        return b.position not in tried

    def end(self, code_if_covered: int) -> Result:
        """The final read: covered keeps the given code; anything else is UNPROTECTED or UNKNOWN. The run's own entry
        (sent, or named to `cancel`) is checked on every path: if it still rests, it can still add size, and the end
        is UNKNOWN."""
        # an entry posted and not refused whole is asked by its own orderStatus (2 weight), the second source for T1
        # and T2, before the last read of the book: a fill while it is asked shows in that read
        self.settle()
        # an entry this run sent but never posted (refused before its POST) cannot rest
        posted = self.entry is not None and (not self.entry_sent or self.entry in self.sent_ids)
        why_open = _status_open(self, self.entry) if posted and not self.entry_done else None
        try:
            b = self.owed_book()
            # each settled read that shows an owed stop's size bare sends it: the wind-down's own read may have
            # failed, and a stop sent again may be lost or cut again. A size sent again counts against OWED_READS, as
            # a cancel does; a size this run never tried (a fill during the resends) always gets its first send
            resent = 0
            while self.owed is not None and not b.covered:
                market, sl, tp, cloid, tried = self.owed
                first = b.position not in tried
                if not first and resent >= OWED_READS:
                    break
                if not self.owes_stop(b, tried):
                    break
                resent += not first
                _wind_down_protect(self, market, b, sl, tp, cloid, tried)
                b = self.owed_book()
        except (*READ_ERRORS, Unknown, KeyboardInterrupt) as exc:  # a second Ctrl-C still ends with a code
            return self.unknown(exc)
        self.lines += b.lines()
        code = code_if_covered if b.covered else UNPROTECTED
        if not b.covered and self.alert:
            self.out(self.alert)
        # the bound was reached: stops or a cancel were sent again, and a settled read still shows the position bare
        # or the entry listed. A run that never sent one again (`hxt protect` alone) does not say it did
        if (self.stops_resent and not b.covered) or (
            self.cancels_resent and self.cancel_unconfirmed and self.rests(b)
        ):
            self.out(ALERT_RESENT)
        # unread, unknown to the venue, or any status not known to be final counts as open: an entry this run sent or
        # was named can be blind to both sources, and 6 is the cautious end (T8)
        if self.rests(b) or why_open:
            why = "it is listed" if self.rests(b) else why_open
            self.out(f"UNKNOWN: {self.entry} may still rest and fill ({why}); run hxt status")
            code = UNKNOWN
        return Result(code, self.lines)

    def owed_book(self) -> Book:
        """The end's read. While a wind-down still owes a stop, a failed read is tried again OWED_READS times,
        OWED_READ_GAP_S apart: no stop is ever sized without a read, so the read is what the stop waits on. A Ctrl-C on
        one of those reads counts as one more failed read, and one in a gap does not end the retries: an owed step is
        never skipped."""
        for i in range(OWED_READS + 1 if self.owed is not None else 1):
            try:
                return self.book()
            except (*READ_ERRORS, Unknown, KeyboardInterrupt):
                if self.owed is None or i == OWED_READS:
                    raise
                self.out(
                    f"the end's read failed while a stop is owed: reading again ({i + 1} of {OWED_READS})"
                )
                try:
                    self.v.sleep(OWED_READ_GAP_S)
                except KeyboardInterrupt:
                    self.out("interrupted while a stop is owed: reading again")
        raise AssertionError("unreachable")

    def unknown(self, exc: Exception) -> Result:
        self.owe_wait()  # an accepted stop or cancel no read has seen applied
        self.settle()  # even an unknown end leaves nothing that can still land
        ids = ", ".join(self.sent_ids) or "none"
        # a wind-down ran and the last read failed: no read sized a stop for what is held now, whatever an earlier
        # read sized (a second fill during the outage is not covered by the first fill's stop)
        if self.owed is not None:
            self.out(ALERT_UNSIZED)
        self.out(f"UNKNOWN: {type(exc).__name__}: {exc}; sent this run: {ids}; run hxt status")
        return Result(UNKNOWN, self.lines)


def _command(body: Callable[[_Run], Result], v: Venue, coin: str) -> Result:
    run = _Run(v, coin)
    try:
        return body(run)
    except (_Refused, *REFUSALS) as exc:
        if run.sent_ids:  # a refusal after a send: what the venue holds decides
            run.out(f"refused: {exc}")
            return run.end(REFUSED)
        run.out(f"REFUSED, nothing sent: {exc}")
        # a bare position is still named, and a run's own entry (sent, or named to cancel) is read gone
        return run.end(REFUSED) if run.read or run.entry is not None else Result(REFUSED, run.lines)
    except (*READ_ERRORS, Unknown) as exc:
        run.settle()
        return run.unknown(exc)
    except KeyboardInterrupt:
        run.out("interrupted: reading what the venue holds")
        return run.end(UNKNOWN)


# --- the commands -------------------------------------------------------------------------------------------------


def status(v: Venue, coin: str) -> Result:
    def body(run: _Run) -> Result:
        v.market(coin)
        b = run.book()
        run.lines += b.lines()
        return Result(OK if b.covered else UNPROTECTED, run.lines)

    return _command(body, v, coin)


def protect(v: Venue, coin: str, *, sl: od.Trigger, tp: od.Trigger | None, cloid) -> Result:
    def body(run: _Run) -> Result:
        market = v.market(coin)
        run.check_clock()
        b = run.book()
        if b.covered:
            run.lines += b.lines()
            return Result(OK, run.lines)
        before = len(run.sent_ids)
        run.protect(market, b, sl, tp, cloid)
        result = run.end(OK)
        run.report_ids(run.sent_ids[before:])
        return result

    return _command(body, v, coin)


def other_side(position: Decimal, *, is_buy: bool) -> str | None:
    """Why an entry against the held side is refused, or None. `cmd_order` asks it before a dry run, `order` before a send."""
    if not position or (position > 0) == is_buy:
        return None
    return (
        f"position {position} is on the other side: this order would reduce or flip it, and its stop would "
        "sit on the wrong side"
    )


def order(
    v: Venue,
    coin: str,
    *,
    is_buy: bool,
    size: Decimal,
    limit_px: Decimal,
    tif: str,
    sl: od.Trigger | None,
    tp: od.Trigger | None,
    builder: od.Builder | None,
    cloid,
    watch: Watch | None = None,
) -> Result:
    def body(run: _Run) -> Result:
        if sl is None:
            raise _Refused("--sl is required: every entry goes out with its stop")
        if tif != "Ioc" and watch is None:
            raise _Refused(RULE)
        if sl.limit_px != sl.trigger_px or not sl.is_market:
            run.out(
                "a limit stop can trigger and rest unfilled; a stop that has triggered is no longer cover"
            )
        market = v.market(coin)
        run.check_clock()
        b = run.book()
        if why := other_side(b.position, is_buy=is_buy):
            raise _Refused(why)
        action = od.single_shot(
            market, is_buy=is_buy, size=size, limit_px=limit_px, tif=tif, bracket=od.Bracket(tp=tp, sl=sl),
            builder=builder, cloid=cloid,
        )  # fmt: skip
        ids = [o["c"] for o in action["orders"]]
        entry_id = run.entry = ids[0]
        run.entry_sent = True
        tried: set[Decimal] = set()
        try:
            answer = run.send(action)  # a refusal here is before any POST: REFUSED, nothing sent
        except _Unsent:
            raise  # nothing posted: the command's own Ctrl-C end reads what is held and exits 6
        except KeyboardInterrupt:  # the POST may have landed: it is waited out, then wound down
            return _wind_down(run, market, entry_id, sl, tp, cloid, tried, "interrupted", OK)
        try:
            return _after_entry(run, market, answer, ids, sl, tp, cloid, watch, tried, prior=b.position)
        except KeyboardInterrupt:
            return _wind_down(run, market, entry_id, sl, tp, cloid, tried, "interrupted", OK)
        except (*READ_ERRORS, Unknown) as exc:
            why = f"a read failed ({type(exc).__name__}: {exc})"
            return _wind_down(run, market, entry_id, sl, tp, cloid, tried, why, OK)
        except (_Refused, *REFUSALS) as exc:
            return _wind_down(run, market, entry_id, sl, tp, cloid, tried, f"refused: {exc}", REFUSED)

    return _command(body, v, coin)


def _after_entry(
    run: _Run,
    market,
    answer,
    ids: list[str],
    sl,
    tp,
    cloid,
    watch,
    tried: set[Decimal],
    *,
    prior: Decimal,
) -> Result:
    """From the entry's answer to the end: read back, protect, and the watch. Every end reads the entry gone."""
    # from here the run owes a stop for whatever a settled read shows held, even with no wind-down: a fill the
    # listing does not show (T1) may complete while orderStatus is asked, and the end's read is the one that sizes it
    run.owed = (market, sl, tp, cloid, tried)
    entry_id = ids[0]
    code = OK
    leg_refused = False
    outcomes: list = []
    refused = False  # the whole action refused: nothing applied (T7); the end still reads the entry gone
    if answer is not _LOST:
        try:
            outcomes = ex.parse_order_answer(answer, len(ids))
        except ex.VenueRefused as exc:
            run.out(f"REFUSED by the venue, nothing placed: {exc}")
            outcomes, code, refused = [], REFUSED, True
        except ex.TransportUnknown as exc:
            run.lost(f"the answer is not one this tool reads ({exc})")
            outcomes, answer = [], _LOST
        for i, o in zip(ids, outcomes, strict=False):
            run.out(f"  {i}: {o}")
        if outcomes and isinstance(outcomes[0], ex.Rejected):
            code = REFUSED
        if _indefinite(outcomes, legs_from=1):
            run.lost("the answer is of a shape this tool does not know")
            answer = _LOST
        leg_refused = any(isinstance(o, ex.Rejected) for o in outcomes[1:])
        if outcomes and isinstance(outcomes[0], (ex.Resting, ex.Filled)):
            run.entry_oid = outcomes[0].oid
        if outcomes and isinstance(outcomes[0], ex.Filled):
            run.entry_filled = outcomes[0].total_sz
    b = run.book()
    shown = b.position != prior or run.rests(b)
    if answer is not _LOST and outcomes and isinstance(outcomes[0], (ex.Resting, ex.Filled)) and not shown:
        # a definite answer the book does not show: not final until the action has expired
        run.lost(
            f"the entry was answered {type(outcomes[0]).__name__.lower()} and the book shows nothing of it"
        )
        answer = _LOST
        b = run.book()
    if answer is _LOST and b.position == 0 and not run.rests(b) and b.covered:
        run.out("its answer was lost and it has expired; the book shows nothing from it")
        code = REFUSED
    run.report_ids(ids)
    if leg_refused and run.rests(b):
        run.out("a leg was refused while the entry rests: cancelling the entry")
        _cancel_entry(run, market, entry_id)
        code = REFUSED
        b = run.book()
    covered = b.covered or run.protect(market, b, sl, tp, cloid, tried)
    if watch is not None and code == OK:
        # protect() says sent, not covered: a lost answer is waited out before the watch starts (the eighteenth round)
        if covered and not b.covered:
            covered = run.book().covered
        if covered:
            return _watch(run, market, watch, entry_id, sl, tp, cloid, tried)
        # a protect step that does not end covered winds down at once: the watch would hold a resting entry that can
        # fill while nothing protects. The end's read decides the code: 5
        # (UNPROTECTED) if it is still bare, 7 (COVERED_WOUND_DOWN) if the wind-down left a stop resting -- the watch
        # asked for is not running and the rest of the order is cancelled, so the end differs from the request and
        # wants a look, split from a bare position
        why = (
            "the watch does not start: the protect step did not end covered. The end's read decides the code: 5 if"
            " the position is bare, 7 if a stop rests (the watch asked for is not running and the rest of the order"
            " is cancelled); look at this"
        )
        return _wind_down(run, market, entry_id, sl, tp, cloid, tried, why, COVERED_WOUND_DOWN)
    # an IOC the venue lists as resting can still add size; one the listing does not show is asked by its own
    # orderStatus (T1, T2) unless the whole action was refused. An answer "filled" in full or rejected is asked too:
    # an entry it misreports would rest unlisted (T3)
    # a refused action's entry whose orderStatus, read for the report, can still fill is asked again and cancelled:
    # the refusal does not prove nothing was applied (T7 false; the seventeenth round)
    run.entry_done = refused and entry_id not in run.live_ids
    if run.rests(b) or (not run.entry_done and _open_by_status(run, entry_id)):
        return _wind_down(run, market, entry_id, sl, tp, cloid, tried, "the entry still rests", code)
    return run.end(code)


def _wind_down(
    run: _Run,
    market,
    entry_id: str,
    sl,
    tp,
    cloid,
    tried: set[Decimal],
    why: str,
    code: int,
    what: str = "order",
) -> Result:
    """Protect what is held (once per position), cancel the entry if it rests, and read it gone. A second Ctrl-C
    does not skip a step: the send it hit is waited out like a lost one, and the next step runs; one that came before
    the send was signed sends it again. A refusal leaves through the command's refusal end, which reads the entry
    gone too."""
    run.out(f"the {what} ends: {why}; protecting what is held, then cancelling the entry if it still rests")
    run.owed = (market, sl, tp, cloid, tried)
    b = _wind_down_read(run)
    _wind_down_protect(run, market, b, sl, tp, cloid, tried)
    try:
        if b is None or run.rests(b) or _open_by_status(run, entry_id):
            _cancel_owed(run, market, entry_id)
            # the entry may have filled up to its cancel: what is held now gets its stop too, once per size
            _wind_down_protect(run, market, _wind_down_read(run), sl, tp, cloid, tried)
    except KeyboardInterrupt:
        run.out("interrupted again: the cancel's send is waited out, then read")
    _confirm_cancel(run, market, entry_id, sl, tp, cloid, tried)
    return run.end(code)


def _confirm_cancel(run: _Run, market, entry_id: str, sl, tp, cloid, tried: set[Decimal]) -> None:
    """A cancel whose send was cut after its nonce, or whose answer was lost, is not confirmed. It is sent again, up to
    OWED_READS times, while a read after its expiry (every read settles first) still lists the entry (T6, T11), its
    orderStatus calls it open, or the read fails: unread counts as open. A second cancel of the same entry cannot add
    exposure."""
    for _ in range(OWED_READS):
        if not run.cancel_unconfirmed:
            return
        b = _wind_down_read(run)  # settles first: the cut or lost send has expired, read or not
        if b is not None and not (run.rests(b) or _open_by_status(run, entry_id)):
            return  # unread counts as open, as in the wind-down
        run.out("the cancel was not confirmed and the entry still rests: it is sent again")
        run.cancelled = run.cancel_unconfirmed = False
        run.cancels_resent += 1
        try:
            _cancel_owed(run, market, entry_id)
            _wind_down_protect(run, market, _wind_down_read(run), sl, tp, cloid, tried)
        except KeyboardInterrupt:
            run.out("interrupted again: the cancel's send is waited out, then read")


def _gone(status: str) -> bool:
    """A status the venue gives only to an order that can no longer fill: filled, or cancelled or rejected for any
    reason. Every other status, one this tool does not know included, counts as open."""
    return status in ("filled", "canceled", "scheduledCancel") or status.endswith(("Canceled", "Rejected"))


def _status_open(run: _Run, entry_id: str) -> str | None:
    """A second source for a listing that does not show the entry: its own `orderStatus` (2 weight). Unread, unknown
    to the venue, or a status not known to be final counts as open, and says why: the cancel and 6 are the cautious
    side. None when the status is final."""
    try:
        st = run.v.order_state(entry_id)
    except (*READ_ERRORS, ValueError, KeyboardInterrupt) as exc:
        return f"its orderStatus was not read: {type(exc).__name__}"
    if st is None:
        return "the venue does not know it: it never landed, or it rests where neither the listing nor orderStatus shows it"
    if run.doubts(st):
        return f"its orderStatus is filled with {st.remaining_sz} left"
    return None if _gone(st.status) else f"its orderStatus is {st.status}"


def _open_by_status(run: _Run, entry_id: str) -> bool:
    return _status_open(run, entry_id) is not None


def _cancel_owed(run: _Run, market, entry_id: str) -> None:
    """The cancel, sent again while Ctrl-C keeps coming before it is signed: an owed step is never skipped."""
    while True:
        try:
            return _cancel_entry(run, market, entry_id)
        except _Unsent:
            run.out("interrupted before the cancel was signed: sending it again")


def _wind_down_read(run: _Run) -> Book | None:
    try:
        return run.book()
    except (*READ_ERRORS, Unknown, KeyboardInterrupt) as exc:
        run.out(f"  not read ({type(exc).__name__}): the next step runs anyway")
        return None


def _wind_down_protect(run: _Run, market, b: Book | None, sl, tp, cloid, tried: set[Decimal]) -> None:
    if b is None or not run.owes_stop(b, tried):
        return
    try:
        while True:  # an owed stop is never skipped: sent again while Ctrl-C keeps coming before it is signed
            try:
                return run.protect(market, b, sl, tp, cloid, tried)
            except _Unsent:
                run.out("interrupted before the stop was signed: sending it again")
    except KeyboardInterrupt:
        run.out("interrupted again: the stop's send is waited out; the next step runs")


def _cancel_entry(run: _Run, market: mk.Market, entry_id: str) -> None:
    from hxt import l1sign

    if run.cancelled:  # one cancel per run: a second would only repeat what is waited out and read
        return
    try:
        answer = run.send(l1sign.cancel_by_cloid_action([(market.asset, entry_id)]))
    except _Unsent:
        raise  # nothing signed: the cancel is still owed
    except KeyboardInterrupt:  # after the nonce: it may or may not have been posted
        run.cancelled = run.cancel_unconfirmed = True
        raise
    run.cancelled = True  # a refusal before any POST leaves it unset: the cancel was never sent
    run.cancel_unconfirmed = answer is _LOST
    if answer is not _LOST:
        try:
            said = ex.parse_cancel_answer(answer, 1)[0]
            run.out(f"  cancel {entry_id}: {said or 'success'}")
            if said is None:
                run.cancel_until = run.v.last_expires_after()
        except ex.VenueRefused as exc:
            run.out(f"  cancel {entry_id}: {exc}")
        except ex.TransportUnknown as exc:
            run.lost(f"  cancel {entry_id}: {exc}")
            run.cancel_unconfirmed = True


def _watch(run: _Run, market, watch: Watch, entry_id: str, sl, tp, cloid, tried: set[Decimal]) -> Result:
    v = run.v
    deadline = v.now_ms() + int(watch.max_minutes * 60_000)
    failed = 0
    why = "the entry filled"
    code = OK
    try:
        while (
            True
        ):  # a poll whose read failed is retried at once: a missed read must not stretch the bare window
            if v.kill_set():
                why = "the kill switch is set"
                break
            if run.interrupted:
                why = "interrupted"
                break
            if v.now_ms() >= deadline:
                why = "the time limit"
                break
            if not failed:
                v.sleep(watch.every_s)
            try:
                b = run.book()
            except (*READ_ERRORS, Unknown) as exc:
                failed += 1
                run.out(f"  poll: not read ({type(exc).__name__})")
                if failed >= 3:
                    why = "three polls in a row were not read"
                    break
                continue
            failed = 0
            if not b.covered:
                if not run.owes_stop(b, tried) or not run.protect(market, b, sl, tp, cloid, tried):
                    tried.add(b.position)
                    why, code = "the protect step did not end covered", COVERED_WOUND_DOWN
                    break
                tried.add(b.position)
                # sent is not shown: the read after it waits out a lost or unlisted answer, and one that still shows
                # the position bare winds down now, as a refusal does, not after another poll (the nineteenth round)
                try:
                    shown = run.book().covered
                except (*READ_ERRORS, Unknown):
                    shown = False
                if not shown:
                    why, code = "the protect step did not end covered", COVERED_WOUND_DOWN
                    break
                continue
            if not run.rests(
                b
            ):  # read once more in the wind-down: one listing that drops the row is not proof
                why = "the entry reads filled"
                break
    except KeyboardInterrupt:
        why = "interrupted"
    return _wind_down(run, market, entry_id, sl, tp, cloid, tried, why, code, what="watch")


def cancel(
    v: Venue, coin: str, target: str, *, sl: od.Trigger | None, tp: od.Trigger | None, cloid
) -> Result:
    def body(run: _Run) -> Result:
        run.entry = target  # before the first read: any end, even an early Ctrl-C, reads the target gone
        market = v.market(coin)
        run.check_clock()
        run.report_ids([target])
        tried: set[Decimal] = set()
        run.owed = (market, sl, tp, cloid, tried)
        _wind_down_protect(run, market, _wind_down_read(run), sl, tp, cloid, tried)
        try:  # the cancel goes out even after a failed read or a Ctrl-C on the stop; what it leaves gets its stop
            _cancel_owed(run, market, target)
            _wind_down_protect(run, market, _wind_down_read(run), sl, tp, cloid, tried)
        except KeyboardInterrupt:
            run.out("interrupted: the cancel's send is waited out, then read")
        _confirm_cancel(run, market, target, sl, tp, cloid, tried)
        return run.end(OK)

    return _command(body, v, coin)


Preview = Callable[[dict[str, Any], mk.Market, Decimal], object]


def close(
    v: Venue, coin: str, *, band_bps: Decimal, builder: od.Builder | None, cloid, dry: Preview | None = None
) -> Result:
    """One reduce-only IOC for the whole position, then a read that decides. Nothing is sent twice: what is left is
    said, and running it again is the user's call. The stops are not touched: the venue drops them with the position,
    and until then they still cover what is left. `dry` is the check a live run's sender would make: given, it is run
    and nothing is sent."""

    def body(run: _Run) -> Result:
        market = v.market(coin)
        run.check_clock()
        b = run.book()
        if not b.position:
            return _closed(run, b)
        action = od.flatten(market, position=b.position, band_bps=band_bps, builder=builder, cloid=cloid)
        (o,) = action["orders"]
        at = f"{abs(b.position)} at {o['p']} or better (mark {market.mark_px}, oracle {market.oracle_px})"
        if dry is not None:
            dry(action, market, b.position)
            run.out(f"dry run: would close {at}; nothing sent")
            run.out("action: " + json.dumps(action))
            return Result(OK, run.lines)
        run.out(f"closing {at}")
        code = COVERED_WOUND_DOWN
        left: Decimal | None = None  # what a definite answer says is still held
        try:
            answer = run.send(action)
        except REFUSALS as exc:
            # before any POST: the read below still decides, since a stop may have closed it first
            run.out(f"REFUSED, nothing sent: {exc}")
            answer, code = None, REFUSED
        if answer is not None and answer is not _LOST:
            try:
                (outcome,) = ex.parse_order_answer(answer, 1)
            except ex.VenueRefused as exc:
                run.out(f"REFUSED by the venue: {exc}")
                code = REFUSED
            except ex.TransportUnknown as exc:
                run.lost(f"the answer is not one this tool reads ({exc})")
            else:
                run.out(f"  {o['c']}: {outcome}")
                if isinstance(outcome, ex.Rejected):
                    code = REFUSED
                elif isinstance(outcome, ex.Filled):
                    left = b.position - outcome.total_sz.copy_sign(b.position)
                else:  # an IOC is filled or refused: any other answer is not definite
                    run.lost("the answer to an order that cannot rest is neither filled nor refused")
        after = run.book()
        if left is not None and after.position != left:
            run.lost(f"the close was answered filled with {left} left and the book shows {after.position}")
            after = run.book()
        if not after.position:
            return _closed(run, after)
        if left is not None and after.position != left:
            # T3 false, or something else trades this account
            run.lines += after.lines()
            run.out(
                f"UNKNOWN: the close was answered filled with {left} left, and the book still disagrees; run hxt status"
            )
            return Result(UNKNOWN, run.lines)
        if after.position * b.position < 0:
            run.out(
                f"NOT CLOSED: the position was {b.position} and is now {after.position}: something else traded it"
            )
        else:
            run.out(f"NOT CLOSED: {abs(after.position)} of {abs(b.position)} is still held")
        run.lines += after.lines()
        return Result(code if after.covered else UNPROTECTED, run.lines)

    return _command(body, v, coin)


def _closed(run: _Run, b: Book) -> Result:
    run.lines += b.lines()
    for o in b.orders:
        if not o.reduce_only:
            run.out(
                f"  oid {o.oid} still rests and can open a position again: cancel it if you do not want that"
            )
    return Result(OK, run.lines)
