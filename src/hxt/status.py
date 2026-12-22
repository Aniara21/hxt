"""Market status the tool acts on, and the venue's closed set of order statuses.

**Halts and settlements.** A deployer's `haltTrading` cancels every order and settles every position at the mark
price; the same action reopens the market. The venue documents no public field for it. In public reads it has
shown up as `isDelisted: true` on the market's universe row, set while the market was halted and cleared when it
reopened (a stock split: open interest went to zero, the mid disappeared, and the market reopened at a price
eight times lower). **That reading is observed, not documented.** So the tool treats it as strictly as it can:

- a watched market that reads `isDelisted: true` stops the tool;
- any change of the flag on a watched market, either way, stops the tool;
- a watched market that disappears from the universe, or changes its place in it, stops the tool;
- a stop is sticky: every later read raises until the user starts a new watch (`StatusWatch.restart` does not
  exist on purpose; a new instance is the restart, made by a person).

**Order statuses.** The venue's documented list is closed. A status outside it stops the tool. A status that says
the venue is settling a market (`delistedCanceled`) or that comes from a feature the tool never uses (vaults, spot)
also stops it. Statuses that say an open-interest cap is binding mark the market "no new exposure".
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field

from hxt.markets import Market


class StatusStop(RuntimeError):
    """The tool stops and a person decides. Nothing restarts it automatically."""


@dataclass
class StatusWatch:
    """Status of the markets the tool is working. Feed it every `metaAndAssetCtxs` read of their dex."""

    coins: frozenset[str]
    _seen: dict[str, tuple[bool, int]] = field(default_factory=dict)
    _stopped: str | None = None
    _asset_doubt: str | None = None

    def __post_init__(self) -> None:
        if not self.coins or not all(isinstance(c, str) and ":" in c for c in self.coins):
            raise ValueError("watch at least one deployer market by its full name (dex:COIN)")
        self.coins = frozenset(self.coins)

    @property
    def stopped(self) -> str | None:
        return self._stopped

    @property
    def asset_doubt(self) -> str | None:
        """Why the market's asset id is no longer the one read before (it left the universe or its slot moved):
        an order on the old id could land on another market."""
        return self._asset_doubt

    def has_seen(self, coin: str) -> bool:
        """Whether a read has recorded the market: one that was never there is not one that left."""
        return coin in self._seen

    def _stop(self, why: str, *, asset: bool = False) -> None:
        self._stopped = why
        if asset:
            self._asset_doubt = why
        raise StatusStop(why)

    def observe(self, markets: Mapping[str, Market]) -> None:
        """Raise `StatusStop` on anything listed in the module's docstring; otherwise record the read."""
        if self._stopped is not None:
            raise StatusStop(f"stopped earlier: {self._stopped}")
        for coin in sorted(self.coins):
            m = markets.get(coin)
            if m is None:
                self._stop(f"{coin} is no longer in its dex's universe", asset=True)
            before = self._seen.get(coin)
            if before is not None:
                was_delisted, was_index = before
                if m.index_in_meta != was_index:
                    self._stop(
                        f"{coin} moved from index {was_index} to {m.index_in_meta}; its asset id changed",
                        asset=True,
                    )
                if m.delisted != was_delisted:
                    self._stop(
                        f"{coin}: isDelisted changed from {was_delisted} to {m.delisted} (read as a deployer halt "
                        "and settlement; restart by hand once you have checked the market)"
                    )
            if m.delisted:
                self._stop(f"{coin} reads isDelisted: true (halted or settled by its deployer, or delisted)")
            self._seen[coin] = (m.delisted, m.index_in_meta)


OPEN = "open"
FILLED = "filled"
TRIGGERED = "triggered"
CANCELED = "canceled"
REJECTED = "rejected"

#: The venue's order statuses (info endpoint, "Order status"), each with its class.
ORDER_STATUSES: Mapping[str, str] = {
    "open": OPEN,
    "filled": FILLED,
    "canceled": CANCELED,
    "triggered": TRIGGERED,
    "rejected": REJECTED,
    "marginCanceled": CANCELED,
    "vaultWithdrawalCanceled": CANCELED,
    "openInterestCapCanceled": CANCELED,
    "selfTradeCanceled": CANCELED,
    "reduceOnlyCanceled": CANCELED,
    "siblingFilledCanceled": CANCELED,
    "delistedCanceled": CANCELED,
    "liquidatedCanceled": CANCELED,
    "scheduledCancel": CANCELED,
    "tickRejected": REJECTED,
    "minTradeNtlRejected": REJECTED,
    "perpMarginRejected": REJECTED,
    "reduceOnlyRejected": REJECTED,
    "badAloPxRejected": REJECTED,
    "iocCancelRejected": REJECTED,
    "badTriggerPxRejected": REJECTED,
    "marketOrderNoLiquidityRejected": REJECTED,
    "positionIncreaseAtOpenInterestCapRejected": REJECTED,
    "positionFlipAtOpenInterestCapRejected": REJECTED,
    "tooAggressiveAtOpenInterestCapRejected": REJECTED,
    "openInterestIncreaseRejected": REJECTED,
    "insufficientSpotBalanceRejected": REJECTED,
    "oracleRejected": REJECTED,
    "perpMaxPositionRejected": REJECTED,
}

#: Statuses that stop the tool: a settlement, a liquidation, or a feature the tool never uses.
STOPPING = frozenset(
    {"delistedCanceled", "liquidatedCanceled", "vaultWithdrawalCanceled", "insufficientSpotBalanceRejected"}
)
#: Statuses that say an open-interest cap binds: no new exposure on that market until the user says otherwise.
OI_CAP = frozenset(
    {
        "openInterestCapCanceled",
        "positionIncreaseAtOpenInterestCapRejected",
        "positionFlipAtOpenInterestCapRejected",
        "tooAggressiveAtOpenInterestCapRejected",
        "openInterestIncreaseRejected",
    }
)
TERMINAL = frozenset(s for s, c in ORDER_STATUSES.items() if c in (FILLED, CANCELED, REJECTED))


@dataclass(frozen=True)
class OrderStatus:
    status: str
    kind: str
    terminal: bool
    no_new_exposure: bool


def classify(status: object) -> OrderStatus:
    """One order status → its class. An unknown status, or one in `STOPPING`, raises `StatusStop`."""
    if not isinstance(status, str) or status not in ORDER_STATUSES:
        raise StatusStop(f"order status {status!r} is not in the venue's documented list")
    if status in STOPPING:
        raise StatusStop(f"order status {status!r}: the tool stops and a person looks")
    return OrderStatus(
        status=status,
        kind=ORDER_STATUSES[status],
        terminal=status in TERMINAL,
        no_new_exposure=status in OI_CAP,
    )


def check_known(statuses: Iterable[object]) -> None:
    for s in statuses:
        classify(s)
