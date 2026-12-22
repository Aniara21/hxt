"""The only path to `POST /exchange`, and the live venue the pegged entry runs against.

One action is not the agent's: `post_builder_approval` posts a fee approval the user's own wallet signed, and nothing
else. Every other action passes, in this order and inside `Sender.send`, the one function that POSTs them: the action schema
(`l1sign.check_action`); the kill switch (`killswitch.py` says what passes it); for an order action, the guard on
each **limit** order in it (`guard_action`), on a market, a session and a position `Sender.send` reads itself in
the same call; then a fresh nonce, the agent key's signature, and one POST. Nothing is retried here: an error, a timeout, a non-200 or a
non-JSON answer is `TransportUnknown`, and the caller reconciles by `orderStatus` before it acts again.

The guard does not apply to the take-profit and stop-loss children of a bracket: they sit away from the price by
design and can only reduce (the schema requires them reduce-only). It applies to every entry and every flatten. A
**position bracket** (`killswitch.is_position_bracket`: reduce-only triggers only) therefore has nothing for the guard
to check, and the sender reads nothing for it: it goes out even when the market can no longer be read (a status stop),
because it can only close a position that is already open.

Before an order action that adds exposure (any order in it not reduce-only), the sender also re-reads `perpDexs`
and refuses if the dex has moved from the index the run started with (every asset id would then name another
market). It does so at most once every `DEX_CHECK_S` seconds: 20 weight, at most 40 a minute at the default.
Exchange actions themselves are not counted in the info budget: the venue limits them separately.

A `Sender` exists only when the configuration says `live = true` **and** the command line says `--live`; without
both the tool prints what it would send and sends nothing.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Protocol

import httpx

from hxt import exchange as ex
from hxt import l1sign, markets, usersign
from hxt.guard import Decision, GuardLimits, GuardRefused, Intent, check
from hxt.info import USER_AGENT, InfoStop
from hxt.keys import AgentKey
from hxt.killswitch import KillSwitch, is_position_bracket
from hxt.markets import Market
from hxt.nonce import NonceSource
from hxt.sessions import Phase
from hxt.status import StatusStop, StatusWatch
from hxt.wire import SignRefused

MAINNET_EXCHANGE = "https://api.hyperliquid.xyz/exchange"
TESTNET_EXCHANGE = "https://api.hyperliquid-testnet.xyz/exchange"
SENDABLE = frozenset({"order", "cancel", "cancelByCloid", "scheduleCancel", "updateLeverage"})
#: Seconds between `perpDexs` re-reads before new exposure (20 weight each: at most 40 a minute).
DEX_CHECK_S = 30.0


def max_builder_fee_request(user: str, builder: str) -> dict[str, Any]:
    return {"type": "maxBuilderFee", "user": user, "builder": builder}


def guard_action(
    action: Mapping[str, Any],
    *,
    limits: GuardLimits,
    market: Market,
    phase: Phase,
    position: Decimal,
    closing: bool = False,
) -> list[Decision]:
    """The guard on every limit order of an order action; trigger children are exempt (they only reduce)."""
    if action.get("type") != "order":
        return []
    out = []
    for o in action["orders"]:
        if o["a"] != market.asset:
            raise GuardRefused(f"order for asset {o['a']} checked against {market.coin} ({market.asset})")
        if "trigger" in o["t"]:
            continue
        intent = Intent(
            coin=market.coin, is_buy=o["b"], size=Decimal(o["s"]), limit_px=Decimal(o["p"]), position=position
        )
        d = check(limits, intent, market, phase, closing=closing)
        if d.reduce_only != o["r"]:
            raise GuardRefused(
                f"{market.coin}: the order {'reduces' if d.reduce_only else 'adds exposure'} but is "
                f"{'' if o['r'] else 'not '}marked reduce-only"
            )
        out.append(d)
    return out


class Reads(Protocol):
    """What the posting path reads, fresh, before it guards an order action."""

    def market_by_asset(self, asset: int) -> Market: ...  # raises GuardRefused when the dex does not list it
    def position(self, coin: str) -> Decimal: ...
    def phase(self, coin: str) -> Phase: ...
    def check_dex(self) -> None: ...  # raises markets.VenueChanged when the dex has moved
    def asset_doubt(self) -> str | None: ...  # why the asset ids read so far may now name another market


@dataclass
class Sender:
    """The one function that POSTs to `/exchange`. It runs the guard itself, for the exact orders it is about to
    sign, on a market, a position and a session it reads itself in the same call: a caller cannot skip the guard
    or hand it stale inputs, because it supplies neither."""

    key: AgentKey
    nonces: NonceSource
    kill: KillSwitch
    mainnet: bool
    limits: GuardLimits
    reads: Reads
    transport: httpx.BaseTransport | None = None
    timeout_s: float = 10.0
    closing: bool = False  # `hxt close` only: see `guard.check`

    def __post_init__(self) -> None:
        self.url = MAINNET_EXCHANGE if self.mainnet else TESTNET_EXCHANGE
        self.last_expires_after = 0
        self._client = httpx.Client(
            transport=self.transport,
            timeout=self.timeout_s,
            headers={"User-Agent": USER_AGENT, "Content-Type": "application/json"},
            follow_redirects=False,
        )

    def _guard(self, action: dict[str, Any]) -> list[Decision]:
        assets = {o["a"] for o in action["orders"]}
        if len(assets) != 1:
            raise GuardRefused(
                f"an order action must be for one market; this one names assets {sorted(assets)}"
            )
        if is_position_bracket(action):
            # Reduce-only triggers only: the guard checks none of them, so the market is not read (after a status
            # stop it cannot be). The dex is re-checked, at most every DEX_CHECK_S, so a stop sent long after the
            # last check does not go out on an asset id the dex has moved away from; a read that fails does not hold
            # the stop back, a dex that moved refuses it.
            try:
                self.reads.check_dex()
            except (InfoStop, ex.TransportUnknown, markets.VenueChanged):
                if (doubt := self.reads.asset_doubt()) is not None:
                    raise GuardRefused(
                        f"the market's asset id is in doubt ({doubt}): nothing more is sent on it; check the book"
                    ) from None
            return []
        try:
            if any(not o["r"] for o in action["orders"]):  # new exposure: the dex must still be where it was
                self.reads.check_dex()
            market = self.reads.market_by_asset(assets.pop())
            phase = self.reads.phase(market.coin)
            position = self.reads.position(market.coin)
        except (InfoStop, ex.TransportUnknown, markets.VenueChanged, StatusStop) as exc:
            raise GuardRefused(
                f"the guard could not read the market, the session or the position: {exc}"
            ) from exc
        return guard_action(
            action, limits=self.limits, market=market, phase=phase, position=position, closing=self.closing
        )

    def send(self, action: dict[str, Any], *, expires_in_ms: int | None = None) -> Any:
        """Post one action. Before the POST, and in this order: the schema, the kill switch, and for an order
        action the guard. A refusal by any of them is definite: nothing was sent. With `expires_in_ms`, the action
        carries expiresAfter = its nonce + that, signed in: the venue rejects it after that time (v1 sends every
        action with one). `last_expires_after` keeps it, set before the POST."""
        if action.get("type") not in SENDABLE:
            raise SignRefused(f"{action.get('type')!r} is not an action this tool sends")
        l1sign.check_action(action)
        self.kill.check(action)
        if action["type"] == "order":
            if (
                doubt := self.reads.asset_doubt()
            ) is not None:  # no read: the doubt was recorded when it arose
                raise GuardRefused(
                    f"the market's asset id is in doubt ({doubt}): nothing more is sent on it; check the book"
                )
            self._guard(action)
        nonce = self.nonces.next()
        expires_after = None if expires_in_ms is None else nonce + expires_in_ms
        signature = self.key.sign_l1(action, nonce, is_mainnet=self.mainnet, expires_after=expires_after)
        if expires_after is not None:
            self.last_expires_after = expires_after
        payload = {
            "action": action,
            "nonce": nonce,
            "signature": signature,
            "vaultAddress": None,
            "expiresAfter": expires_after,
        }
        try:
            r = self._client.post(self.url, content=json.dumps(payload))
        except httpx.HTTPError as exc:
            raise ex.TransportUnknown(f"{type(exc).__name__} on {action['type']}") from exc
        if r.status_code != 200:
            raise ex.TransportUnknown(f"HTTP {r.status_code} on {action['type']}")
        try:
            return r.json()
        except ValueError as exc:
            raise ex.TransportUnknown(f"{action['type']}: the answer is not JSON") from exc

    def close(self) -> None:
        self._client.close()


def post_builder_approval(
    typed: Mapping[str, Any],
    signature: Mapping[str, Any],
    account: str,
    *,
    mainnet: bool,
    transport: httpx.BaseTransport | None = None,
    timeout_s: float = 10.0,
) -> None:
    """Post one `ApproveBuilderFee` the account's own wallet signed. Anything else is refused before the POST. Returns
    when the venue accepts it; `VenueRefused` carries the venue's words; any other answer is `TransportUnknown`."""
    if typed.get("primaryType") != usersign.APPROVE_BUILDER_FEE:
        raise SignRefused("only a builder-fee approval is posted this way")
    usersign.check_signed(typed, signature, account)
    action = typed["message"]
    if action["hyperliquidChain"] != ("Mainnet" if mainnet else "Testnet"):
        raise SignRefused(
            f"the approval was signed for {action['hyperliquidChain']}: not posting it elsewhere"
        )
    payload = {"action": dict(action), "nonce": action["nonce"], "signature": dict(signature)}
    try:
        with httpx.Client(
            transport=transport,
            timeout=timeout_s,
            headers={"User-Agent": USER_AGENT, "Content-Type": "application/json"},
            follow_redirects=False,
        ) as client:
            r = client.post(MAINNET_EXCHANGE if mainnet else TESTNET_EXCHANGE, content=json.dumps(payload))
    except httpx.HTTPError as exc:
        raise ex.TransportUnknown(f"{type(exc).__name__} on the approval") from exc
    if r.status_code != 200:
        raise ex.TransportUnknown(f"HTTP {r.status_code} on the approval")
    try:
        answer = r.json()
    except ValueError as exc:
        raise ex.TransportUnknown("the answer to the approval is not JSON") from exc
    if isinstance(answer, Mapping) and answer.get("status") == "err":
        raise ex.VenueRefused(str(answer.get("response"))[:300])
    if answer != {"status": "ok", "response": {"type": "default"}}:
        raise ex.TransportUnknown(f"the answer to the approval has another shape: {str(answer)[:100]}")


