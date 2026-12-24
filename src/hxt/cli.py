"""The command line. Every command that reads the configuration prints which orders carry the builder fee. No order is
sent unless the configuration says live = true and the command line says --live; otherwise the command reads what it
needs from the venue, runs the guard, and prints the action it would send. approve-builder is separate: it sends the
approval you sign in your wallet, whatever live says.

    hxt check   --config hxt.toml
    hxt order   --config hxt.toml --coin xyz:TSLA --buy --size 1 --limit 353.70 --tp 370 --sl 340:338 [--live]
    hxt peg     --config hxt.toml --coin xyz:TSLA --buy --size 2 --tp 370 --sl 340:338 [--live]
    hxt markets --config hxt.toml --dex xyz
    hxt approve-builder --config hxt.toml

Exit codes: 0 done; 2 refused before anything was sent (the guard, the configuration, the kill switch); 3 a pegged
entry ended partly filled and bracketed; 4 it flattened after a bracket failure; 5 it holds a position with no live
whole-position stop (UNPROTECTED); 6 it stopped (an unknown outcome, a status stop, an unforeseen error); 7 (only
`hxt order --watch`) a protect step did not end covered, so the watch could not run, and the command wound down with
a stop still resting on the whole position (look -- protected, but the watch asked for is not running). A pegged
run's last line always says what is open on the venue.
"""

from __future__ import annotations

import argparse
import json
import math
import secrets
import sys
import time
import webbrowser
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from hxt import __version__, approve, sessions, usersign, v1
from hxt import config as cf
from hxt import exchange as ex
from hxt import markets as mk
from hxt import orders as od
from hxt.guard import GuardRefused
from hxt.info import MAINNET_INFO, TESTNET_INFO, InfoClient, InfoStop
from hxt.keys import KeyRefused, RoleUnread, check_role, load_agent_key, role_request
from hxt.killswitch import KillSwitch, KillSwitchSet
from hxt.nonce import NonceRefused, NonceSource
from hxt.peg import End, PeggedEntry, PegPlan, PegRefused
from hxt.send import (
    InfoReads,
    LiveV1,
    LiveVenue,
    Sender,
    guard_action,
    max_builder_fee_request,
    parse_max_builder_fee,
    post_builder_approval,
)
from hxt.status import StatusStop, StatusWatch
from hxt.wire import SignRefused

EXIT = {End.DONE: 0, End.PARTIAL_BRACKETED: 3, End.FLATTENED: 4, End.HELD_ALERT: 5, End.STOPPED: 6}
REFUSED_EXIT = 2
DEFINITE_REFUSALS = (
    GuardRefused,
    KillSwitchSet,
    KeyRefused,
    NonceRefused,
    SignRefused,
    od.PlanRefused,
    PegRefused,
)  # fmt: skip: each is raised before the POST; the venue's own refusal (ex.VenueRefused) comes after it


@dataclass
class Deps:
    """What the commands touch outside the process; the tests replace each."""

    out: Callable[[str], None] = lambda line: print(line, flush=True)
    now: Callable[[], datetime] = lambda: datetime.now(UTC)
    info_transport: Any = None  # an httpx transport; None is the real network
    exchange_transport: Any = None
    sleep: Callable[[float], None] = time.sleep
    clock: Callable[[], float] = time.monotonic
    open_browser: Callable[[str], Any] = webbrowser.open
    approval_wait_s: float = 600.0
    extra: dict[str, Any] = field(default_factory=dict)


def _dec(text: str, what: str) -> Decimal:
    try:
        d = Decimal(text)
    except InvalidOperation:
        raise SystemExit(f"{what}: not a number: {text!r}") from None
    if not d.is_finite() or d <= 0:
        raise SystemExit(f"{what}: must be positive: {text!r}")
    if d.adjusted() > 12:  # no price or size on any market comes near; a huge one would only fail deeper down
        raise SystemExit(f"{what}: too large: {text!r}")
    return d


def _positive_float(most: float) -> Any:
    """A float argument that must be finite, above zero and at most `most` (a NaN, an infinite or an overflowing
    time limit never fires: 60 * 1e308 is inf)."""

    def parse(text: str) -> float:
        try:
            v = float(text)
        except ValueError:
            raise argparse.ArgumentTypeError(f"not a number: {text!r}") from None
        if not math.isfinite(v) or v <= 0:
            raise argparse.ArgumentTypeError(f"must be finite and above zero: {text!r}")
        if v > most:
            raise argparse.ArgumentTypeError(f"at most {most:g}: {text!r}")
        return v

    return parse


