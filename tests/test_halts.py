"""halts.py on hand-written items in the feed's format (no recorded item is copied here), and the absence of any
code that fetches a feed."""

from __future__ import annotations

import ast
import re
from datetime import datetime

import pytest
from tests.conftest import SRC

from hxt import halts as hl
from hxt.halts import HaltFeedError
from hxt.sessions import ET


def _item(sym, code="LUDP", hd="12/15/2026", ht="10:31:07", rd="", rt="", mkt="Q") -> str:
    return (
        f"<item><title>{sym}</title><n:HaltDate>{hd}</n:HaltDate><n:HaltTime>{ht}</n:HaltTime>"
        f"<n:IssueSymbol>{sym}</n:IssueSymbol><n:Mkt>{mkt}</n:Mkt><n:ReasonCode>{code}</n:ReasonCode>"
        f"<n:ResumptionDate>{rd}</n:ResumptionDate><n:ResumptionTradeTime>{rt}</n:ResumptionTradeTime></item>"
    )


def _feed(*items: str) -> bytes:
    return (
        '<?xml version="1.0" encoding="utf-8"?><rss version="2.0" xmlns:n="http://www.nasdaqtrader.com/">'
        f"<channel><title>t</title>{''.join(items)}</channel></rss>"
    ).encode()


def at(hms: str, day: str = "2026-12-15") -> datetime:
    return datetime.fromisoformat(f"{day}T{hms}").replace(tzinfo=ET)


def test_parse_and_active_window():
    feed = _feed(
        _item("AAA", rd="12/15/2026", rt="10:36:07"),
        _item("BBB", code="T1", ht="09:45:00   .123"),  # spaces before the milliseconds, as the format allows
    )
    a, b = hl.parse(feed)
    assert (a.symbol, a.reason, a.market) == ("AAA", "LUDP", "Q")
    assert a.start == at("10:31:07") and a.resume == at("10:36:07")
    assert b.resume is None and b.start.microsecond == 123000
    assert a.active(at("10:31:07")) and not a.active(at("10:36:07")) and not a.active(at("10:31:06"))
    assert b.active(at("15:00:00"))


def test_halted_maps_markets_by_ticker():
    hs = hl.parse(_feed(_item("TSLA"), _item("NVDA", rd="12/15/2026", rt="10:40:00")))
    assert hl.halted(hs, ["xyz:TSLA", "xyz:NVDA", "xyz:AAPL"], at("10:35:00")) == {"xyz:TSLA", "xyz:NVDA"}
    assert hl.halted(hs, ["xyz:TSLA", "xyz:NVDA"], at("10:45:00")) == {"xyz:TSLA"}
    with pytest.raises(ValueError):
        hl.underlying_symbol("TSLA")


@pytest.mark.parametrize(
    "body",
    [
        b"not xml",
        b"<html><body>challenge</body></html>",
        _feed(_item("")),
        _feed(_item("AAA", hd="", ht="")),
        _feed(_item("AAA", hd="2026-12-15")),
        _feed(_item("AAA", rd="12/15/2026", rt="")),
        _feed(_item("AAA", rd="12/15/2026", rt="09:00:00")),  # resumes before it halts
        b'<?xml version="1.0"?><!DOCTYPE r [<!ENTITY x "y">]><rss><channel/></rss>',
        b"x" * (hl.MAX_BYTES + 1),
    ],
)
def test_bad_documents_refuse(body):
    with pytest.raises(HaltFeedError):
        hl.parse(body)


def test_naive_time_refuses():
    (h,) = hl.parse(_feed(_item("AAA")))
    with pytest.raises(ValueError):
        h.active(datetime(2026, 12, 15, 11, 0))


VENUE_URLS = {
    "https://api.hyperliquid.xyz/info",
    "https://api.hyperliquid-testnet.xyz/info",
    "https://api.hyperliquid.xyz/exchange",
    "https://api.hyperliquid-testnet.xyz/exchange",
}


def test_no_module_fetches_a_halts_feed():
    """The ruling: the package ships the parser and no poller. Only info.py (reads) and send.py (the exchange) may
    hold an HTTP client, each pinned to the venue's own URLs, and nothing in the package names a halts feed."""
    for path in sorted(SRC.rglob("*.py")):
        tree = ast.parse(path.read_text())
        mods = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        mods |= {n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
        net = {
            m for m in mods if m.split(".")[0] in {"httpx", "urllib", "requests", "http", "socket", "aiohttp"}
        }
        if path.name == "approve.py":  # it listens on the loopback address and holds no client
            assert net == {"http.server"} and not re.search(
                r"https?://(?!\{HOST\}|\{self\.headers)", path.read_text()
            )
            continue
        assert not net or path.name in {"info.py", "send.py"}, (path.name, net)
        urls = set(re.findall(r"https?://[^\s\"']+", path.read_text()))
        if path.name in {"info.py", "send.py"}:
            assert urls <= VENUE_URLS, (path.name, urls - VENUE_URLS)
        text = path.read_text().lower()
        assert "rss" not in text or path.name == "halts.py", path.name
        assert "nasdaqtrader.com/rss" not in text and "halts.aspx" not in text, path.name