def _dec(v: Any, what: str) -> Decimal:
    try:
        d = Decimal(v) if isinstance(v, str) else None
    except InvalidOperation:
        d = None
    if d is None or not d.is_finite():
        raise ex.TransportUnknown(f"{what}: not a decimal string: {v!r}")
    return d


def parse_position(state: Any, coin: str) -> Decimal:
    """`clearinghouseState` (with `dex`) → the signed size held on `coin`, zero when none."""
    if not isinstance(state, Mapping) or not isinstance(state.get("assetPositions"), list):
        raise ex.TransportUnknown("clearinghouseState: unexpected shape")
    held = [
        p["position"]
        for p in state["assetPositions"]
        if isinstance(p, Mapping)
        and isinstance(p.get("position"), Mapping)
        and p["position"].get("coin") == coin
    ]
    if len(held) > 1:
        raise ex.TransportUnknown(f"clearinghouseState: {coin} listed {len(held)} times")
    return _dec(held[0].get("szi"), "szi") if held else Decimal(0)


def parse_held(state: Any, coin: str) -> tuple[Decimal, Decimal | None]:
    """`clearinghouseState` (with `dex`) → the signed size held on `coin` and its entry price (None when flat)."""
    size = parse_position(state, coin)
    if not size:
        return size, None
    (p,) = [p["position"] for p in state["assetPositions"] if p["position"].get("coin") == coin]
    return size, _dec(p.get("entryPx"), "entryPx")