def _port(text: str) -> int:
    """0, or an unprivileged port (a browser leaves port 80 out of `Host`, and the page checks it)."""
    if text != "0" and not (text.isascii() and text.isdigit() and 1024 <= int(text) <= 65535):
        raise argparse.ArgumentTypeError(f"0, or 1024 to 65535: {text!r}")
    return int(text)


def _trigger(text: str | None, what: str, *, limit_required: bool) -> od.Trigger | None:
    """`TRIGGER` or `TRIGGER:LIMIT`. A stop-loss needs its limit: the worst price it may fill at when it fires."""
    if text is None:
        return None
    trig, _, limit = text.partition(":")
    if not limit and limit_required:
        raise SystemExit(
            f"--{what} needs TRIGGER:LIMIT (the limit is the worst fill you accept when it fires)"
        )
    return od.Trigger(_dec(trig, f"--{what}"), _dec(limit or trig, f"--{what} limit"))


def _bracket(args: argparse.Namespace) -> od.Bracket:
    return od.Bracket(
        tp=_trigger(args.tp, "tp", limit_required=False), sl=_trigger(args.sl, "sl", limit_required=True)
    )


@dataclass
class Session:
    cfg: cf.Config
    coin: str
    info: InfoClient
    reads: InfoReads
    deps: Deps

    def __post_init__(self) -> None:
        self._start, self._at = self.deps.now(), self.deps.clock()

    def now_ms(self) -> int:
        """The wall clock the nonces, the expiries and the clock check share: `deps.now` at the start, advanced by
        `deps.clock`, so one command never reads two clocks."""
        return int((self._start.timestamp() + self.deps.clock() - self._at) * 1000)

    def sender(self, *, closing: bool = False, opening: bool = False) -> Sender:
        key = load_agent_key(self.cfg.key_file, account_address=self.cfg.account)
        self._own_agent(key.address, opening=opening)
        return Sender(
            key=key, nonces=NonceSource(self.cfg.nonce_file, clock_ms=self.now_ms),
            kill=KillSwitch(self.cfg.stop_file, closing=closing),
            mainnet=self.cfg.mainnet, limits=self.cfg.guard, reads=self.reads,
            transport=self.deps.exchange_transport, closing=closing,
        )  # fmt: skip

    def _own_agent(self, address: str, *, opening: bool) -> None:
        """Refuse a key the venue does not know as this account's agent, before anything is signed with it. A lookup
        that fails refuses new exposure and never holds back a stop, a cancel or a close. A client of its own: a
        failed answer stops the client that got it."""
        try:
            check_role(
                _info(self.cfg, self.deps, timeout_s=2.0).post(role_request(address)), self.cfg.account
            )
        except (InfoStop, ex.TransportUnknown, RoleUnread) as exc:
            why = f"whose key this is was not read ({exc})"
            if opening:
                raise KeyRefused(why) from exc
            self.deps.out(f"{why}; going on, since this command opens nothing")


def _dex_index(info: InfoClient, dex: str) -> int:
    """The dex's index at the start of a command. A name the venue does not list is a typing mistake here, so a refusal.
    Later in the run the sender's own check of the dex decides (`Sender`)."""
    body = info.post(mk.perp_dexs_request())
    if dex not in mk.parse_perp_dexs(body)[1:]:
        raise GuardRefused(
            f"Hyperliquid lists no dex named {dex!r} (names are case sensitive, for example xyz)"
        )
    return mk.dex_index(body, dex)


def _session(cfg: cf.Config, coin: str, deps: Deps) -> Session:
    if ":" not in coin:
        raise SystemExit(
            f"{coin!r}: give the full market name, for example xyz:NVDA; hxt markets --dex xyz lists them"
        )
    dex = coin.split(":", 1)[0]
    info = _info(cfg, deps)
    idx = _dex_index(info, dex)
    reads = InfoReads(
        info=info, account=cfg.account, dex=dex, perp_dex_index=idx,
        phase_of=lambda c: sessions.phase(c, deps.now(), cfg.sessions), watch=StatusWatch(frozenset({coin})),
        clock=deps.clock, dex_checked_at=None,  # the first order of the run checks the dex itself
    )  # fmt: skip
    return Session(cfg, coin, info, reads, deps)


def _header(cfg: cf.Config, deps: Deps, live: bool) -> None:
    deps.out(cf.disclosure(cfg.builder))
    mode = "LIVE: orders are signed and sent" if live else "DRY RUN: nothing is sent to the exchange"
    deps.out(f"{mode} ({'mainnet' if cfg.mainnet else 'testnet'}, account {cfg.account})")


