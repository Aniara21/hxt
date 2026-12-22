"""A pegged entry that is never left without a stop, and never posts a second entry blind.

A pegged entry rests a post-only order at the touch and reprices it by cancel and replace. The venue cancels a
`normalTpsl` bracket with a partly filled parent, so the entry goes out alone and the bracket goes on the position
(`positionTpsl`) after the first fill. The bracket is sized to the position and follows it: a new one replaces the
old (the new first, then the old cancelled) whenever the position grows **or shrinks**, and it is cancelled when the
position is flat.

**Every client id the run sends is recorded before it is sent, and stays recorded until the venue reads it back as
ended** (filled, cancelled or rejected), or until a refusal before the venue says it never left. From that ledger:

- an answer that is lost (a transport error, a shape the parser does not know) is read back by `orderStatus`; "no such
  order" after a lost answer is *unknown*, not "not placed": the run posts no new entry while any entry's fate is
  unknown, and stops entering after `UNREAD_STEPS` reads that still do not show it;
- a cancel's error is not a cancel: the order is read back, and a replacement entry is posted only after the old one
  reads back as ended;
- what is left to buy is the plan's size less what **the run's own entries** filled (each entry's original size less
  its remaining size, from `orderStatus`), never less the position: a take-profit, a stop or the user's own trade that
  shrinks the position does not raise what is left;
- a replaced bracket's legs stay recorded until each reads back as ended; the run does not end `done` while any id it
  sent is still live or unread, and an end that names what is open names each such id.

**The bracket is planned against the position's entry price** (`clearinghouseState`), not the mark: a mark that has
already gapped through the stop or the take-profit does not stop the bracket from going out. Each leg is checked on its
own: a take-profit on the wrong side of the entry price is dropped (and the user alerted); the stop-loss goes out in
every case, and if the mark is already through it, the venue triggers it or refuses it, and either answer is final. A
leg that answers "filled" has done its job: that is a bracket outcome, not a failure.

**When the venue rejects the bracket** (a definite answer), the tool:

1. cancels the unfilled remainder of the entry, so the position stops growing;
2. retries the bracket, at most `bracket_retries` more times;
3. then does what the user chose in the configuration before the entry started: **hold and alert** (the position
   stays, unbracketed, and the tool stops and says so), or **flatten** the position with a reduce-only IOC inside
   a stated band around the mark. There is no default: a pegged entry refuses to start until the choice is set.

**Any stop that is not a clean end** (a kill switch, a time limit, Ctrl-C, a status stop, a read that fails, an error
nobody foresaw) goes through the same wind-down: cancel every entry not read back as ended, read the position after the
cancel, bracket it, cancel every other id not read back as ended, and say what is held and whether it is bracketed.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal
from enum import StrEnum
from typing import Any, Protocol

from hxt import exchange as ex
from hxt import l1sign
from hxt import orders as od
from hxt.guard import GuardRefused
from hxt.killswitch import KillSwitch, KillSwitchSet
from hxt.markets import Market
from hxt.nonce import NonceRefused
from hxt.status import OI_CAP, classify


class Venue(Protocol):
    def send(self, action: dict[str, Any]) -> Any: ...  # raw answer; raises ex.TransportUnknown
    def order_state(self, cloid: str) -> ex.OrderState | None: ...  # raises ex.TransportUnknown
    def held(
        self, coin: str
    ) -> tuple[Decimal, Decimal | None]: ...  # signed size, entry price (None when flat)
    def market(self, coin: str) -> Market: ...
    def touch(self, coin: str) -> tuple[Decimal, Decimal]: ...  # best bid, best ask
    def asset_doubt(self) -> str | None: ...  # why the market's asset id may now name another market, or None
    def open_cloids(
        self, coin: str
    ) -> set[str | None]: ...  # open orders' client ids; raises TransportUnknown


@dataclass(frozen=True)
class HoldAndAlert:
    pass


@dataclass(frozen=True)
class FlattenInBand:
    band_bps: Decimal


OnBracketFailure = HoldAndAlert | FlattenInBand


class End(StrEnum):
    DONE = "done"  # the whole size filled; the position bracketed; nothing else the run sent is open
    PARTIAL_BRACKETED = "partial_bracketed"  # the run ended part filled; the position is bracketed
    HELD_ALERT = "held_alert"  # the bracket could not be placed; the position is held, unbracketed
    FLATTENED = "flattened"
    STOPPED = "stopped"  # the tool stopped, or could not tell what the venue holds; a person must look


class PegRefused(ValueError):
    pass


class PositionAgainst(RuntimeError):
    """The position is on the other side of the entry: someone else traded it; the run stops."""


#: Steps an entry whose answer was lost may go unseen by `orderStatus` before the run stops entering.
UNREAD_STEPS = 3
#: Steps the run waits, once it is due to end, for loose ends (an old bracket's cancel, a position that has not yet
#: caught up with the entries' fills) before it ends `stopped` and names them.
SETTLE_STEPS = 3
#: Cancels sent in one go for legs of a bracket the run no longer keeps, until each reads back as ended: a lost or
#: refused cancel leaves two brackets live on the position.
CANCEL_ATTEMPTS = 3
#: Wind-down passes: a fill or a fired leg that shows after the position was read is read and bracketed again.
WIND_DOWN_PASSES = 3


@dataclass(frozen=True)
class PegPlan:
    coin: str
    is_buy: bool
    total_size: Decimal
    bracket: od.Bracket
    on_bracket_failure: OnBracketFailure | None
    bracket_retries: int = 2
    max_reprices: int = 50

    def describe(self) -> str:
        f = self.on_bracket_failure
        what = (
            "UNSET (the entry will not start)"
            if f is None
            else "hold the position and alert"
            if isinstance(f, HoldAndAlert)
            else f"flatten with a reduce-only IOC within {f.band_bps} bp of the mark"
        )
        return f"if the bracket is rejected {1 + self.bracket_retries} times: {what}"


#: Definite refusals before or at the venue: nothing was placed.
REFUSED = (ex.VenueRefused, GuardRefused, KillSwitchSet, NonceRefused)


@dataclass
class _Order:
    """One client id the run sent, as far as the venue has said."""

    role: str  # "entry", "bracket" or "flatten"
    size: Decimal
    px: Decimal | None = None  # an entry's limit
    seen: bool = False  # an answer or a read showed it on the venue
    ended: bool = False  # read back filled, cancelled or rejected; or refused before it left
    filled: Decimal = Decimal(0)  # an entry's original size less its remaining size, at the last read
    unread: int = 0  # reads that found no such order (counted while it has never been seen)
    status: str = ""  # the venue's last word on it
    cancel: str = ""  # its last cancel answered "success" or an "error" (an entry ends only on a read back)


def _plain(d: Decimal) -> Decimal:
    """1.00 → 1: sizes read from the venue keep their trailing zeros, and a message should not."""
    return Decimal(format(d.normalize(), "f"))


@dataclass(frozen=True)
class _Sent:
    kind: str  # "live", "filled", "rejected" or "unknown"
    message: str = ""


@dataclass
class PeggedEntry:
    plan: PegPlan
    venue: Venue
    builder: od.Builder | None
    cloid: Callable[[], str]
    alert: Callable[[str], None] = print
    kill: KillSwitch | None = (
        None  # the same switch the sender checks; seen here so a resting entry is cancelled
    )
    end: End | None = None
    log: list[str] = field(default_factory=list)
    error: BaseException | None = None
    _orders: dict[str, _Order] = field(default_factory=dict)  # every client id sent, in order
    _bracket: tuple[list[str], Decimal] | None = None  # (client ids, size) of the bracket the run keeps
    _pending_bracket: list[str] | None = None  # a bracket sent whose answer has not been read
    _failures: int = 0
    _no_more_entries: bool = False
    _reprices: int = 0
    _stop_reason: str = ""
    _entry_doubt: str | None = (
        None  # an entry answered with an error: no further entry until the venue agrees
    )
    _stray_steps: int = 0  # steps an order the run did not send has been seen open on the market
    _below_minimum: Decimal | None = None
    _settle: int = 0
    _fired_settle: int = 0  # steps waited on a kept leg that answered filled with the position still there
    _bracket_bought: Decimal = Decimal(0)  # what the entries had bought when the kept bracket was placed
    _peak: Decimal = Decimal(0)  # the most the position has read on the entry's side: a fill counts once seen
    _tp_dropped: bool = False
    _asset_id: int | None = None
    _last_market: Market | None = None
    _step_market: Market | None = None
    _step_touch: tuple[Decimal, Decimal] | None = None

    def __post_init__(self) -> None:
        p = self.plan
        if p.on_bracket_failure is None:
            raise PegRefused(
                "a pegged entry needs on_bracket_failure set (hold_and_alert or flatten with a band); there is no "
                "default"
            )
        if p.bracket.sl is None:
            raise PegRefused("a pegged entry needs a stop-loss; the take-profit is optional")
        if isinstance(p.on_bracket_failure, FlattenInBand) and not (
            0 < p.on_bracket_failure.band_bps <= 1000
        ):
            raise PegRefused("the flatten band must be in (0, 1000] basis points")
        if not (0 <= p.bracket_retries <= 5) or p.max_reprices < 0:
            raise PegRefused("bracket_retries must be 0..5 and max_reprices non-negative")
        if self.venue.held(p.coin)[0] != 0:
            raise PegRefused(
                f"{p.coin}: a pegged entry starts flat; the account holds a position there (close it, or bracket it "
                "yourself, first)"
            )

    # --- the ledger ---------------------------------------------------------------------------------------------

    def _read(self, c: str) -> None:
        """Read one client id back and record what the venue says. Raises TransportUnknown or StatusStop."""
        o = self._orders[c]
        st = self.venue.order_state(c)
        if st is None:
            o.unread += 1
            return
        cls = classify(st.status)  # an undocumented or settling status stops the run (through the wind-down)
        o.seen, o.unread, o.status = True, 0, st.status
        if o.role == "entry":
            o.filled = _plain(st.orig_sz - st.remaining_sz)
            if cls.no_new_exposure:
                self._capped(st.status)
        if cls.terminal:
            o.ended = True

    def _read_soft(self, c: str) -> None:
        """Read one id back where a lost read must not stop what follows (after a cancel, in the wind-down): the id
        stays not read back, and the end names it."""
        try:
            self._read(c)
        except ex.TransportUnknown as exc:
            self.log.append(f"read of {c} lost: {exc}")

    def _capped(self, why: str) -> None:
        self._no_more_entries = True
        self._stop_reason = f"the market's open-interest cap binds ({why}): no new exposure"
        self.log.append(self._stop_reason)

    def _open(self, *, role: str | None = None) -> list[str]:
        return [c for c, o in self._orders.items() if not o.ended and (role is None or o.role == role)]

    def _loose(self) -> list[str]:
        """Every id sent and not read back as ended, other than the legs of the bracket the run keeps."""
        keep = set(self._bracket[0]) if self._bracket else set()
        return [c for c in self._open() if c not in keep]

    def _describe(self, cloids: list[str]) -> str:
        def one(c: str) -> str:
            o = self._orders[c]
            state = f"live ({o.status})" if o.seen else "never shown by orderStatus"
            if o.cancel == "success":
                state = "its cancel answered success; not read back since"
            elif o.cancel == "error":
                state = f"{state}; its cancel was refused or lost"
            return f"{c} ({o.role}, {state})"

        return ", ".join(one(c) for c in cloids)

    def _entry_fills(self) -> Decimal:
        return sum((o.filled for o in self._orders.values() if o.role == "entry"), Decimal(0))

    def _bought(self) -> Decimal:
        """What counts against the size: the entries' own fills, or the most the position has read, whichever is
        more. A fill the position shows before orderStatus does still counts, and a position that later shrinks
        (a take-profit, a stop, the user's own trade) never frees size to buy again."""
        return max(self._entry_fills(), self._peak)

    def _unconfirmed_brackets(self) -> list[str]:
        """Bracket legs sent whose answer was lost and that orderStatus has never shown: each may be live."""
        return [c for c in self._loose() if self._orders[c].role == "bracket" and not self._orders[c].seen]

    def _fired_legs(self) -> list[str]:
        """Legs of the kept bracket that answered or read back filled."""
        if self._bracket is None:
            return []
        return [c for c in self._bracket[0] if self._orders[c].ended and self._orders[c].status == "filled"]

    def _current_entry(self) -> str | None:
        live = self._open(role="entry")
        return live[0] if live else None

    def open_report(self, held: str = "not read") -> str:
        """What is open on the venue, as far as the run has read it back; an id it could not read back is named."""
        bracket = "none" if self._bracket is None else f"{self._bracket[1]} under {self._bracket[0]}"
        entries = self._open(role="entry")
        entry = "none" if not entries else self._describe(entries)
        others = [c for c in self._loose() if c not in entries]
        tail = f"; not read back as ended: {self._describe(others)}" if others else ""
        return f"open on the venue: position {held} on {self.plan.coin}; bracket {bracket}; resting entry {entry}{tail}"

    # --- helpers ------------------------------------------------------------------------------------------------

    def _finish(self, end: End, why: str) -> None:
        loose = self._loose()
        if loose:
            end = End.STOPPED  # an id the run sent is still live or unread: a person must look
            why = f"{why}; not read back as ended: {self._describe(loose)}"
        if (doubt := self.venue.asset_doubt()) is not None:
            end = End.STOPPED if end is End.DONE else end
            rests = ", ".join(self._bracket[0]) if self._bracket else "none"
            why = (
                f"{why}; the market's asset id is in doubt ({doubt}): the tool sends nothing more on it, and the "
                f"bracket resting on the venue ({rests}) cannot be moved by the tool"
            )
        self.end = end
        self.log.append(f"{end.value}: {why}")
        if end is not End.DONE:
            self.alert(f"{self.plan.coin}: {end.value}: {why}")

    def _held(self) -> tuple[Decimal, Decimal | None]:
        """The position on the entry's side, and its entry price."""
        pos, px = self.venue.held(self.plan.coin)
        held = pos if self.plan.is_buy else -pos
        if held < 0:
            raise PositionAgainst(
                f"position {pos} is on the other side of a {'buy' if self.plan.is_buy else 'sell'}"
            )
        self._peak = max(self._peak, held)
        return held, px

    def _send(self, action: dict[str, Any], role: str) -> list[_Sent]:
        """Record, send and reconcile: an answer that is lost is read back by client id before this returns."""
        cloids = [c for c in ex.cloids_of(action) if c]
        for o in action["orders"]:
            px = Decimal(o["p"]) if role == "entry" else None
            self._orders[o["c"]] = _Order(role=role, size=Decimal(o["s"]), px=px)
        try:
            outcomes = ex.parse_order_answer(self.venue.send(action), len(cloids))
        except ex.TransportUnknown:
            outcomes = [ex.Unconfirmed("transport")] * len(cloids)
        except REFUSED as exc:  # definite: nothing left
            for c in cloids:
                self._orders[c].ended, self._orders[c].status = True, f"refused: {exc}"
            raise
        out: list[_Sent] = []
        for c, oc in zip(cloids, outcomes, strict=True):
            rec = self._orders[c]
            if isinstance(oc, ex.Resting):
                rec.seen, rec.status = True, "resting"
                out.append(_Sent("live"))
            elif isinstance(oc, ex.Filled):
                rec.seen, rec.ended, rec.status = True, True, "filled"
                if role == "entry":
                    rec.filled = oc.total_sz
                out.append(_Sent("filled"))
            elif isinstance(oc, ex.Rejected):
                rec.ended, rec.status = True, f"rejected: {oc.message}"
                out.append(_Sent("rejected", oc.message))
            else:
                self._read(c)  # raises TransportUnknown: the caller winds down
                if not rec.seen:
                    out.append(_Sent("unknown", "not shown by orderStatus after a lost answer"))
                elif not rec.ended:
                    out.append(_Sent("live"))
                elif rec.status == "filled":
                    out.append(_Sent("filled"))
                else:
                    out.append(_Sent("rejected", f"reconciled as {rec.status}"))
                self.log.append(f"reconciled {c}: {out[-1]}")
        return out

    def _asset(self) -> int:
        """The market's asset id, read once: a cancel needs nothing else from the market (the sender re-checks the
        dex's index before new exposure), and a cancel should cost no market read."""
        if self._asset_id is None:
            self._market()
        assert self._asset_id is not None
        return self._asset_id

    def _market(self) -> Market:
        market = self.venue.market(self.plan.coin)
        self._asset_id, self._last_market = market.asset, market
        return market

    def _mkt(self) -> Market:
        """This step's market read, else the last one (after a status stop the market cannot be read again, and the
        wind-down still needs the lot size to bracket the position)."""
        return self._step_market or self._last_market or self._market()

    def _cancel(self, cloids: list[str]) -> list[str]:
        """Cancel by client id and return the venue's errors. A "success" ends a bracket leg; an entry is read back
        after its cancel (its last fills count), and any id whose cancel did not answer "success" is read back: an
        error is not a cancel."""
        cloids = [c for c in cloids if not self._orders[c].ended]
        if not cloids:
            return []
        action = l1sign.cancel_by_cloid_action([(self._asset(), c) for c in cloids])
        try:
            answers = ex.parse_cancel_answer(self.venue.send(action), len(cloids))
        except (ex.TransportUnknown, ex.VenueRefused) as exc:
            answers = [f"{type(exc).__name__}: {exc}"] * len(cloids)
        errors = []
        for c, err in zip(cloids, answers, strict=True):
            rec = self._orders[c]
            rec.cancel = "success" if err is None else "error"
            if err is None and rec.role != "entry":
                rec.ended, rec.status = True, "canceled"
                continue
            if err is not None:
                errors.append(err)
            self._read_soft(c)  # a lost read leaves it not read back; what follows (a bracket) still goes
        return errors

    def _cancel_legs(self, cloids: list[str]) -> None:
        """Cancel bracket legs the run no longer keeps, again while a cancel is lost or refused and the leg does not
        read back as ended, at most CANCEL_ATTEMPTS times; what is still live is named at the end."""
        for _ in range(CANCEL_ATTEMPTS):
            if not self._cancel(cloids):
                return
            cloids = [c for c in cloids if not self._orders[c].ended]
            if not cloids:
                return

    def _touch(self) -> tuple[Decimal, Decimal]:
        if self._step_touch is None:
            self._step_touch = self.venue.touch(self.plan.coin)
        return self._step_touch

    def _entry_price(self) -> Decimal:
        bid, ask = self._touch()
        return bid if self.plan.is_buy else ask

    # --- the bracket --------------------------------------------------------------------------------------------

    def _reference(self, entry_px: Decimal | None) -> Decimal:
        """What the bracket is planned against: the position's entry price; failing that, the last entry limit."""
        if entry_px is not None:
            return entry_px
        limits = [o.px for o in self._orders.values() if o.role == "entry" and o.px is not None and o.filled]
        if limits:
            return limits[-1]
        return self._mkt().mark_px

    def _planned(self, ref: Decimal) -> od.Bracket:
        tp = self.plan.bracket.tp
        if tp is not None and (why := od.leg_refusal("tp", tp, long=self.plan.is_buy, ref_px=ref)):
            if not self._tp_dropped:
                self._tp_dropped = True
                self.alert(
                    f"{self.plan.coin}: the take-profit is left out of the bracket ({why}, the position's entry "
                    "price); the stop-loss goes out alone"
                )
            tp = None
        return od.Bracket(tp=tp, sl=self.plan.bracket.sl)

    def _place_bracket(self, held: Decimal, entry_px: Decimal | None) -> bool:
        market = self._mkt()
        position = held if self.plan.is_buy else -held
        ref = self._reference(entry_px)
        try:
            action = od.position_bracket(
                market, position=position, entry_px=ref, bracket=self._planned(ref), builder=self.builder,
                cloid=self.cloid,
            )  # fmt: skip
        except od.PlanRefused as exc:
            return self._bracket_failed(f"bracket cannot be planned: {exc}", [])
        cloids = [c for c in ex.cloids_of(action) if c]
        self._pending_bracket = cloids  # an interrupt after the POST reads these back
        try:
            sent = self._send(action, "bracket")
        except REFUSED as exc:
            self._pending_bracket = None
            return self._bracket_failed(f"bracket refused: {exc}", [])
        self._pending_bracket = None
        if all(s.kind in ("live", "filled") for s in sent):  # a leg that filled at once has done its job
            self._adopt_bracket(cloids, held)
            self.log.append(f"bracket on {position}")
            return True
        live = [c for c, s in zip(cloids, sent, strict=True) if s.kind == "live"]
        unknown = [c for c, s in zip(cloids, sent, strict=True) if s.kind == "unknown"]
        why = "; ".join(s.message for s in sent if s.kind in ("rejected", "unknown"))
        # A leg whose answer was lost is cancelled with the rest when it cannot be the position's only stop: an older
        # bracket still covers it, or part of this one is confirmed and the retry places a whole one. Otherwise it is
        # kept, read every step and named (it may be live and the only stop).
        if unknown and (self._bracket is not None or live):
            live += unknown
        return self._bracket_failed(f"bracket rejected: {why}", live)

    def _adopt_bracket(self, cloids: list[str], size: Decimal) -> None:
        """Make a placed bracket the one kept, then cancel the one it replaces (new first, then the old: the
        position is never without a stop). The old legs stay recorded until each reads back as ended."""
        old = self._bracket
        self._bracket = (cloids, size)
        self._bracket_bought = self._bought()
        if old is not None:
            self._cancel_legs(old[0])

    def _retire_bracket(self) -> None:
        """The position is flat: the bracket's legs are cancelled (and read back if the cancel errs)."""
        if self._bracket is not None:
            legs = self._bracket[0]
            self._bracket = None
            self._cancel_legs(legs)

    def _check_fired(self, held: Decimal, entry_px: Decimal | None) -> bool:
        """A kept leg answered filled while the position is still there. When the entries bought more since that
        bracket was placed, the new fills are the position: a whole new bracket goes out now (the old one's legs
        are cancelled once it is placed). Otherwise the leg may not have been a stop at all: wait SETTLE_STEPS (the
        position may only lag the fill), sending nothing new meanwhile, then cancel what is left of that bracket and
        place a whole one. True while this holds the step."""
        fired = self._fired_legs() if held else []
        if not fired:
            self._fired_settle = 0
            return False
        if self._bought() > self._bracket_bought:
            self._fired_settle = 0
            self.log.append(f"bracket leg {', '.join(fired)} filled; new fills hold the position at {held}")
            self._place_bracket(held, entry_px)
            return True  # the step goes no further: the new bracket is read before the run goes on or ends
        if self._fired_settle < SETTLE_STEPS:
            self._fired_settle += 1
            self.log.append(
                f"bracket leg {', '.join(fired)} answered filled; the position still reads {held}"
            )
            return True
        self._fired_settle = 0
        assert self._bracket is not None
        legs = self._bracket[0]
        self._bracket = None
        self._bracket_failed(
            f"bracket leg {', '.join(fired)} answered filled, but the position still reads {held} after "
            f"{SETTLE_STEPS} steps",
            [c for c in legs if not self._orders[c].ended],
        )
        return True

    def _sync_bracket(self, held: Decimal, entry_px: Decimal | None) -> bool:
        """Size the bracket to the position: place one on a new position, replace it when the position grows or
        shrinks, cancel it when the position is flat. False when a bracket failure needs the step to stop here."""
        covered = Decimal(0) if self._bracket is None else self._bracket[1]
        if held == covered:
            return True
        if held == 0:
            self._retire_bracket()
            return True
        return self._place_bracket(held, entry_px)

    def _adopt_interrupted(self) -> None:
        """After an interrupt: a bracket whose POST may have landed before its answer was read is read back by
        client id, never resent blind. A whole live bracket is adopted; half of one stays recorded and is cancelled
        with the other loose ends (the wind-down then places a whole one)."""
        if self._pending_bracket is None:
            return
        cloids = self._pending_bracket
        self._pending_bracket = None
        for c in cloids:
            if not self._orders[c].ended:
                self._read(c)
        placed = [
            c
            for c in cloids
            if self._orders[c].seen and (not self._orders[c].ended or self._orders[c].status == "filled")
        ]
        self.log.append(
            f"reconciled an interrupted bracket: {len(placed)} of {len(cloids)} legs live or filled"
        )
        if len(placed) == len(cloids):
            self._adopt_bracket(cloids, self._orders[cloids[0]].size)

    def _bracket_failed(self, why: str, partial: list[str]) -> bool:
        self._failures += 1
        self.log.append(f"bracket failure {self._failures}: {why}")
        self._cancel(partial)  # half a bracket is cancelled; the retry places a whole one
        entry = self._current_entry()
        if entry is not None and self._orders[entry].seen:
            self._cancel([entry])
        self._no_more_entries = True
        if self._failures <= self.plan.bracket_retries:
            return False
        # The user's choice applies to the exposure without a stop: the whole position, or, when an older and
        # smaller bracket is still kept, the part above it (that bracket keeps covering the rest).
        held, _ = self._held()
        if self._unconfirmed_brackets():
            self._end_unconfirmed(why, held)
            return False
        kept = Decimal(0) if self._bracket is None else self._bracket[1]
        covered = min(kept, held)
        f = self.plan.on_bracket_failure
        if isinstance(f, HoldAndAlert):
            if not covered:
                what = f"the position of {held} is held without a bracket"
            elif held > covered:
                what = f"the bracket covers only {covered}; the part above it is held without one"
            else:
                # the whole position is under the kept bracket. This is NOT split into COVERED_WOUND_DOWN (7) the way
                # v1's watch is: `kept` is read from the ledger, not from a live read of the kept legs here (the
                # failing path runs _sync_bracket before _check_fired), so a stale kept row could claim cover that is
                # gone -- a false "protected" in the dangerous direction. peg stays
                # cautious at HELD_ALERT (5) until its failure path re-reads the kept legs; the split lives in v1,
                # which takes a final book read before it decides the code.
                what = f"the older bracket of {kept} stays on the position of {held}"
            self._finish(End.HELD_ALERT, f"{why}; {what} (your choice: hold and alert)")
            return False
        self._flatten(f.band_bps, why, keep=covered)
        return False

    def _end_unconfirmed(self, why: str, held: Decimal) -> None:
        """A bracket went out and its answer was lost: it may be the position's stop, so it is neither cancelled nor
        sent again blind, and the failure choice (a flatten under it) does not apply. A person looks."""
        self._finish(
            End.STOPPED,
            f"{why}; a bracket was sent for the position of {held} and is not confirmed (orderStatus has not shown "
            "it): it may be live; check the book",
        )

    def _flatten(self, band_bps: Decimal, why: str, *, keep: Decimal = Decimal(0)) -> None:
        """Reduce-only IOC for everything above `keep` (the size a kept bracket still covers)."""
        held, _ = self._held()
        excess = held - keep
        if excess <= 0:
            self._finish(
                End.FLATTENED if not keep else End.PARTIAL_BRACKETED, f"{why}; nothing uncovered to flatten"
            )
            return
        action = od.flatten(
            self._mkt(), position=excess if self.plan.is_buy else -excess, band_bps=band_bps,
            builder=self.builder, cloid=self.cloid,
        )  # fmt: skip
        refused = ""
        try:
            self._send(action, "flatten")
        except REFUSED as exc:  # the guard's exit band (around the oracle) or the kill switch
            refused = f"; the flatten was refused: {exc}"
            self.log.append(f"flatten refused: {exc}")
        left, _ = self._held()
        if left == 0:
            self._retire_bracket()
            self._finish(End.FLATTENED, f"{why}; flattened within {band_bps} bp")
        elif left == keep:
            self._finish(
                End.PARTIAL_BRACKETED,
                f"{why}; the uncovered {excess} flattened, {keep} stays under its bracket",
            )
        else:
            uncovered = f", {left - keep} of it without a bracket" if keep else ", without a bracket"
            self._finish(
                End.HELD_ALERT, f"{why}; {left} still held{uncovered}{refused or ' (outside the band?)'}"
            )

    # --- the entry ----------------------------------------------------------------------------------------------

    def _through_the_bracket(self, px: Decimal) -> str | None:
        """An entry at or through the stop (or the take-profit) would be bracketed by a stop that fires at once."""
        b, buy = self.plan.bracket, self.plan.is_buy
        assert b.sl is not None
        if (px <= b.sl.trigger_px) if buy else (px >= b.sl.trigger_px):
            return f"the touch {px} is at or through the stop-loss {b.sl.trigger_px}"
        if b.tp is not None and ((px >= b.tp.trigger_px) if buy else (px <= b.tp.trigger_px)):
            return f"the touch {px} is at or through the take-profit {b.tp.trigger_px}"
        return None

    def _place_entry(self, remaining: Decimal) -> None:
        market = self._mkt()
        px = self._entry_price()
        if (why := self._through_the_bracket(px)) is not None:
            self._no_more_entries = True
            self._stop_reason = f"no entry: {why}"
            self.log.append(self._stop_reason)
            return
        if remaining * px < od.MIN_NOTIONAL:  # a remainder the venue will not take: say so by name
            self._no_more_entries = True
            self._below_minimum = remaining
            self.log.append(f"remainder {remaining} is below the venue's minimum order value")
            return
        try:
            action = od.single_shot(
                market, is_buy=self.plan.is_buy, size=remaining, limit_px=px, tif="Alo", bracket=None,
                builder=self.builder, cloid=self.cloid,
            )  # fmt: skip
        except od.PlanRefused as exc:
            self._no_more_entries = True
            self._stop_reason = f"entry not placed: {exc}"
            self.log.append(self._stop_reason)
            return
        try:
            (s,) = self._send(action, "entry")
        except REFUSED as exc:  # the guard (session, gaps, a moved dex), the kill switch, or the venue
            self._no_more_entries = True
            self._stop_reason = f"entry refused: {exc}"
            self.log.append(self._stop_reason)
            return
        if s.kind in ("rejected", "unknown"):  # an answer the run cannot take at its word
            self._entry_doubt = s.message
        if s.kind == "rejected":
            self._reprices += 1  # a post-only that would cross is rejected; try again at the next touch
            self.log.append(f"entry rejected: {s.message}")
            said = s.message.lower()  # the English sentence, or the status name itself
            if "open interest" in said or any(name.lower() in said for name in OI_CAP):
                self._capped(s.message)

    def _work_entry(self, fills_seen: Decimal) -> None:
        """At most one entry is ever open. A new one goes out only when the last one reads back as ended."""
        c = self._current_entry()
        if c is not None:
            o = self._orders[c]
            if not o.seen:
                if o.unread >= UNREAD_STEPS:
                    self._no_more_entries = True
                    self._stop_reason = f"entry {c} was sent, its answer was lost, and orderStatus has not shown it in {o.unread} reads"
                return
            if self._no_more_entries:
                return
            cancelled = False
            if self._entry_price() != o.px and self._reprices < self.plan.max_reprices:
                self._reprices += 1
                self._cancel([c])
                cancelled = True
            if not o.ended:
                return  # resting, or its cancel has not read back yet
            if self._entry_fills() > fills_seen:
                return  # it filled more on its way out: bracket that on the next step first
            if cancelled:  # a fill can land while the cancel is on its way, and show on the position first
                before = self._peak
                self._held()
                if self._peak > before:
                    self.log.append(
                        f"the position reads {self._peak} after the cancel; orderStatus showed less"
                    )
                    return  # bracket it on the next step, then enter only what is left
        if self._no_more_entries or self.end is not None:
            return
        if self._entry_doubt is not None and not self._agrees():
            return
        remaining = self.plan.total_size - self._bought()
        if remaining > 0 and self._reprices <= self.plan.max_reprices:
            self._place_entry(remaining)

    def _agrees(self) -> bool:
        """After an error answer to an entry: a fresh open-orders read and position read must agree with the run's own
        account before another entry goes out. Every open order on the market is one the run sent and has not read
        back as ended; every entry it holds open is on the venue; the position is what its bracket covers. A read
        that fails holds the entry; an order it did not send holds every entry and, after UNREAD_STEPS, ends them."""
        try:
            live = self.venue.open_cloids(self.plan.coin)
            held, _ = self._held()
        except ex.TransportUnknown as exc:
            self.log.append(f"no entry: the reads after an entry error failed ({exc})")
            return False
        mine = set(self._open())
        strays = sorted((c for c in live if c not in mine), key=lambda c: c or "")
        if strays:
            self._stray_steps += 1
            names = ", ".join("an order without a client id" if c is None else c for c in strays)
            self.log.append(f"no entry: open on the market and not sent by this run: {names}")
            if self._stray_steps >= UNREAD_STEPS:
                self._no_more_entries = True
                self._stop_reason = f"open on the market and not sent by this run: {names}"
            return False
        self._stray_steps = 0
        gone = [c for c in self._open(role="entry") if c not in live]
        for c in gone:  # it ended unseen: read it back before anything new
            self._read_soft(c)
        covered = Decimal(0) if self._bracket is None else self._bracket[1]
        if gone or held != covered:
            self.log.append(f"no entry: the venue does not yet agree (position {held}, bracketed {covered})")
            return False
        self._entry_doubt = None
        return True

    # --- ending -------------------------------------------------------------------------------------------------

    def _due(self, fills: Decimal) -> tuple[End, str] | None:
        """How the run would end now, or None while it goes on."""
        if self._current_entry() is not None and not self._no_more_entries:
            return None
        total = self.plan.total_size
        partial = End.PARTIAL_BRACKETED if fills else End.STOPPED
        if fills >= total:
            return End.DONE, f"{fills} filled and bracketed"
        if self._below_minimum is not None:
            return partial, (
                f"the remainder of {self._below_minimum} is below the venue's minimum order value "
                f"({od.MIN_NOTIONAL} USD) and cannot be placed; {fills} of {total} filled"
                + (", under its bracket" if fills else "")
            )
        if self._no_more_entries:
            reason = f" ({self._stop_reason})" if self._stop_reason else ""
            if any(o.role == "entry" and not o.seen and not o.ended for o in self._orders.values()):
                return End.STOPPED, f"no further entry{reason}; what that entry filled is unknown"
            if not fills:
                return End.STOPPED, f"no further entry{reason}; nothing filled"
            return End.PARTIAL_BRACKETED, f"{fills} of {total} filled and bracketed; no further entry{reason}"
        if self._reprices > self.plan.max_reprices:
            return partial, "reprice limit reached"
        return None

    def _try_finish(self, due: tuple[End, str]) -> None:
        """End only with nothing loose: every other id read back as ended, the position read again and its bracket
        sized to it, the position caught up with the fills, and the kept bracket's legs live. Otherwise wait
        (cancelling loose ids again), at most SETTLE_STEPS steps."""
        held, px = self._held()  # a leg may have fired during this step
        covered = Decimal(0) if self._bracket is None else self._bracket[1]
        if held != covered:
            self._sync_bracket(held, px)
            return
        fills = self._entry_fills()
        loose = self._loose()
        if loose:
            self._cancel(loose)
            if self._entry_fills() > fills:
                return  # an entry filled more on its way out: bracket it first
            loose = self._loose()
        waiting = ""
        if loose:
            waiting = "ids sent are not read back as ended"
        elif held < fills:
            if self._bracket is not None:
                for c in self._bracket[0]:
                    if not self._orders[c].ended:
                        self._read(c)
            if not any(o.role == "bracket" and o.status == "filled" for o in self._orders.values()):
                waiting = f"the position reads {held}, but the entries filled {fills}"
        if not waiting and held and self._bracket is not None:
            for c in self._bracket[0]:
                if not self._orders[c].ended:
                    self._read(c)
            if self._check_fired(held, px):  # a leg answered filled, yet the position is still there
                return
            gone = [
                c for c in self._bracket[0] if self._orders[c].ended and self._orders[c].status != "filled"
            ]
            if gone:  # a leg the venue ended without a fill: the position needs a whole bracket again
                self.log.append(f"bracket legs ended without a fill: {gone}")
                legs = self._bracket[0]
                self._bracket = None
                self._cancel(legs)
                return
        if waiting:
            self._settle += 1
            if self._settle > SETTLE_STEPS:
                self._finish(End.STOPPED, f"{due[1]}; but after {SETTLE_STEPS} steps {waiting}")
            return
        end, why = due
        if end is End.DONE and held != fills:
            why = f"{fills} filled; the position is now {held}" + (", under its bracket" if held else "")
        self._finish(end, why)

    def expire(self, why: str) -> End:
        """End the run from outside (a time limit, the keyboard): the same wind-down as a set kill switch."""
        if self.end is not None:
            return self.end
        try:
            self._wind_down(why, stopping=False)
        except Exception as exc:
            self.error = exc
            self._finish(End.STOPPED, f"{why}; then {type(exc).__name__}: {exc}: check the book")
        assert self.end is not None
        return self.end

    def _unreplaced_fired(self, held: Decimal, replaced: list[str]) -> list[str]:
        """Kept legs, read back where they are not ended, that answered filled with the position still there and that
        the wind-down has not replaced yet."""
        if not held or self._bracket is None:
            return []
        for c in self._bracket[0]:
            if not self._orders[c].ended:
                self._read_soft(c)
        return [c for c in self._fired_legs() if c not in replaced]

    def _replace_fired(self, held: Decimal, replaced: list[str]) -> bool:
        """In the wind-down a kept leg that answered filled with the position still there is replaced at once by a
        whole bracket (a reduce-only stop on a position that turns out flat does no harm; a position without one
        might). The old legs are cancelled once the new bracket is placed."""
        fired = self._unreplaced_fired(held, replaced)
        if not fired:
            return False
        assert self._bracket is not None
        replaced += fired
        self.log.append(f"bracket leg {', '.join(fired)} answered filled with {held} held: a new bracket")
        self._bracket = (self._bracket[0], Decimal(0))  # covers nothing: the loop places a whole one
        return True

    def _wind_down(self, why: str, *, stopping: bool) -> None:
        """Cancel every entry not read back as ended, then read the position **after** the cancel: a fill can land
        while the cancel is on its way. The position gets a bracket sized to it, through the same path as any fill,
        so the user's failure choice applies; every other id not read back as ended is cancelled and read back; the
        end says what is held, whether it is bracketed, and names any id it could not read back. A position bracket
        passes a set kill switch; an entry, an IOC or a flatten does not."""
        self._no_more_entries = True
        self._adopt_interrupted()
        entries = self._open(role="entry")
        errors = self._cancel(entries)
        late = f" (the cancel answered: {'; '.join(errors)})" if errors else ""
        held, px = self._held()
        replaced: list[
            str
        ] = []  # kept legs that answered filled with the position still there, replaced here
        for _ in range(WIND_DOWN_PASSES):
            fills_read = self._entry_fills()
            self._replace_fired(held, replaced)  # it may not be a stop, and the wind-down cannot wait
            while self.end is None:
                covered = Decimal(0) if self._bracket is None else self._bracket[1]
                if held == covered:
                    break
                if held == 0:
                    self._retire_bracket()
                    break
                if self._place_bracket(held, px):  # bounded: past the retries, _bracket_failed ends the run
                    held, px = self._held()
                elif (
                    self.end is None and self._unconfirmed_brackets()
                ):  # never sent again blind, with no read between
                    self._end_unconfirmed(why, held)
            if self.end is not None:
                return
            loose = self._loose()
            if loose:
                self._cancel_legs(loose)
            grew = self._entry_fills() > fills_read  # an entry filled after the position was read
            if not grew and not self._unreplaced_fired(held, replaced):
                break
            held, px = self._held()  # read again, and bracket what is there now
        unread = [c for c in entries if not self._orders[c].ended]
        if not entries:
            entry = "no entry was resting"
        elif unread:
            entry = f"a cancel was sent for entry {', '.join(unread)}, not read back as ended"
        else:
            entry = "the entry is cancelled"
        what = f"read after the cancel: {held} held" + (", under its bracket" if held else ", nothing held")
        fills = self._entry_fills()
        if fired := self._unreplaced_fired(held, replaced):
            self._finish(
                End.STOPPED,
                f"{why}: {entry}{late}; read after the cancel: {held} held, but bracket leg {', '.join(fired)} "
                "answered filled: the position may have no stop; check the book",
            )
            return
        if held < fills and not any(
            o.role == "bracket" and o.status == "filled" for o in self._orders.values()
        ):
            self._finish(
                End.STOPPED,
                f"{why}: {entry}{late}; the entries filled {fills}, but the position reads {held}: the venue may not "
                "show the fill yet, and there is no bracket for the difference; check the book",
            )
            return
        if replaced:
            what += (
                f"; bracket leg {', '.join(replaced)} had answered filled with the position still there, so a new "
                "bracket went out in its place: check the book"
            )
        if stopping or replaced:
            self._finish(End.STOPPED, f"{why}: {entry}{late}; {what}")
        elif fills >= self.plan.total_size:
            self._finish(End.DONE, f"{fills} filled and bracketed")
        elif fills:
            self._finish(
                End.PARTIAL_BRACKETED,
                f"{why}: {entry}{late}; {what}, {fills} of {self.plan.total_size} filled",
            )
        else:
            self._finish(End.STOPPED, f"{why}; {entry}{late}; {what}")

    def _abort(self, exc: Exception) -> None:
        """A stop that is not a clean end: the same wind-down, so a filled position is bracketed and named."""
        self.error = exc
        label = f"{type(exc).__name__}: {exc}"
        why = (
            f"cannot confirm what the venue holds: {label}" if isinstance(exc, ex.TransportUnknown) else label
        )
        if self.end is not None:
            return
        try:
            self._wind_down(why, stopping=True)
        except Exception as exc2:
            self._finish(
                End.STOPPED,
                f"{why}; the wind-down failed too ({type(exc2).__name__}: {exc2}): check the book",
            )

    # --- one step -----------------------------------------------------------------------------------------------

    def step(self) -> End | None:
        if self.end is not None:
            return self.end
        try:
            self._step_market = self._step_touch = None
            # One market read a step: it feeds the status watch (a delisting or any flag change stops the run
            # even while the entry only rests), and the step's entry and bracket reuse it.
            self._step_market = self._market()
            for c in self._loose():  # the entry, old bracket legs, anything whose answer was lost
                self._read(c)
            stale = [c for c in self._loose() if self._orders[c].role == "bracket" and self._orders[c].seen]
            if stale:  # an old bracket whose cancel did not take: cancel it again before anything else
                self._cancel_legs(stale)
            fills = self._entry_fills()
            held, entry_px = self._held()
            if not self._sync_bracket(held, entry_px):
                return self.end
            if self.kill is not None and self.kill.is_set():
                self._wind_down("the kill switch is set", stopping=True)  # a cancel and a bracket pass it
                return self.end
            if self._check_fired(
                held, entry_px
            ):  # the stop may be gone: no new exposure until it is replaced
                return self.end
            self._work_entry(fills)
            due = self._due(self._bought())
            if due is not None and self.end is None:
                self._try_finish(due)
        except Exception as exc:  # nothing leaves step(): every stop goes through the wind-down, loudly
            self._abort(exc)
        return self.end