def parse_open_cloids(answer: Any, coin: str) -> set[str | None]:
    """`frontendOpenOrders` (with `dex`) → the client ids of the orders open on `coin`, trigger orders included; None
    for an open order that has none (placed by hand, or by another tool)."""
    if not isinstance(answer, list):
        raise ex.TransportUnknown(f"frontendOpenOrders: not a list: {str(answer)[:100]}")
    out: set[str | None] = set()
    for o in answer:
        if not isinstance(o, dict) or not isinstance(o.get("coin"), str):
            raise ex.TransportUnknown(f"frontendOpenOrders: an order without a coin: {str(o)[:100]}")
        if o["coin"] != coin:
            continue
        c = o.get("cloid")
        if c is not None and not isinstance(c, str):
            raise ex.TransportUnknown(f"frontendOpenOrders: a cloid that is not text: {str(o)[:100]}")
        out.add(c)
    return out


def parse_max_builder_fee(answer: Any) -> int:
    """`maxBuilderFee` → what the user approved the builder for, in tenths of a basis point (0 when not approved)."""
    if type(answer) is not int or answer < 0:
        raise ex.TransportUnknown(f"maxBuilderFee: not a non-negative integer: {str(answer)[:100]}")
    return answer


def parse_touch(book: Any, coin: str) -> tuple[Decimal, Decimal]:
    """`l2Book` → (best bid, best ask). An empty side is not a touch: the caller does not quote."""
    try:
        if book["coin"] != coin:
            raise ex.TransportUnknown(f"l2Book for {book['coin']}, asked {coin}")
        bids, asks = book["levels"]
        bid, ask = _dec(bids[0]["px"], "bid"), _dec(asks[0]["px"], "ask")
    except (KeyError, TypeError, ValueError, IndexError) as exc:
        raise ex.TransportUnknown(f"l2Book {coin}: no two-sided touch") from exc
    if not bid < ask:
        raise ex.TransportUnknown(f"l2Book {coin}: crossed or locked ({bid} / {ask})")
    return bid, ask