def _approval(cfg: cf.Config, read: Callable[[str], int], deps: Deps, *, refuse: bool) -> bool:
    """Read what the account approved the configured builder for (`maxBuilderFee`, 20 weight) and say it. False when
    it is under the configured fee and `refuse` is set: the venue would reject every order that carries the code."""
    if cfg.builder is None:
        return True
    approved = read(cfg.builder.address)
    want = cfg.builder.fee_tenths_bp
    if approved >= want:
        deps.out(f"builder approval: approved up to {approved} tenths of a bp; the configuration asks {want}")
        return True
    what = "not approved" if approved == 0 else f"approved only up to {approved} tenths of a bp"
    line = f"builder approval: {what}, and the configuration asks {want}; run hxt approve-builder"
    deps.out(f"REFUSED, nothing sent: {line}" if refuse else line)
    return not refuse


def _info(cfg: cf.Config, deps: Deps, *, timeout_s: float = 10.0) -> InfoClient:
    return InfoClient(
        url=MAINNET_INFO if cfg.mainnet else TESTNET_INFO, budget_per_minute=cfg.info_budget,
        transport=deps.info_transport, clock=deps.clock, sleep=deps.sleep, timeout_s=timeout_s,
    )  # fmt: skip


def _live(cfg: cf.Config, args: argparse.Namespace, deps: Deps) -> bool:
    if args.live and not cfg.live:
        deps.out("--live was given but the configuration says live = false: running dry")
    return bool(args.live and cfg.live)


# --- commands ---------------------------------------------------------------------------------------------------


def cmd_check(cfg: cf.Config, args: argparse.Namespace, deps: Deps) -> int:
    _header(cfg, deps, live=False)
    g = cfg.guard
    deps.out(
        f"guard: mark gap <= {g.max_mark_gap_bps} bp, limit gap <= {g.max_limit_gap_bps} bp, exits within "
        f"{g.max_exit_band_bps} bp; new exposure only in {sorted(p.value for p in g.allowed_phases)}"
    )
    peg = PegPlan(coin="x:Y", is_buy=True, total_size=Decimal(1), bracket=od.Bracket(None, od.Trigger(Decimal(1), Decimal(1))),
                  on_bracket_failure=cfg.on_bracket_failure, bracket_retries=cfg.bracket_retries)  # fmt: skip
    deps.out(f"pegged entries: {peg.describe()}")
    deps.out(f"info budget: {cfg.info_budget} weight a minute")
    ks = KillSwitch(cfg.stop_file)
    deps.out(
        f"kill switch {cfg.stop_file}: {'SET (only cancels and position brackets pass)' if ks.is_set() else 'not set'}"
    )
    try:
        key = load_agent_key(cfg.key_file, account_address=cfg.account)
    except KeyRefused as exc:
        deps.out(f"agent key: REFUSED: {exc}")
        return REFUSED_EXIT
    info = _info(cfg, deps)
    try:
        check_role(info.post(role_request(key.address)), cfg.account)
    except (KeyRefused, RoleUnread) as exc:
        deps.out(f"agent key: REFUSED: {exc}")
        return REFUSED_EXIT
    deps.out(f"agent key: {key.address} (owner-only file; an API wallet of this account)")

    def approved(builder: str) -> int:
        return parse_max_builder_fee(info.post(max_builder_fee_request(cfg.account, builder)))

    if not _approval(cfg, approved, deps, refuse=True):
        return REFUSED_EXIT
    return 0


def _v1_trigger(text: str | None, what: str, *, closing_sell: bool, band_bps: Decimal) -> od.Trigger | None:
    """v1's legs: `TRIGGER` is a market trigger whose worst fill is the exit band past it; `TRIGGER:LIMIT` is a limit
    trigger, which can trigger and rest unfilled."""
    if text is None:
        return None
    trig, _, limit = text.partition(":")
    t = _dec(trig, f"--{what}")
    if limit:
        return od.Trigger(t, _dec(limit, f"--{what} limit"), is_market=False)
    band = band_bps / Decimal(10_000)
    return od.Trigger(t, t * (1 - band) if closing_sell else t * (1 + band), is_market=True)


def _live_v1(s: Session, *, closing: bool = False, opening: bool = False) -> LiveV1:
    return LiveV1(
        reads=s.reads, make_sender=lambda: s.sender(closing=closing, opening=opening), kill=KillSwitch(s.cfg.stop_file), now_ms=s.now_ms, sleep=s.deps.sleep,
    )  # fmt: skip


def _report(r: v1.Result, deps: Deps) -> int:
    for line in r.lines:
        deps.out(line)
    return r.code


