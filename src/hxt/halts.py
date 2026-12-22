"""A parser for a US listing exchange's trading-halts RSS format, and the question it answers: is this underlying
halted now?

**This package does not fetch any halts feed, and has no code that could.** Whether a published tool may poll
such a feed is a question of the feed's terms, not for the code. A user who has the right to read
a feed may pass its bytes to `parse`; nothing else in the package calls it. The tool's own halt awareness rests on
the venue's market status (`status.py`), the session tables (`sessions.py`) and the oracle-to-mark guard.

The format: an RSS 2.0 document whose `channel/item` elements carry namespaced fields `IssueSymbol`,
`ReasonCode`, `Mkt`, `HaltDate` and `HaltTime` (`MM/DD/YYYY`, `HH:MM:SS` with optional `.mmm`, US Eastern),
and `ResumptionDate` and `ResumptionTradeTime`, empty while the halt lasts.
"""

from __future__ import annotations

import xml.etree.ElementTree as ET_XML
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime

from hxt.sessions import ET

NAMESPACE = "http://www.nasdaqtrader.com/"
MAX_BYTES = 2_000_000


class HaltFeedError(ValueError):
    """A document this parser does not recognise. Nothing is guessed from it."""


@dataclass(frozen=True)
class Halt:
    symbol: str
    reason: str
    market: str
    start: datetime
    resume: datetime | None

    def active(self, at: datetime) -> bool:
        if at.tzinfo is None:
            raise ValueError("an aware datetime is needed")
        return self.start <= at and (self.resume is None or at < self.resume)


def _dt(d: str, t: str, what: str) -> datetime | None:
    d, t = d.strip(), "".join(t.split())
    if not d and not t:
        return None
    if not d or not t:
        raise HaltFeedError(f"{what}: a date without a time or a time without a date")
    fmt = "%m/%d/%Y %H:%M:%S.%f" if "." in t else "%m/%d/%Y %H:%M:%S"
    try:
        return datetime.strptime(f"{d} {t}", fmt).replace(tzinfo=ET)
    except ValueError as exc:
        raise HaltFeedError(f"{what}: {d!r} {t!r} is not MM/DD/YYYY HH:MM:SS[.mmm]") from exc


def parse(body: bytes) -> tuple[Halt, ...]:
    """The feed's items as halts. Refuses a document type declaration (no entity is ever expanded)."""
    if not isinstance(body, bytes) or len(body) > MAX_BYTES:
        raise HaltFeedError("expected the feed's bytes, at most 2 MB")
    if b"<!DOCTYPE" in body or b"<!ENTITY" in body:
        raise HaltFeedError("a document type declaration is refused")
    try:
        root = ET_XML.fromstring(body)
    except ET_XML.ParseError as exc:
        raise HaltFeedError(f"not XML: {exc}") from exc
    if root.tag != "rss" or root.find("channel") is None:
        raise HaltFeedError("not an RSS document")
    ns = {"n": NAMESPACE}
    out = []
    for i, item in enumerate(root.findall("./channel/item")):

        def g(k: str, item=item) -> str:
            return (item.findtext(f"n:{k}", default="", namespaces=ns) or "").strip()

        sym = g("IssueSymbol")
        if not sym:
            raise HaltFeedError(f"item {i}: no symbol")
        start = _dt(g("HaltDate"), g("HaltTime"), f"item {i} ({sym}) halt")
        if start is None:
            raise HaltFeedError(f"item {i} ({sym}): no halt time")
        resume = _dt(g("ResumptionDate"), g("ResumptionTradeTime"), f"item {i} ({sym}) resumption")
        if resume is not None and resume < start:
            raise HaltFeedError(f"item {i} ({sym}): resumes before it halts")
        out.append(Halt(symbol=sym, reason=g("ReasonCode"), market=g("Mkt"), start=start, resume=resume))
    return tuple(out)


def underlying_symbol(coin: str) -> str:
    """`xyz:TSLA` → `TSLA`: the deployer names a US stock market after its ticker."""
    if not isinstance(coin, str) or ":" not in coin:
        raise ValueError(f"not a deployer market name: {coin!r}")
    return coin.split(":", 1)[1]


def halted(halts: Iterable[Halt], coins: Iterable[str], at: datetime) -> frozenset[str]:
    """The markets among `coins` whose underlying has a halt active at `at`."""
    active = {h.symbol for h in halts if h.active(at)}
    return frozenset(c for c in coins if underlying_symbol(c) in active)
