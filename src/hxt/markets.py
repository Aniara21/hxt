"""Every deployer dex's markets, read from the venue's public `/info` answers: asset ids, sizes, status, oracle, mark.

From the venue's documentation and its public answers:

- A deployer dex's asset id is `100000 + perp_dex_index * 10000 + index_in_meta`. `perp_dex_index` is the dex's
  position in the `perpDexs` answer, whose position 0 is `null` (the first, validator-run dex). A market's name is
  always `{dex}:{coin}`.
- `metaAndAssetCtxs` with `dex` answers `[meta, contexts]`, one context per universe row, in the same order. The
  same read carries the status (`isDelisted`), the oracle and the mark, so the tool never knows a price without the
  status that goes with it.
- The fields below are every field the venue's answers carried in the recorded public reads. A field this module
  has not seen, a missing one, or a value outside the known set stops the tool (`VenueChanged`): the venue has
  changed something its design rests on, and a person should look before any order goes out.

`isDelisted: true` is how a deployer's halt (which settles every position at the mark) has shown up in public
reads. That reading is observed, not documented (`status.py`).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

BUILDER_ASSET_BASE = 100_000
ASSETS_PER_DEX = 10_000

UNIVERSE_KEYS = frozenset(
    {
        "name",
        "szDecimals",
        "maxLeverage",
        "marginTableId",
        "isDelisted",
        "marginMode",
        "onlyIsolated",
        "deployerFeeScale",
        "lastFeeScaleChangeTime",
        "growthMode",
    }
)
UNIVERSE_REQUIRED = frozenset({"name", "szDecimals", "maxLeverage", "marginTableId"})
CTX_KEYS = frozenset(
    {
        "dayBaseVlm",
        "dayNtlVlm",
        "funding",
        "impactPxs",
        "markPx",
        "midPx",
        "openInterest",
        "oraclePx",
        "premium",
        "prevDayPx",
    }
)
META_KEYS = frozenset({"universe", "marginTables", "collateralToken"})
MARGIN_MODES = frozenset({"strictIsolated", "noCross"})
USDC_TOKEN = 0


class VenueChanged(RuntimeError):
    """A public answer this module does not recognise. The tool stops; it never guesses."""


def _dec(value: Any, what: str) -> Decimal:
    if not isinstance(value, str):
        raise VenueChanged(f"{what}: expected a decimal string, got {value!r}")
    try:
        d = Decimal(value)
    except InvalidOperation as exc:
        raise VenueChanged(f"{what}: not a decimal: {value!r}") from exc
    if not d.is_finite():
        raise VenueChanged(f"{what}: not finite: {value!r}")
    return d


def _pos(value: Any, what: str) -> Decimal:
    d = _dec(value, what)
    if d <= 0:
        raise VenueChanged(f"{what}: not positive: {value!r}")
    return d


def _int(value: Any, what: str, lo: int = 0) -> int:
    if type(value) is not int or value < lo:
        raise VenueChanged(f"{what}: expected an integer >= {lo}, got {value!r}")
    return value


def asset_id(perp_dex_index: int, index_in_meta: int) -> int:
    _int(perp_dex_index, "perp_dex_index", 1)
    _int(index_in_meta, "index_in_meta")
    if index_in_meta >= ASSETS_PER_DEX:
        raise VenueChanged(f"index_in_meta {index_in_meta} does not fit the {ASSETS_PER_DEX}-asset block")
    return BUILDER_ASSET_BASE + perp_dex_index * ASSETS_PER_DEX + index_in_meta


def parse_perp_dexs(body: Any) -> tuple[str | None, ...]:
    """`perpDexs` → the dex names by position; position 0 is the first dex and must be `null`."""
    if not isinstance(body, list) or not body or body[0] is not None:
        raise VenueChanged("perpDexs: expected a list whose first entry is null (the first perp dex)")
    names: list[str | None] = [None]
    for i, d in enumerate(body[1:], start=1):
        if not isinstance(d, Mapping) or not isinstance(d.get("name"), str) or not d["name"]:
            raise VenueChanged(f"perpDexs[{i}]: no name")
        names.append(d["name"])
    if len(set(names[1:])) != len(names) - 1:
        raise VenueChanged("perpDexs: a dex name appears twice")
    return tuple(names)


def dex_index(perp_dexs: Any, dex: str, *, pinned: int | None = None) -> int:
    """The dex's `perp_dex_index`. With `pinned` (the index the tool read when it started), a moved dex refuses:
    every asset id the tool holds would then address another market."""
    names = parse_perp_dexs(perp_dexs)
    if not isinstance(dex, str) or dex not in names[1:]:
        raise VenueChanged(f"perpDexs: no dex {dex!r}")
    at = names.index(dex)
    if pinned is not None and at != pinned:
        raise VenueChanged(f"perpDexs: {dex!r} moved from {pinned} to {at}; every asset id would be wrong")
    return at


@dataclass(frozen=True)
class Market:
    dex: str
    coin: str
    asset: int
    index_in_meta: int
    sz_decimals: int
    max_leverage: int
    margin_table_id: int
    margin_mode: str | None
    only_isolated: bool
    delisted: bool
    collateral_token: int
    oracle_px: Decimal
    mark_px: Decimal
    mid_px: Decimal | None
    open_interest: Decimal

    @property
    def quotable(self) -> bool:
        """Listed, with a book on both sides (the venue reports no mid when a side is empty)."""
        return not self.delisted and self.mid_px is not None

    @property
    def usdc_margined(self) -> bool:
        return self.collateral_token == USDC_TOKEN


def _row(row: Any, i: int, dex: str) -> dict[str, Any]:
    if not isinstance(row, Mapping):
        raise VenueChanged(f"{dex} universe[{i}]: not an object")
    keys = set(row)
    if keys - UNIVERSE_KEYS:
        raise VenueChanged(f"{dex} universe[{i}]: unseen field(s) {sorted(keys - UNIVERSE_KEYS)}")
    if UNIVERSE_REQUIRED - keys:
        raise VenueChanged(f"{dex} universe[{i}]: missing {sorted(UNIVERSE_REQUIRED - keys)}")
    name = row["name"]
    if not isinstance(name, str) or not name.startswith(f"{dex}:") or len(name) <= len(dex) + 1:
        raise VenueChanged(f"{dex} universe[{i}]: name {name!r} is not a {dex}: market")
    if "isDelisted" in row and type(row["isDelisted"]) is not bool:
        raise VenueChanged(f"{name}: isDelisted is {row['isDelisted']!r}, not a boolean")
    if "onlyIsolated" in row and type(row["onlyIsolated"]) is not bool:
        raise VenueChanged(f"{name}: onlyIsolated is {row['onlyIsolated']!r}, not a boolean")
    if "marginMode" in row and row["marginMode"] not in MARGIN_MODES:
        raise VenueChanged(f"{name}: unseen marginMode {row['marginMode']!r}")
    if "deployerFeeScale" in row:
        _dec(row["deployerFeeScale"], f"{name} deployerFeeScale")
    for k in ("lastFeeScaleChangeTime", "growthMode"):
        if k in row and not isinstance(row[k], str):
            raise VenueChanged(f"{name}: {k} is not a string")
    return dict(row)


def _ctx(ctx: Any, name: str) -> dict[str, Any]:
    if not isinstance(ctx, Mapping):
        raise VenueChanged(f"{name} context: not an object")
    keys = set(ctx)
    if keys != CTX_KEYS:
        extra, missing = sorted(keys - CTX_KEYS), sorted(CTX_KEYS - keys)
        raise VenueChanged(f"{name} context: unseen {extra}, missing {missing}")
    for k in ("dayBaseVlm", "dayNtlVlm", "funding", "prevDayPx"):
        _dec(ctx[k], f"{name} {k}")
    if ctx["premium"] is not None:
        _dec(ctx["premium"], f"{name} premium")
    imp = ctx["impactPxs"]
    if imp is not None and not (isinstance(imp, list) and len(imp) == 2):
        raise VenueChanged(f"{name} impactPxs: {imp!r}")
    if imp is not None:
        for v in imp:
            _pos(v, f"{name} impactPxs")
    return dict(ctx)


def parse_meta_and_ctxs(body: Any, dex: str, perp_dex_index: int) -> dict[str, Market]:
    """`metaAndAssetCtxs` with `dex` → market name → `Market`, in universe order."""
    if not (isinstance(body, list) and len(body) == 2):
        raise VenueChanged(f"metaAndAssetCtxs {dex}: expected [meta, contexts]")
    meta, ctxs = body
    if not isinstance(meta, Mapping) or set(meta) != META_KEYS:
        raise VenueChanged(
            f"metaAndAssetCtxs {dex}: meta keys {sorted(meta) if isinstance(meta, Mapping) else meta!r}"
        )
    universe = meta["universe"]
    if not isinstance(universe, list) or not isinstance(ctxs, list) or len(universe) != len(ctxs):
        raise VenueChanged(f"metaAndAssetCtxs {dex}: universe and contexts differ in length")
    collateral = _int(meta["collateralToken"], f"{dex} collateralToken")
    out: dict[str, Market] = {}
    for i, (raw_row, raw_ctx) in enumerate(zip(universe, ctxs, strict=True)):
        row = _row(raw_row, i, dex)
        name = row["name"]
        ctx = _ctx(raw_ctx, name)
        if name in out:
            raise VenueChanged(f"{dex}: {name} appears twice")
        out[name] = Market(
            dex=dex,
            coin=name,
            asset=asset_id(perp_dex_index, i),
            index_in_meta=i,
            sz_decimals=_int(row["szDecimals"], f"{name} szDecimals"),
            max_leverage=_int(row["maxLeverage"], f"{name} maxLeverage", 1),
            margin_table_id=_int(row["marginTableId"], f"{name} marginTableId"),
            margin_mode=row.get("marginMode"),
            only_isolated=row.get("onlyIsolated", False),
            delisted=row.get("isDelisted", False),
            collateral_token=collateral,
            oracle_px=_pos(ctx["oraclePx"], f"{name} oraclePx"),
            mark_px=_pos(ctx["markPx"], f"{name} markPx"),
            mid_px=None if ctx["midPx"] is None else _pos(ctx["midPx"], f"{name} midPx"),
            open_interest=_dec(ctx["openInterest"], f"{name} openInterest"),
        )
    return out


def perp_dexs_request() -> dict[str, Any]:
    return {"type": "perpDexs"}


def meta_and_ctxs_request(dex: str) -> dict[str, Any]:
    if not isinstance(dex, str) or not dex:
        raise VenueChanged(f"not a deployer dex name: {dex!r}")
    return {"type": "metaAndAssetCtxs", "dex": dex}