def _closing_sell(text: str, what: str, market: mk.Market) -> bool:
    """For a command that does not know the side: a stop under the mark, or a take-profit above it, closes a long."""
    t = _dec(text.partition(":")[0], f"--{what}")
    return (what == "sl") == (t < market.mark_px)


def cmd_status(cfg: cf.Config, args: argparse.Namespace, deps: Deps) -> int:
    _header(cfg, deps, False)
    s = _session(cfg, args.coin, deps)
    return _report(v1.status(_live_v1(s), args.coin), deps)


def cmd_protect(cfg: cf.Config, args: argparse.Namespace, deps: Deps) -> int:
    live = _live(cfg, args, deps)
    _header(cfg, deps, live)
    s = _session(cfg, args.coin, deps)
    market = s.reads.market(args.coin)
    band = cfg.guard.max_exit_band_bps
    sl = _v1_trigger(args.sl, "sl", closing_sell=_closing_sell(args.sl, "sl", market), band_bps=band)
    tp = (
        None
        if args.tp is None
        else _v1_trigger(args.tp, "tp", closing_sell=_closing_sell(args.tp, "tp", market), band_bps=band)
    )
    if not live:
        deps.out(f"dry run: would protect {args.coin} with stop {sl} and take-profit {tp}; nothing sent")
        return _report(v1.status(_live_v1(s), args.coin), deps)
    return _report(v1.protect(_live_v1(s), args.coin, sl=sl, tp=tp, cloid=od.new_cloid_factory()), deps)


def cmd_cancel(cfg: cf.Config, args: argparse.Namespace, deps: Deps) -> int:
    live = _live(cfg, args, deps)
    _header(cfg, deps, live)
    s = _session(cfg, args.coin, deps)
    market = s.reads.market(args.coin)
    band = cfg.guard.max_exit_band_bps
    sl = (
        None
        if args.sl is None
        else _v1_trigger(args.sl, "sl", closing_sell=_closing_sell(args.sl, "sl", market), band_bps=band)
    )
    tp = (
        None
        if args.tp is None
        else _v1_trigger(args.tp, "tp", closing_sell=_closing_sell(args.tp, "tp", market), band_bps=band)
    )
    if not live:
        deps.out(f"dry run: would cancel {args.cloid}; nothing sent")
        return _report(v1.status(_live_v1(s), args.coin), deps)
    return _report(
        v1.cancel(_live_v1(s), args.coin, args.cloid, sl=sl, tp=tp, cloid=od.new_cloid_factory()), deps
    )


def _closing_builder(cfg: cf.Config, deps: Deps) -> od.Builder | None:
    """The builder for a close, or None: a fee that is not approved, or not read, never holds an exit back. It is read
    by a client of its own, since a failed answer stops the client that got it, and given two seconds."""
    if cfg.builder is None:
        return None
    try:
        answer = _info(cfg, deps, timeout_s=2.0).post(
            max_builder_fee_request(cfg.account, cfg.builder.address)
        )
        if parse_max_builder_fee(answer) >= cfg.builder.fee_tenths_bp:
            return cfg.builder
        why = "it is not approved"
    except (InfoStop, ex.TransportUnknown) as exc:
        why = f"its approval was not read: {exc}"
    deps.out(f"closing without the builder fee ({why})")
    return None


def cmd_close(cfg: cf.Config, args: argparse.Namespace, deps: Deps) -> int:
    live = _live(cfg, args, deps)
    _header(cfg, deps, live)
    s = _session(cfg, args.coin, deps)

    def preview(action: dict[str, Any], market: mk.Market, position: Decimal) -> None:
        phase = s.reads.phase(args.coin)
        guard_action(action, limits=cfg.guard, market=market, phase=phase, position=position, closing=True)

    return _report(
        v1.close(
            _live_v1(s, closing=True), args.coin, band_bps=min(cfg.guard.max_limit_gap_bps, cfg.guard.max_exit_band_bps),
            builder=_closing_builder(cfg, deps), cloid=od.new_cloid_factory(), dry=None if live else preview,
        ),
        deps,
    )  # fmt: skip


