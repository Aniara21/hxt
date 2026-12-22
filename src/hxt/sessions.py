"""Which session a deployer market's underlying is in, from dated tables: the deployer prices it from an external
market (regular or extended session) or from its own internal pricing (the external market is closed).

The tool uses this for one decision: outside the sessions the user allows, it only reduces (`guard.py`).

**Classes.** The `xyz` deployer's specification index gives each market's external session hours. Three kinds of
hours cover the US markets and the CME-style commodities and indices (ET is America/New_York, daylight saving
included):

- `us_24_5`: pre-market 04:00–09:30, regular 09:30–16:00, post-market 16:00–20:00, overnight 20:05–04:00, from
  Sunday 20:05 to Friday 20:00. 20:00–20:05 is internal.
- `us_regular`: regular hours only, Monday to Friday 09:30–16:00.
- `cme`: Sunday 18:00 to Friday 17:00, with a daily break 17:00–18:00.

Every other market (Asian equities and indices, FX, Brent) is `unknown`: the tool refuses to open exposure on it
until the user names its class in the configuration.

**Holidays.** One table of NYSE full-day holidays and early closes (13:00), 2026 and 2027. The rules below were
checked to close the market at least wherever the deployer's own 2026 holiday page does (some hours the deployer
prices externally are treated as internal: the error is on the safe side):

- `us_24_5`: on a holiday, internal from 20:00 the evening before to 20:05 on the day; on an early close, regular
  ends at 13:00 and the rest of the day and the overnight that follows are internal.
- `us_regular`: closed on a holiday; on an early close, regular ends at 13:00.
- `cme`: on a holiday, internal from 17:00 the evening before to 18:00 on the day; on an early close, internal from
  13:00 to 18:00.

**Expiry.** A time whose ET date, or the next ET date, is outside the table's years is `unknown`. Nothing guesses
a future holiday.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from enum import StrEnum
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")


class Phase(StrEnum):
    REGULAR = "regular"  # the external market's main session
    EXTENDED = "extended"  # an external session outside the main one (pre, post, overnight)
    INTERNAL = "internal"  # the external market is closed; the deployer prices internally
    UNKNOWN = "unknown"  # no table covers this market or this date


US_24_5 = "us_24_5"
US_REGULAR = "us_regular"
CME = "cme"
CLASSES = frozenset({US_24_5, US_REGULAR, CME})


@dataclass(frozen=True)
class HolidayTable:
    holidays: frozenset[date]
    early_closes: frozenset[date]
    first: date
    last: date
    source: str

    def covers(self, d: date) -> bool:
        return self.first <= d <= self.last


#: NYSE full-day holidays and 13:00 early closes, 2026–2027.
NYSE = HolidayTable(
    holidays=frozenset(
        date.fromisoformat(s)
        for s in (
            "2026-01-01",
            "2026-01-19",
            "2026-02-16",
            "2026-04-03",
            "2026-05-25",
            "2026-06-19",
            "2026-07-03",
            "2026-09-07",
            "2026-11-26",
            "2026-12-25",
            "2027-01-01",
            "2027-01-18",
            "2027-02-15",
            "2027-03-26",
            "2027-05-31",
            "2027-06-18",
            "2027-07-05",
            "2027-09-06",
            "2027-11-25",
            "2027-12-24",
        )
    ),
    early_closes=frozenset(date.fromisoformat(s) for s in ("2026-11-27", "2026-12-24", "2027-11-26")),
    first=date(2026, 1, 1),
    last=date(2027, 12, 31),
    source="NYSE holidays and early closes 2026-2027",
)

#: Session class of each `xyz` market, from the deployer's specification index as read on 2026-12-15 (the table's
#: date: `TABLE_DATE`). A market the index does not list, or whose hours it does not state in one of these classes,
#: is `unknown` until this table, or the user's configuration, names it.
TABLE_DATE = date(2026, 12, 15)
SESSION_CLASS: Mapping[str, str] = {
    **dict.fromkeys(
        (
            "xyz:CL",
            "xyz:COPPER",
            "xyz:GOLD",
            "xyz:HO",
            "xyz:NATGAS",
            "xyz:PALLADIUM",
            "xyz:PLATINUM",
            "xyz:SILVER",
            "xyz:SP500",
            "xyz:XYZ100",
        ),
        CME,
    ),
    **dict.fromkeys(
        (
            "xyz:AAOI",
            "xyz:AAPL",
            "xyz:AMAT",
            "xyz:AMD",
            "xyz:AMZN",
            "xyz:ANT",
            "xyz:ARM",
            "xyz:ASML",
            "xyz:AVGO",
            "xyz:BABA",
            "xyz:BE",
            "xyz:BMNR",
            "xyz:COIN",
            "xyz:COST",
            "xyz:CRCL",
            "xyz:CRWD",
            "xyz:CRWV",
            "xyz:CVX",
            "xyz:DELL",
            "xyz:DRAM",
            "xyz:EWJ",
            "xyz:EWT",
            "xyz:EWY",
            "xyz:EWZ",
            "xyz:GEV",
            "xyz:GLW",
            "xyz:GME",
            "xyz:GOOGL",
            "xyz:HIMS",
            "xyz:HOOD",
            "xyz:IBM",
            "xyz:INTC",
            "xyz:IREN",
            "xyz:KSTR",
            "xyz:LITE",
            "xyz:LLY",
            "xyz:LRCX",
            "xyz:MAGS",
            "xyz:META",
            "xyz:MRNA",
            "xyz:MRVL",
            "xyz:MSFT",
            "xyz:MSTR",
            "xyz:MU",
            "xyz:MUU",
            "xyz:NBIS",
            "xyz:NET",
            "xyz:NFLX",
            "xyz:NOK",
            "xyz:NOW",
            "xyz:NVDA",
            "xyz:ORCL",
            "xyz:PANW",
            "xyz:PLTR",
            "xyz:QCOM",
            "xyz:RDDT",
            "xyz:RIVN",
            "xyz:RKLB",
            "xyz:SMH",
            "xyz:SNDK",
            "xyz:SNXX",
            "xyz:STRC",
            "xyz:TLT",
            "xyz:TQQQ",
            "xyz:TSLA",
            "xyz:TSM",
            "xyz:TTWO",
            "xyz:UMC",
            "xyz:WDC",
            "xyz:XBI",
            "xyz:XLE",
        ),
        US_24_5,
    ),
    **dict.fromkeys(
        (
            "xyz:BB",
            "xyz:BIRD",
            "xyz:BOT",
            "xyz:BX",
            "xyz:DKNG",
            "xyz:EBAY",
            "xyz:ICE",
            "xyz:NCLD",
            "xyz:SHAZ",
            "xyz:URNM",
            "xyz:ZM",
        ),
        US_REGULAR,
    ),
}

_SUN, _FRI, _SAT = 6, 4, 5


def _t(h: int, m: int = 0) -> time:
    return time(h, m)


def _us_24_5(d: date, tod: time, table: HolidayTable) -> Phase:
    def overnight_open(evening: date) -> bool:
        # the overnight session that starts at 20:05 on `evening` and ends at 04:00 the next day
        return (
            evening.weekday() in (_SUN, 0, 1, 2, 3)
            and evening not in table.early_closes
            and evening + timedelta(days=1) not in table.holidays
        )

    if tod < _t(4):
        return Phase.EXTENDED if overnight_open(d - timedelta(days=1)) else Phase.INTERNAL
    evening = Phase.EXTENDED if tod >= _t(20, 5) and overnight_open(d) else Phase.INTERNAL
    if d.weekday() in (_SAT, _SUN) or d in table.holidays:
        return evening if tod >= _t(20, 5) else Phase.INTERNAL
    if d in table.early_closes:
        if tod < _t(9, 30):
            return Phase.EXTENDED
        return Phase.REGULAR if tod < _t(13) else Phase.INTERNAL
    if tod < _t(9, 30):
        return Phase.EXTENDED
    if tod < _t(16):
        return Phase.REGULAR
    if tod < _t(20):
        return Phase.EXTENDED
    return evening


def _us_regular(d: date, tod: time, table: HolidayTable) -> Phase:
    if d.weekday() in (_SAT, _SUN) or d in table.holidays:
        return Phase.INTERNAL
    close = _t(13) if d in table.early_closes else _t(16)
    return Phase.REGULAR if _t(9, 30) <= tod < close else Phase.INTERNAL


def _cme(d: date, tod: time, table: HolidayTable) -> Phase:
    w = d.weekday()
    if w == _SAT or (w == _FRI and tod >= _t(17)) or (w == _SUN and tod < _t(18)):
        return Phase.INTERNAL
    if _t(17) <= tod < _t(18):
        return Phase.INTERNAL
    if d in table.holidays and tod < _t(18):
        return Phase.INTERNAL
    if d + timedelta(days=1) in table.holidays and tod >= _t(17):
        return Phase.INTERNAL
    if d in table.early_closes and _t(13) <= tod < _t(18):
        return Phase.INTERNAL
    return Phase.REGULAR


_RULES = {US_24_5: _us_24_5, US_REGULAR: _us_regular, CME: _cme}


def phase_of_class(cls: str, at: datetime, table: HolidayTable = NYSE) -> Phase:
    if cls not in CLASSES:
        raise ValueError(f"unknown session class {cls!r}; one of {sorted(CLASSES)}")
    if at.tzinfo is None or at.utcoffset() is None:
        raise ValueError("a session needs an aware datetime")
    local = at.astimezone(ET)
    d = local.date()
    if not (table.covers(d) and table.covers(d + timedelta(days=1)) and table.covers(d - timedelta(days=1))):
        return Phase.UNKNOWN
    return _RULES[cls](d, local.time(), table)


def session_class(coin: str, declared: Mapping[str, str] | None = None) -> str | None:
    """The market's class: the user's declaration first, then the shipped table; None when neither names it."""
    if declared and coin in declared:
        cls = declared[coin]
        if cls not in CLASSES:
            raise ValueError(f"{coin}: declared session class {cls!r} is not one of {sorted(CLASSES)}")
        return cls
    return SESSION_CLASS.get(coin)


def phase(
    coin: str, at: datetime, declared: Mapping[str, str] | None = None, table: HolidayTable = NYSE
) -> Phase:
    cls = session_class(coin, declared)
    return Phase.UNKNOWN if cls is None else phase_of_class(cls, at, table)