@dataclass
class InfoReads:
    """`Reads` over the venue's `/info`, for one account on one deployer dex."""

    info: Any  # InfoClient, or anything with its post()
    account: str
    dex: str
    perp_dex_index: int
    phase_of: Callable[[str], Phase]
    watch: StatusWatch | None = None  # fed every read: a delisting or any flag change stops the tool
    clock: Callable[[], float] | None = None  # for the dex re-check's cadence; None: every time
    dex_checked_at: float | None = None  # when perpDexs was last read (the session's own read counts)
    dex_moved: str | None = (
        None  # set when a re-check finds the dex moved: every asset id read before is in doubt
    )

    def asset_doubt(self) -> str | None:
        """Why an order on an asset id read earlier could land on another market, or None."""
        if self.dex_moved is not None:
            return self.dex_moved
        return None if self.watch is None else self.watch.asset_doubt

    def check_dex(self) -> None:
        """Re-read `perpDexs` and refuse if the dex moved from `perp_dex_index`; at most every `DEX_CHECK_S` s."""
        now = self.clock() if self.clock is not None else None
        if now is not None and self.dex_checked_at is not None and now - self.dex_checked_at < DEX_CHECK_S:
            return
        try:
            markets.dex_index(
                self.info.post(markets.perp_dexs_request()), self.dex, pinned=self.perp_dex_index
            )
        except markets.VenueChanged as exc:
            moved = "moved from" in str(exc) or "no dex" in str(
                exc
            )  # not a malformed answer: the index changed
            if moved:
                self.dex_moved = str(exc)
            raise
        self.dex_checked_at = now

    def markets(self) -> dict[str, Market]:
        body = self.info.post(markets.meta_and_ctxs_request(self.dex))
        by_name = markets.parse_meta_and_ctxs(body, self.dex, self.perp_dex_index)
        if self.watch is not None:
            for coin in sorted(self.watch.coins):
                if coin not in by_name and not self.watch.has_seen(
                    coin
                ):  # never listed: a refusal, not a stop
                    raise GuardRefused(f"{coin} is not listed on {self.dex}")
            self.watch.observe(by_name)
        return by_name

    def market(self, coin: str) -> Market:
        by_name = self.markets()
        if coin not in by_name:
            raise GuardRefused(f"{coin} is not listed on {self.dex}")
        return by_name[coin]

    def market_by_asset(self, asset: int) -> Market:
        found = [m for m in self.markets().values() if m.asset == asset]
        if not found:
            raise GuardRefused(f"asset {asset} is not listed on {self.dex}")
        return found[0]

    def position(self, coin: str) -> Decimal:
        return parse_position(
            self.info.post({"type": "clearinghouseState", "user": self.account, "dex": self.dex}), coin
        )

    def held(self, coin: str) -> tuple[Decimal, Decimal | None]:
        return parse_held(
            self.info.post({"type": "clearinghouseState", "user": self.account, "dex": self.dex}), coin
        )

    def open_cloids(self, coin: str) -> set[str | None]:
        return parse_open_cloids(
            self.info.post({"type": "frontendOpenOrders", "user": self.account, "dex": self.dex}), coin
        )

    def open_orders(self, coin: str) -> Any:
        """`frontendOpenOrders` as the venue answers it (v1 parses it: `v1.parse_open_orders`)."""
        return self.info.post({"type": "frontendOpenOrders", "user": self.account, "dex": self.dex})

    def venue_time_ms(self, coin: str) -> int:
        """The venue's clock: `l2Book`'s `time` (2 weight)."""
        book = self.info.post({"type": "l2Book", "coin": coin})
        t = book.get("time") if isinstance(book, Mapping) else None
        if type(t) is not int or t <= 0:
            raise ex.TransportUnknown(f"l2Book {coin}: no time in the answer")
        return t

    def max_builder_fee(self, builder: str) -> int:
        return parse_max_builder_fee(self.info.post(max_builder_fee_request(self.account, builder)))

    def phase(self, coin: str) -> Phase:
        return self.phase_of(coin)

    def touch(self, coin: str) -> tuple[Decimal, Decimal]:
        return parse_touch(self.info.post({"type": "l2Book", "coin": coin}), coin)

    def order_state(self, cloid: str) -> ex.OrderState | None:
        return ex.parse_order_status(self.info.post(ex.order_status_request(self.account, cloid)))