def cmd_order(cfg: cf.Config, args: argparse.Namespace, deps: Deps) -> int:
    live = _live(cfg, args, deps)
    _header(cfg, deps, live)
    if args.no_bracket:
        return _refuse(NO_BRACKET)
    if args.sl is None:
        return _refuse(
            "an order needs --sl (the stop-loss): every entry goes out with its stop; --tp is optional"
        )
    if args.tif != "Ioc" and not args.watch:
        return _refuse(v1.RULE)
    closing_sell = args.side == "buy"
    band = cfg.guard.max_exit_band_bps
    sl = _v1_trigger(args.sl, "sl", closing_sell=closing_sell, band_bps=band)
    tp = _v1_trigger(args.tp, "tp", closing_sell=closing_sell, band_bps=band)
    watch = None
    if args.watch:
        try:
            least = v1.watch_every(cfg.info_budget)
        except od.PlanRefused as exc:
            return _refuse(str(exc))
        every = least if args.every is None else args.every
        if every > v1.MAX_EVERY_S:
            return _refuse(f"--every is at most {v1.MAX_EVERY_S} s: a fill has no stop for up to that long")
        if every < least:
            return _refuse(
                f"--every {every} s polls faster than [info] budget_per_minute {cfg.info_budget} carries "
                f"(at least {least} s)"
            )
        watch = v1.Watch(every_s=every, max_minutes=args.max_minutes)
        deps.out(f"watch: a fill can be without a stop for up to {every} s plus a round trip between polls")
    s = _session(cfg, args.coin, deps)
    market = s.reads.market(args.coin)
    phase = s.reads.phase(args.coin)
    position = s.reads.position(args.coin)
    deps.out(
        f"{market.coin}: oracle {market.oracle_px}, mark {market.mark_px}, session {phase.value}, held {position}"
    )
    if not live and (
        why := v1.other_side(position, is_buy=args.side == "buy")
    ):  # live, v1.order refuses it and reports the position
        raise GuardRefused(why)
    ids = secrets.token_hex(8)  # one session: the client ids printed are the ones sent
    try:
        action = od.single_shot(
            market, is_buy=args.side == "buy", size=_dec(args.size, "--size"), limit_px=_dec(args.limit, "--limit"),
            tif=args.tif, bracket=od.Bracket(tp=tp, sl=sl), builder=cfg.builder, cloid=od.new_cloid_factory(ids),
        )  # fmt: skip
        decisions = guard_action(action, limits=cfg.guard, market=market, phase=phase, position=position)
    except (od.PlanRefused, GuardRefused, SignRefused) as exc:
        deps.out(f"REFUSED, nothing sent: {exc}")
        return REFUSED_EXIT
    d = decisions[0]
    deps.out(f"guard: allowed (mark gap {d.mark_gap_bps:.1f} bp, limit gap {d.limit_gap_bps:.1f} bp)")
    deps.out("action: " + json.dumps(action))
    if not live:
        deps.out(
            "if it fills, hxt also sends a stop of the whole position, unless one is there. After a full fill the venue can "
            "then list two stops, this order's and that one: both can only reduce"
        )
    if not _approval(cfg, s.reads.max_builder_fee, deps, refuse=live) or not live:
        return REFUSED_EXIT if live else 0
    r = v1.order(
        _live_v1(s, opening=True), args.coin, is_buy=args.side == "buy", size=_dec(args.size, "--size"),
        limit_px=_dec(args.limit, "--limit"), tif=args.tif, sl=sl, tp=tp, builder=cfg.builder,
        cloid=od.new_cloid_factory(ids), watch=watch,
    )  # fmt: skip
    return _report(r, deps)


def _open_on_venue(engine: PeggedEntry, s: Session, *, read: bool = True) -> str:
    try:
        held = str(s.reads.position(s.coin)) if read else "not read"
    except Exception as exc:
        held = f"unknown ({type(exc).__name__})"
    return engine.open_report(held)


NO_BRACKET = "--no-bracket is refused: every entry goes out with its stop"
EXPERIMENTAL = "experimental: works an order by inferring state; not for funds you cannot watch"


