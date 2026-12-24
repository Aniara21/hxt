"""The oracle-to-mark guard and the reduce-only off-hours mode: the last check before an order is built.

**The gap.** A deployer market has an oracle (the deployer's price of the underlying) and a mark (the venue's price
of the perpetual, which fires every TP/SL trigger). When the underlying is closed the oracle follows the deployer's
internal pricing and the two can drift apart; an order placed then can fill far from any external price. The guard
refuses an order that adds exposure when:

- the mark is further from the oracle than `max_mark_gap_bps`, or
- the order's limit price is further from the oracle than `max_limit_gap_bps`.

An order that only reduces is never refused for the mark gap (refusing it could trap the user in a position), but
its limit must lie within `max_exit_band_bps` of the oracle, so a mistyped exit cannot sweep the book.

**Off hours.** New exposure is allowed only in the session phases the user lists (`allowed_phases`, default: the
regular session alone). In any other phase, including `unknown`, the guard allows only orders that reduce.

**It never widens itself.** The limits are read once, from the user's configuration, into a frozen object. No code
path in the package changes them after that (a test reads every module to check it); to change a limit the user
edits the configuration and starts the tool again.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from hxt.markets import Market
from hxt.sessions import CLASSES, Phase

BPS = Decimal(10_000)
#: The largest limit a configuration may set. Above it the guard would not be a guard.
CEILING_BPS = Decimal(1_000)


class GuardRefused(ValueError):
    """The guard refused an order. The reason says which limit and by how much."""


@dataclass(frozen=True, slots=True)
class GuardLimits:
    max_mark_gap_bps: Decimal
    max_limit_gap_bps: Decimal
    max_exit_band_bps: Decimal
    allowed_phases: frozenset[Phase] = frozenset({Phase.REGULAR})

    def __post_init__(self) -> None:
        for name in ("max_mark_gap_bps", "max_limit_gap_bps", "max_exit_band_bps"):
            v = getattr(self, name)
            if not isinstance(v, Decimal) or not v.is_finite() or not (0 < v <= CEILING_BPS):
                raise ValueError(f"{name} must be a Decimal in (0, {CEILING_BPS}] basis points, got {v!r}")
        phases = self.allowed_phases
        if not isinstance(phases, frozenset) or not all(isinstance(p, Phase) for p in phases):
            raise ValueError("allowed_phases must be a frozenset of Phase")
        if Phase.UNKNOWN in phases:
            raise ValueError("new exposure in an unknown session cannot be allowed")


@dataclass(frozen=True, slots=True)
class Intent:
    """What the user asks for, before any wire encoding: a side, a size, a limit price, and the signed position
    the account holds on that market now (positive long, negative short)."""

    coin: str
    is_buy: bool
    size: Decimal
    limit_px: Decimal
    position: Decimal

    def __post_init__(self) -> None:
        for name in ("size", "limit_px"):
            v = getattr(self, name)
            if not isinstance(v, Decimal) or not v.is_finite() or v <= 0:
                raise ValueError(f"{name} must be a positive Decimal, got {v!r}")
        if not isinstance(self.position, Decimal) or not self.position.is_finite():
            raise ValueError(f"position must be a finite Decimal, got {self.position!r}")

    @property
    def reduces(self) -> bool:
        """True when the order can only bring the position toward zero: opposite side, no larger than it."""
        return self.opposite and self.size <= abs(self.position)

    @property
    def opposite(self) -> bool:
        """On the side that closes the position held now, whatever the size."""
        return (self.position > 0 and not self.is_buy) or (self.position < 0 and self.is_buy)


def gap_bps(px: Decimal, oracle: Decimal) -> Decimal:
    return abs(px - oracle) / oracle * BPS


@dataclass(frozen=True, slots=True)
class Decision:
    reduce_only: bool
    mark_gap_bps: Decimal
    limit_gap_bps: Decimal
    phase: Phase


def declare_hint(coin: str) -> str:
    """The one line a user needs when the shipped session table does not class a market."""
    return (
        f". The shipped session table does not class {coin}: if you know its underlying's hours, declare them in "
        f'the configuration\'s [sessions] table, e.g. "{coin}" = "us_24_5" (one of {", ".join(sorted(CLASSES))})'
    )


def check(
    limits: GuardLimits, intent: Intent, market: Market, phase: Phase, *, closing: bool = False
) -> Decision:
    """Allow the order (returning what was measured) or raise `GuardRefused`. An allowed order that reduces is
    sent reduce-only, so the venue refuses it too if the position has changed meanwhile.

    `closing` is `hxt close` alone: a refusal there keeps the user in a position they asked to leave. Its limit is
    measured from the oracle or, when the book's mid confirms it, from the mark if that is nearer (off hours a market
    leaves its oracle; a mark alone could be wrong), and it may be larger than a position that shrank since it was sized: it is reduce-only, so it cannot flip. It never opens."""
    if intent.coin != market.coin:
        raise GuardRefused(f"intent for {intent.coin} checked against {market.coin}")
    if market.delisted:
        raise GuardRefused(f"{market.coin} is delisted or halted by its deployer")
    if not isinstance(phase, Phase):
        raise GuardRefused(f"not a session phase: {phase!r}")
    mark_gap = gap_bps(market.mark_px, market.oracle_px)
    limit_gap = gap_bps(intent.limit_px, market.oracle_px)
    if closing:
        if not intent.opposite:
            raise GuardRefused(
                f"{market.coin}: position {intent.position} has nothing for this order to close"
            )
        mid = market.mid_px
        if mid is not None and gap_bps(market.mark_px, mid) <= limits.max_exit_band_bps:
            limit_gap = min(limit_gap, gap_bps(intent.limit_px, market.mark_px))
        if limit_gap > limits.max_exit_band_bps:
            raise GuardRefused(
                f"{market.coin}: exit limit {intent.limit_px} is more than {limits.max_exit_band_bps} bp from the "
                f"oracle {market.oracle_px}, and the book's mid ({mid}) does not confirm the mark {market.mark_px}: "
                f"run it again, or close on the venue's own page"
            )
    if intent.reduces or closing:
        if limit_gap > limits.max_exit_band_bps:
            raise GuardRefused(
                f"{market.coin}: exit limit {intent.limit_px} is {limit_gap:.1f} bp from the oracle "
                f"{market.oracle_px}; the exit band is {limits.max_exit_band_bps} bp"
            )
        return Decision(reduce_only=True, mark_gap_bps=mark_gap, limit_gap_bps=limit_gap, phase=phase)
    if phase not in limits.allowed_phases:
        raise GuardRefused(
            f"{market.coin}: the session is {phase.value}; new exposure is allowed only in "
            f"{sorted(p.value for p in limits.allowed_phases)} (reduce-only mode)"
            + (declare_hint(market.coin) if phase is Phase.UNKNOWN else "")
        )
    if not market.quotable:
        raise GuardRefused(f"{market.coin}: no book on one side (the venue reports no mid)")
    if mark_gap > limits.max_mark_gap_bps:
        raise GuardRefused(
            f"{market.coin}: mark {market.mark_px} is {mark_gap:.1f} bp from the oracle {market.oracle_px}; "
            f"the most allowed is {limits.max_mark_gap_bps} bp (max_mark_gap_bps)"
        )
    if limit_gap > limits.max_limit_gap_bps:
        raise GuardRefused(
            f"{market.coin}: limit {intent.limit_px} is {limit_gap:.1f} bp from the oracle {market.oracle_px}; "
            f"the most allowed is {limits.max_limit_gap_bps} bp (max_limit_gap_bps)"
        )
    return Decision(reduce_only=False, mark_gap_bps=mark_gap, limit_gap_bps=limit_gap, phase=phase)
