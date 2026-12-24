"""The configuration file (TOML), read once at start. Every key is known; an unknown key or a missing required one
refuses to start, so a typo never falls back to a default silently.

```toml
[account]
address = "0x…"               # the account the agent trades for (public; never its key)
key_file = "~/.hxt/agent.key" # the agent key, mode 600
network = "mainnet"           # or "testnet"
live = false                  # with --live on the command line, orders are signed and sent

[builder]                     # optional: omit the table to send orders with no builder fee
address = "0x…"
fee_tenths_bp = 10            # 10 = 1 bp = 0.01 % of notional; at most 100 (0.1 %)

[guard]
max_mark_gap_bps = 50
max_limit_gap_bps = 100
max_exit_band_bps = 300
allowed_sessions = ["regular"]   # add "extended" to open exposure in pre, post and overnight sessions

[peg]                          # required before a pegged entry starts: there is no default
on_bracket_failure = "hold_and_alert"   # or "flatten"
flatten_band_bps = 50          # with "flatten"
bracket_retries = 2

[sessions]                     # session class of markets the shipped table does not name
"xyz:KRE" = "us_regular"

[info]                         # optional
budget_per_minute = 600        # /info weight a minute this tool may spend (the venue allows 1,200 per IP)

[state]
dir = "~/.hxt"                 # nonce file, and the kill switch: while <dir>/STOP exists only cancels pass
```
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from hxt.guard import GuardLimits
from hxt.l1sign import MAX_BUILDER_FEE
from hxt.orders import Builder
from hxt.peg import FlattenInBand, HoldAndAlert, OnBracketFailure
from hxt.sessions import CLASSES, Phase
from hxt.wire import SignRefused, check_address

TABLES = {
    "account": ({"address", "key_file", "network"}, {"live"}),
    "builder": ({"address", "fee_tenths_bp"}, set()),
    "guard": ({"max_mark_gap_bps", "max_limit_gap_bps", "max_exit_band_bps"}, {"allowed_sessions"}),
    "peg": ({"on_bracket_failure"}, {"flatten_band_bps", "bracket_retries"}),
    "sessions": (set(), None),  # any market name
    "state": (set(), {"dir"}),
    "info": (set(), {"budget_per_minute"}),
}
REQUIRED_TABLES = {"account", "guard"}


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Config:
    account: str
    key_file: Path
    mainnet: bool
    live: bool
    builder: Builder | None
    guard: GuardLimits
    on_bracket_failure: OnBracketFailure | None
    bracket_retries: int
    sessions: dict[str, str]
    state_dir: Path
    info_budget: int = 600

    @property
    def stop_file(self) -> Path:
        return self.state_dir / "STOP"

    @property
    def nonce_file(self) -> Path:
        return self.state_dir / f"nonce-{self.account}.json"


def disclosure(builder: Builder | None) -> str:
    """The line printed before anything else, on every run, dry or live."""
    if builder is None:
        return "Builder fee: none. Orders carry no builder field."
    pct = Decimal(builder.fee_tenths_bp) / Decimal(1000)
    return (
        f"Builder fee: {Decimal(builder.fee_tenths_bp) / 10} bp ({pct.normalize():f} % of notional) to "
        f"{builder.address}, on entries, the take-profit and stop attached to them, hxt close once it is "
        "approved, and every order of hxt peg. The whole-position stop and take-profit that hxt order, protect and cancel add carry no fee. The "
        "venue charges it only after your account has approved this builder and rate. You can change or remove it in the "
        "[builder] table."
    )


def _bps(v: Any, what: str) -> Decimal:
    if isinstance(v, bool) or not isinstance(v, int | float | str):
        raise ConfigError(f"{what}: a number of basis points, got {v!r}")
    try:
        d = Decimal(str(v))
    except InvalidOperation as exc:
        raise ConfigError(f"{what}: not a number: {v!r}") from exc
    return d


def _int(v: Any, what: str, lo: int, hi: int) -> int:
    if type(v) is not int or not (lo <= v <= hi):
        raise ConfigError(f"{what}: an integer in {lo}..{hi}, got {v!r}")
    return v


def parse(doc: dict[str, Any]) -> Config:
    unknown = set(doc) - set(TABLES)
    if unknown:
        raise ConfigError(f"unknown table(s): {sorted(unknown)}")
    missing = REQUIRED_TABLES - set(doc)
    if missing:
        raise ConfigError(f"missing table(s): {sorted(missing)}")
    for name, table in doc.items():
        if not isinstance(table, dict):
            raise ConfigError(f"[{name}] must be a table")
        req, opt = TABLES[name]
        if opt is not None:
            extra = set(table) - req - opt
            if extra:
                raise ConfigError(f"[{name}]: unknown key(s) {sorted(extra)}")
        if req - set(table):
            raise ConfigError(f"[{name}]: missing {sorted(req - set(table))}")

    acc = doc["account"]
    try:
        account = check_address(acc["address"], "account address")
    except SignRefused as exc:
        raise ConfigError(f"{exc} (write it in lowercase)") from exc
    if acc["network"] not in ("mainnet", "testnet"):
        raise ConfigError("[account] network: 'mainnet' or 'testnet'")
    live = acc.get("live", False)
    if type(live) is not bool:
        raise ConfigError("[account] live: true or false")
    if not isinstance(acc["key_file"], str):
        raise ConfigError("[account] key_file: a path")

    builder = None
    if "builder" in doc:
        b = doc["builder"]
        try:
            builder = Builder(
                check_address(b["address"], "builder address"),
                _int(b["fee_tenths_bp"], "fee_tenths_bp", 0, MAX_BUILDER_FEE),
            )
            builder.field()
        except SignRefused as exc:
            raise ConfigError(str(exc)) from exc
        if builder.address == account:
            raise ConfigError("the builder address is the account itself")

    g = doc["guard"]
    phases = g.get("allowed_sessions", ["regular"])
    if not isinstance(phases, list) or not phases or not set(phases) <= {"regular", "extended"}:
        raise ConfigError("[guard] allowed_sessions: a non-empty list of 'regular' and 'extended'")
    try:
        guard = GuardLimits(
            max_mark_gap_bps=_bps(g["max_mark_gap_bps"], "max_mark_gap_bps"),
            max_limit_gap_bps=_bps(g["max_limit_gap_bps"], "max_limit_gap_bps"),
            max_exit_band_bps=_bps(g["max_exit_band_bps"], "max_exit_band_bps"),
            allowed_phases=frozenset(Phase(p) for p in phases),
        )
    except ValueError as exc:
        raise ConfigError(f"[guard] {exc}") from exc

    failure: OnBracketFailure | None = None
    retries = 2
    if "peg" in doc:
        p = doc["peg"]
        if p["on_bracket_failure"] == "hold_and_alert":
            if "flatten_band_bps" in p:
                raise ConfigError("[peg] flatten_band_bps applies only to on_bracket_failure = 'flatten'")
            failure = HoldAndAlert()
        elif p["on_bracket_failure"] == "flatten":
            if "flatten_band_bps" not in p:
                raise ConfigError("[peg] 'flatten' needs flatten_band_bps")
            band = _bps(p["flatten_band_bps"], "flatten_band_bps")
            if not (0 < band <= 1000):
                raise ConfigError("[peg] flatten_band_bps must be in (0, 1000]")
            failure = FlattenInBand(band)
        else:
            raise ConfigError("[peg] on_bracket_failure: 'hold_and_alert' or 'flatten'")
        retries = _int(p.get("bracket_retries", 2), "bracket_retries", 0, 5)

    sessions = doc.get("sessions", {})
    for coin, cls in sessions.items():
        if ":" not in coin or cls not in CLASSES:
            raise ConfigError(f"[sessions] {coin!r} = {cls!r}: a dex:COIN name and one of {sorted(CLASSES)}")

    info_budget = _int(doc.get("info", {}).get("budget_per_minute", 600), "[info] budget_per_minute", 1, 1200)
    state = doc.get("state", {})
    state_dir = Path(state.get("dir", "~/.hxt")).expanduser()
    return Config(
        account=account,
        key_file=Path(acc["key_file"]).expanduser(),
        mainnet=acc["network"] == "mainnet",
        live=live,
        builder=builder,
        guard=guard,
        on_bracket_failure=failure,
        bracket_retries=retries,
        sessions=dict(sessions),
        state_dir=state_dir,
        info_budget=info_budget,
    )


def load(path: Path) -> Config:
    try:
        with path.open("rb") as fh:
            doc = tomllib.load(fh)
    except FileNotFoundError as exc:
        raise ConfigError(f"{path}: no such file") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path}: not TOML: {exc}") from exc
    return parse(doc)