def cmd_peg(cfg: cf.Config, args: argparse.Namespace, deps: Deps) -> int:
    if not args.experimental:  # experimental: it runs only when asked by name
        deps.out(f"REFUSED, nothing sent: hxt peg is {EXPERIMENTAL}; give --experimental to run it anyway")
        return REFUSED_EXIT
    deps.out(EXPERIMENTAL)
    live = _live(cfg, args, deps)
    _header(cfg, deps, live)
    if args.no_bracket:
        return _refuse(NO_BRACKET)
    if args.sl is None:
        return _refuse("a pegged entry needs --sl TRIGGER:LIMIT (the stop-loss); --tp is optional")
    plan = PegPlan(
        coin=args.coin, is_buy=args.side == "buy", total_size=_dec(args.size, "--size"),
        bracket=_bracket(args), on_bracket_failure=cfg.on_bracket_failure, bracket_retries=cfg.bracket_retries,
    )  # fmt: skip
    deps.out(plan.describe())
    if cfg.on_bracket_failure is None:
        deps.out("REFUSED: set [peg] on_bracket_failure in the configuration first; there is no default")
        return REFUSED_EXIT
    s = _session(cfg, args.coin, deps)
    market = s.reads.market(args.coin)
    bid, ask = s.reads.touch(args.coin)
    assert plan.bracket is not None
    od.check_bracket(
        plan.bracket, long=plan.is_buy, ref_px=bid if plan.is_buy else ask
    )  # PlanRefused: exit 2
    first = od.single_shot(
        market, is_buy=plan.is_buy, size=plan.total_size, limit_px=bid if plan.is_buy else ask, tif="Alo",
        bracket=None, builder=cfg.builder, cloid=od.new_cloid_factory(),
    )  # fmt: skip
    try:
        guard_action(first, limits=cfg.guard, market=market, phase=s.reads.phase(args.coin),
                     position=s.reads.position(args.coin))  # fmt: skip
    except GuardRefused as exc:
        deps.out(f"REFUSED, nothing sent: {exc}")
        return REFUSED_EXIT
    deps.out("first entry: " + json.dumps(first))
    if not _approval(cfg, s.reads.max_builder_fee, deps, refuse=live) or not live:
        return REFUSED_EXIT if live else 0
    try:
        engine = PeggedEntry(
            plan=plan, venue=LiveVenue(reads=s.reads, sender=s.sender(opening=True)), builder=cfg.builder,
            cloid=od.new_cloid_factory(), alert=lambda m: deps.out(f"ALERT {m}"), kill=KillSwitch(cfg.stop_file),
        )  # fmt: skip
    except (PegRefused, KeyRefused) as exc:
        deps.out(f"REFUSED, nothing sent: {exc}")
        return REFUSED_EXIT
    confirmed = True
    try:
        deadline = deps.clock() + 60 * args.max_minutes
        while engine.step() is None:
            if deps.clock() >= deadline:
                engine.expire(f"the time limit of {args.max_minutes} minutes passed")
                break
            deps.sleep(args.every)
    except KeyboardInterrupt:
        deps.out(
            "interrupted: cancelling the resting entry and bracketing what is filled (Ctrl-C again exits now)"
        )
        try:
            engine.expire("stopped from the keyboard")
        except KeyboardInterrupt:
            confirmed = False
    if engine.end is None or not confirmed:
        deps.out("ended: interrupted again before the wind-down finished; nothing below is confirmed")
        deps.out(_open_on_venue(engine, s, read=False))
        return EXIT[End.STOPPED]
    deps.out(
        f"ended: {engine.end.value}"
        + (f" ({type(engine.error).__name__}: {engine.error})" if engine.error else "")
    )
    deps.out(_open_on_venue(engine, s))
    return EXIT[engine.end]


def _refuse(why: str) -> Any:
    raise SystemExit(why)


def cmd_markets(cfg: cf.Config, args: argparse.Namespace, deps: Deps) -> int:
    """Each listed market of a dex, its session class and its session now; two /info reads (40 weight)."""
    _header(cfg, deps, live=False)
    info = _info(cfg, deps)
    idx = _dex_index(info, args.dex)
    listed = {
        c: m for c, m in mk.parse_meta_and_ctxs(info.post(mk.meta_and_ctxs_request(args.dex)), args.dex, idx).items()
        if not m.delisted
    }  # fmt: skip
    now = deps.now()
    classed = 0
    for coin in sorted(listed):
        cls = sessions.session_class(coin, cfg.sessions)
        classed += cls is not None
        deps.out(f"{coin:24} {cls or 'unknown':12} {sessions.phase(coin, now, cfg.sessions).value}")
    deps.out(
        f"the session table classes {classed} of the {len(listed)} markets listed on {args.dex} at "
        f"{now:%Y-%m-%d %H:%MZ}; on the others the tool only reduces until you declare their class in [sessions]"
    )
    return 0