@dataclass
class LiveVenue:
    """The `peg.Venue` the pegged entry runs against: reads by `/info`, writes through the `Sender`, which guards."""

    reads: InfoReads
    sender: Sender

    def market(self, coin: str) -> Market:
        return self.reads.market(coin)

    def held(self, coin: str) -> tuple[Decimal, Decimal | None]:
        return self.reads.held(coin)

    def touch(self, coin: str) -> tuple[Decimal, Decimal]:
        return self.reads.touch(coin)

    def order_state(self, cloid: str) -> ex.OrderState | None:
        return self.reads.order_state(cloid)

    def asset_doubt(self) -> str | None:
        return self.reads.asset_doubt()

    def open_cloids(self, coin: str) -> set[str | None]:
        return self.reads.open_cloids(coin)

    def send(self, action: dict[str, Any]) -> Any:
        return self.sender.send(action)


@dataclass
class LiveV1:
    """The `v1.Venue` the v1 commands run against: reads by `/info`, every send through the `Sender` (which runs the
    schema, the kill switch and the guard), made only when a command first sends."""

    reads: InfoReads
    make_sender: Callable[[], Sender]
    kill: KillSwitch
    now_ms: Callable[[], int]
    sleep: Callable[[float], None]
    _sender: Sender | None = None

    def market(self, coin: str) -> Market:
        return self.reads.market(coin)

    def held(self, coin: str) -> tuple[Decimal, Decimal | None]:
        return self.reads.held(coin)

    def open_orders(self, coin: str) -> Any:
        return self.reads.open_orders(coin)

    def order_state(self, cloid: str) -> ex.OrderState | None:
        return self.reads.order_state(cloid)

    def venue_time_ms(self, coin: str) -> int:
        return self.reads.venue_time_ms(coin)

    def kill_set(self) -> bool:
        return self.kill.is_set()

    def send(self, action: dict[str, Any], expires_in_ms: int) -> Any:
        if self._sender is None:
            self._sender = self.make_sender()
        return self._sender.send(action, expires_in_ms=expires_in_ms)

    def last_expires_after(self) -> int:
        return 0 if self._sender is None else self._sender.last_expires_after