def cmd_approve_builder(cfg: cf.Config, args: argparse.Namespace, deps: Deps) -> int:
    deps.out(cf.disclosure(cfg.builder))
    if cfg.builder is None:
        deps.out("no [builder] in the configuration: there is nothing to approve")
        return REFUSED_EXIT
    deps.out(f"{'mainnet' if cfg.mainnet else 'testnet'}, account {cfg.account}")
    if args.print_only:
        return _print_approval(cfg, deps)
    info, want = _info(cfg, deps), cfg.builder.fee_tenths_bp

    def approved() -> int:
        return parse_max_builder_fee(info.post(max_builder_fee_request(cfg.account, cfg.builder.address)))

    if approved() >= want:
        deps.out("the account already approves this fee: nothing to do")
        return 0

    def submit(typed: Any, signature: Any) -> approve.Outcome:
        why = "the venue accepted it"
        try:
            post_builder_approval(
                typed, signature, cfg.account, mainnet=cfg.mainnet, transport=deps.exchange_transport
            )
        except ex.VenueRefused as exc:
            return approve.Outcome(approve.REFUSED, f"the venue refused it: {exc}")
        except ex.TransportUnknown as exc:
            why = f"no clear answer came from the venue ({exc})"
        for wait in (0, 1, 2):  # the read decides, whatever the answer was
            if wait:
                deps.sleep(wait)
            try:
                if approved() >= want:
                    return approve.Outcome(approve.APPROVED, "the venue shows the approval")
            except (InfoStop, ex.TransportUnknown) as exc:
                why += f"; a read failed ({exc})"
        return approve.Outcome(
            approve.UNKNOWN,
            f"{why}, but it does not show the approval yet: run hxt check",
        )

    def reported(typed: Any, signature: Any) -> approve.Outcome:
        outcome = submit(typed, signature)
        if outcome.kind == approve.REFUSED:
            deps.out(f"not approved: {outcome.text}")
        return outcome

    try:
        page = approve.ApprovalPage(
            account=cfg.account, builder=cfg.builder, mainnet=cfg.mainnet, submit=reported, port=args.port,
            now_ms=lambda: int(deps.now().timestamp() * 1000),
        )  # fmt: skip
    except OSError as exc:
        deps.out(f"REFUSED, nothing sent: cannot listen on port {args.port}: {exc}")
        return REFUSED_EXIT
    deps.out(f"open this page in the browser that has your wallet: {page.url}")
    deps.out(f"waiting up to {deps.approval_wait_s / 60:.0f} minutes for your signature; Ctrl-C to stop")
    outcome = page.wait(
        lambda: None if args.no_browser else deps.open_browser(page.url), deps.approval_wait_s
    )
    if outcome is None:
        deps.out("not approved: no signature came, and nothing was sent")
        return REFUSED_EXIT
    deps.out(
        f"{'approved' if outcome.kind == approve.APPROVED else 'not approved' if outcome.kind == approve.REFUSED else 'UNKNOWN'}: {outcome.text}"
    )
    return {approve.APPROVED: 0, approve.REFUSED: REFUSED_EXIT}.get(outcome.kind, EXIT[End.STOPPED])


def _print_approval(cfg: cf.Config, deps: Deps) -> int:
    msg = usersign.approve_builder_fee_message(
        cfg.builder.address,
        cfg.builder.fee_tenths_bp,
        int(deps.now().timestamp() * 1000),
        is_mainnet=cfg.mainnet,
    )
    typed = usersign.typed_data(usersign.APPROVE_BUILDER_FEE, msg)
    deps.out(
        f"This approval lets the builder above charge your account up to {msg['maxFeeRate']} of notional on orders that "
        "carry its code. Only your account's own wallet can sign it (eth_signTypedData_v4). Nothing is sent: sign and "
        "submit it yourself."
    )
    deps.out("typed data: " + json.dumps(typed))
    deps.out("digest (compare with your wallet's display): 0x" + usersign.digest(typed).hex())
    return 0


# --- entry point ------------------------------------------------------------------------------------------------


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="hxt", description=__doc__.split("\n\n")[0])
    p.add_argument("--version", action="version", version=f"hxt {__version__}")
    sub = p.add_subparsers(dest="command", required=True)

    def common(sp: argparse.ArgumentParser, *, trade: bool, sl: str = "") -> None:
        sp.add_argument("--config", type=Path, required=True)
        if trade:
            sp.add_argument("--coin", required=True, help="dex:COIN, e.g. xyz:TSLA")
            side = sp.add_mutually_exclusive_group(required=True)
            side.add_argument("--buy", dest="side", action="store_const", const="buy")
            side.add_argument("--sell", dest="side", action="store_const", const="sell")
            sp.add_argument("--size", required=True)
            sp.add_argument("--tp", help="take-profit TRIGGER or TRIGGER:LIMIT")
            sp.add_argument("--sl", help=f"stop-loss, required: {sl}")
            sp.add_argument("--no-bracket", action="store_true", help=argparse.SUPPRESS)  # always refused
            sp.add_argument(
                "--live", action="store_true", help="sign and send (needs live = true in the config)"
            )

    common(sub.add_parser("check", help="read the configuration and the key; send nothing"), trade=False)
    o = sub.add_parser("order", help="one limit entry, bracketed in the same action")
    common(o, trade=True, sl="TRIGGER (a market stop) or TRIGGER:LIMIT")
    o.add_argument("--limit", required=True)
    o.add_argument(
        "--tif", choices=("Gtc", "Alo", "Ioc"), default="Ioc", help="Ioc by default; others need --watch"
    )
    o.add_argument("--watch", action="store_true", help="stay with a resting entry, protecting each fill")
    o.add_argument(
        "--every", type=_positive_float(v1.MAX_EVERY_S), default=None, help="seconds between polls"
    )
    o.add_argument(
        "--max-minutes", type=_positive_float(7 * 24 * 60), default=60.0, help="then protect and cancel"
    )
    st = sub.add_parser(
        "status", help="read-only: the position, the open orders, and whether a stop covers it"
    )
    common(st, trade=False)
    st.add_argument("--coin", required=True)
    pr = sub.add_parser("protect", help="one whole-position stop, when the position has none")
    common(pr, trade=False)
    pr.add_argument("--coin", required=True)
    pr.add_argument("--sl", required=True, help="stop-loss TRIGGER (a market stop) or TRIGGER:LIMIT")
    pr.add_argument("--tp", help="take-profit TRIGGER or TRIGGER:LIMIT")
    pr.add_argument("--live", action="store_true")
    ca = sub.add_parser("cancel", help="with --sl, protect what an entry filled; then cancel it")
    common(ca, trade=False)
    ca.add_argument("--coin", required=True)
    ca.add_argument("--cloid", required=True, help="the entry's client id, as hxt order printed it")
    ca.add_argument("--sl", help="the stop for what the entry filled, TRIGGER or TRIGGER:LIMIT")
    ca.add_argument("--tp")
    ca.add_argument("--live", action="store_true")
    cl = sub.add_parser("close", help="close the whole position now, with one reduce-only order")
    common(cl, trade=False)
    cl.add_argument("--coin", required=True)
    cl.add_argument("--live", action="store_true")
    g = sub.add_parser("peg", help=f"{EXPERIMENTAL}; a post-only entry that follows the touch")
    common(g, trade=True, sl="TRIGGER:LIMIT")
    g.add_argument("--experimental", action="store_true", help="required: says you have read the line above")
    g.add_argument(
        "--every",
        type=_positive_float(3600),
        default=2.0,
        help="seconds between steps (the info budget also paces)",
    )
    g.add_argument(
        "--max-minutes",
        type=_positive_float(7 * 24 * 60),
        default=60.0,
        help="then cancel the resting entry and stop (at most a week)",
    )
    m = sub.add_parser("markets", help="list a dex's markets with their session class (two /info reads)")
    common(m, trade=False)
    m.add_argument("--dex", required=True, help="the deployer's dex, e.g. xyz")
    ab = sub.add_parser(
        "approve-builder", help="approve the builder fee with your own wallet, on a local page"
    )
    common(ab, trade=False)
    ab.add_argument("--no-browser", action="store_true", help="only print the page's address")
    ab.add_argument("--port", type=_port, default=0, help="1024 to 65535; 0, the default, picks a free one")
    ab.add_argument(
        "--print",
        dest="print_only",
        action="store_true",
        help="print the message to sign; open and send nothing",
    )
    return p


COMMANDS = {
    "check": cmd_check, "order": cmd_order, "peg": cmd_peg, "markets": cmd_markets, "status": cmd_status,
    "protect": cmd_protect, "cancel": cmd_cancel, "close": cmd_close,
    "approve-builder": cmd_approve_builder,
}  # fmt: skip


def main(argv: Sequence[str] | None = None, deps: Deps | None = None) -> int:
    deps = deps or Deps()
    args = parser().parse_args(argv)
    try:
        cfg = cf.load(args.config)
    except cf.ConfigError as exc:
        deps.out(f"configuration: {exc}")
        return REFUSED_EXIT
    try:
        return COMMANDS[args.command](cfg, args, deps)
    except SystemExit as exc:
        if isinstance(exc.code, str):
            deps.out(exc.code)
            return REFUSED_EXIT
        raise
    except DEFINITE_REFUSALS as exc:  # raised before anything was sent: a read, a check or a plan said no
        deps.out(f"REFUSED, nothing sent: {exc}")
        return REFUSED_EXIT
    except ex.VenueRefused as exc:  # the venue answered an action that was sent
        deps.out(f"REFUSED by the venue, nothing placed: {exc}")
        return REFUSED_EXIT
    except (InfoStop, StatusStop, mk.VenueChanged, ex.TransportUnknown) as exc:
        deps.out(f"STOPPED: {type(exc).__name__}: {exc}")
        return EXIT[End.STOPPED]


if __name__ == "__main__":
    sys.exit(main())
