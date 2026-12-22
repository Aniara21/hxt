"""sessions.py on a fixed clock: every US session edge, early closes, both 2027 daylight-saving weeks, the CME daily
break, expiry, and coverage of every closure on the deployer's own 2026 holiday page."""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta

import pytest

from hxt import sessions as ss
from hxt.sessions import CME, ET, US_24_5, US_REGULAR, Phase

R, X, INT, UNK = Phase.REGULAR, Phase.EXTENDED, Phase.INTERNAL, Phase.UNKNOWN


def et(day: str, hm: str) -> datetime:
    h, m = map(int, hm.split(":"))
    return datetime.combine(date.fromisoformat(day), time(h, m), tzinfo=ET)


# 2026-12-16 is an ordinary Wednesday.
@pytest.mark.parametrize(
    ("hm", "want"),
    [
        ("00:00", X),
        ("03:59", X),
        ("04:00", X),
        ("09:29", X),
        ("09:30", R),
        ("15:59", R),
        ("16:00", X),
        ("19:59", X),
        ("20:00", INT),
        ("20:04", INT),
        ("20:05", X),
        ("23:59", X),
    ],
)
def test_us_24_5_edges_on_an_ordinary_day(hm, want):
    assert ss.phase_of_class(US_24_5, et("2026-12-16", hm)) is want


@pytest.mark.parametrize(
    ("day", "hm", "want"),
    [
        ("2026-12-18", "19:59", X),  # Friday post-market
        ("2026-12-18", "20:05", INT),  # no Friday overnight
        ("2026-12-19", "12:00", INT),  # Saturday
        ("2026-12-20", "20:04", INT),  # Sunday before the open
        ("2026-12-20", "20:05", X),  # Sunday overnight opens the week
        ("2026-12-21", "03:00", X),
    ],
)
def test_us_24_5_week_edges(day, hm, want):
    assert ss.phase_of_class(US_24_5, et(day, hm)) is want


@pytest.mark.parametrize(
    ("day", "hm", "want"),
    [
        ("2026-12-16", "09:29", INT),
        ("2026-12-16", "09:30", R),
        ("2026-12-16", "15:59", R),
        ("2026-12-16", "16:00", INT),
        ("2026-12-16", "20:30", INT),
        ("2026-12-19", "12:00", INT),
        ("2026-11-27", "12:59", R),  # early close
        ("2026-11-27", "13:00", INT),
        ("2026-11-26", "12:00", INT),  # Thanksgiving
    ],
)
def test_us_regular(day, hm, want):
    assert ss.phase_of_class(US_REGULAR, et(day, hm)) is want


@pytest.mark.parametrize(
    ("day", "hm", "want"),
    [
        ("2026-12-16", "16:59", R),
        ("2026-12-16", "17:00", INT),  # daily break
        ("2026-12-16", "17:59", INT),
        ("2026-12-16", "18:00", R),
        ("2026-12-18", "16:59", R),
        ("2026-12-18", "17:00", INT),  # Friday close
        ("2026-12-19", "12:00", INT),
        ("2026-12-20", "17:59", INT),
        ("2026-12-20", "18:00", R),  # Sunday open
    ],
)
def test_cme(day, hm, want):
    assert ss.phase_of_class(CME, et(day, hm)) is want


@pytest.mark.parametrize(
    ("day", "hm", "want"),
    [
        ("2026-11-27", "09:29", X),
        ("2026-11-27", "09:30", R),
        ("2026-11-27", "12:59", R),
        ("2026-11-27", "13:00", INT),  # no post-market after an early close
        ("2026-12-24", "12:59", R),
        ("2026-12-24", "16:30", INT),
        ("2026-12-24", "21:00", INT),  # the overnight into Christmas is closed
        ("2026-12-25", "10:00", INT),
        ("2026-11-25", "19:59", X),  # post-market before Thanksgiving is open
        ("2026-11-25", "20:05", INT),  # its overnight is closed
        ("2026-01-19", "20:05", X),  # the evening of a holiday reopens
    ],
)
def test_us_24_5_holidays_and_early_closes(day, hm, want):
    assert ss.phase_of_class(US_24_5, et(day, hm)) is want


@pytest.mark.parametrize(("sunday", "before", "after"), [("2027-03-14", 14, 13), ("2027-11-07", 13, 14)])
def test_both_2027_dst_weeks_keep_the_open_at_09_30_et(sunday, before, after):
    """09:30 ET is 14:30Z under EST and 13:30Z under EDT; the open follows the clock, not UTC."""
    s = date.fromisoformat(sunday)
    fri_before, mon_after = s - timedelta(days=2), s + timedelta(days=1)
    for d, hour_utc in ((fri_before, before), (mon_after, after)):
        open_utc = datetime.combine(d, time(hour_utc, 30), tzinfo=UTC)
        assert ss.phase_of_class(US_REGULAR, open_utc) is R
        assert ss.phase_of_class(US_REGULAR, open_utc - timedelta(minutes=1)) is INT
    # the Sunday itself: the 24/5 week still opens at 20:05 local
    assert ss.phase_of_class(US_24_5, et(sunday, "20:05")) is X


def test_expiry_and_inputs():
    assert ss.phase_of_class(US_24_5, et("2027-12-31", "10:00")) is UNK  # the next day is past the table
    assert ss.phase_of_class(US_24_5, et("2027-12-30", "10:00")) is R
    assert ss.phase_of_class(CME, et("2025-12-31", "10:00")) is UNK
    assert ss.phase_of_class(CME, et("2026-01-01", "10:00")) is UNK  # the previous day is outside
    with pytest.raises(ValueError):
        ss.phase_of_class(CME, datetime(2026, 12, 16, 10, 0))
    with pytest.raises(ValueError):
        ss.phase_of_class("fx", et("2026-12-16", "10:00"))


def test_market_lookup_and_declarations():
    t = et("2026-12-16", "10:00")
    assert ss.phase("xyz:TSLA", t) is R
    assert ss.phase("xyz:GOLD", t) is R
    assert ss.phase("xyz:SKHX", t) is UNK  # Korean session: not shipped
    assert ss.phase("xyz:KRE", t) is UNK  # listed after the table
    assert ss.phase("xyz:KRE", t, declared={"xyz:KRE": US_REGULAR}) is R
    assert ss.phase("xyz:TSLA", et("2026-12-16", "17:00"), declared={"xyz:TSLA": US_REGULAR}) is INT
    with pytest.raises(ValueError):
        ss.phase("xyz:KRE", t, declared={"xyz:KRE": "always"})


def test_class_table_is_disjoint_and_named():
    assert set(ss.SESSION_CLASS.values()) == ss.CLASSES
    assert all(c.startswith("xyz:") for c in ss.SESSION_CLASS)


# --- the deployer's 2026 holiday page: every window it closes, the rules close too ----------------------------

# ET windows (day, start, end) closed on the page, for the US equity classes (pre, regular, post on a closed
# day; post after an early close; overnight sessions listed as closed, by the evening they start).
_EQ_CLOSED_DAYS = ["01-01", "01-19", "02-16", "04-03", "05-25", "06-19", "07-03", "09-07", "11-26", "12-25"]
_EQ_EARLY = ["11-27", "12-24"]
# The page lists the overnight closure before Independence Day as "July 3 (Thursday ...)": July 3 2026 is a
# Friday, so both readings are checked.
_OVERNIGHT_CLOSED = ["01-18", "02-15", "04-02", "05-24", "06-18", "07-02", "07-03", "09-06", "11-25", "12-24"]
# Futures: the union of the closures on the page's futures, base-metals and energy tables.
_FUTURES_CLOSED = [
    ("01-01", "00:00", "24:00"),
    ("01-19", "13:00", "18:00"),
    ("02-16", "13:00", "18:00"),
    ("04-02", "17:00", "24:00"),
    ("04-03", "00:00", "24:00"),
    ("05-25", "13:00", "18:00"),
    ("06-19", "13:00", "24:00"),
    ("07-03", "13:00", "24:00"),
    ("09-07", "13:00", "18:00"),
    ("11-26", "13:00", "18:00"),
    ("11-27", "13:15", "24:00"),
    ("12-24", "13:15", "24:00"),
    ("12-25", "00:00", "24:00"),
    ("12-31", "17:00", "24:00"),
]


def _minutes(day: str, start: str, end: str, step: int = 5):
    d = date.fromisoformat(f"2026-{day}")
    t = et(d.isoformat(), start)
    stop = et(d.isoformat(), "00:00") + timedelta(days=1) if end == "24:00" else et(d.isoformat(), end)
    while t < stop:
        yield t
        t += timedelta(minutes=step)


def _not_external(cls, at):
    return ss.phase_of_class(cls, at) in (INT, UNK)


def test_rules_close_every_equity_window_the_page_closes():
    for cls in (US_24_5, US_REGULAR):
        for day in _EQ_CLOSED_DAYS:
            assert all(_not_external(cls, t) for t in _minutes(day, "04:00", "20:00")), (cls, day)
        for day in _EQ_EARLY:
            assert all(_not_external(cls, t) for t in _minutes(day, "13:00", "20:00")), (cls, day)
    for day in _OVERNIGHT_CLOSED:
        assert all(_not_external(US_24_5, t) for t in _minutes(day, "20:05", "24:00")), day
        nxt = (date.fromisoformat(f"2026-{day}") + timedelta(days=1)).strftime("%m-%d")
        assert all(_not_external(US_24_5, t) for t in _minutes(nxt, "00:00", "04:00")), day


def test_rules_close_every_futures_window_the_page_closes():
    for day, start, end in _FUTURES_CLOSED:
        assert all(_not_external(CME, t) for t in _minutes(day, start, end)), (day, start, end)


def test_rules_are_not_always_closed():
    """The coverage tests above would pass for a rule that always says internal: count external hours."""
    d, external = date(2026, 1, 2), {US_24_5: 0, US_REGULAR: 0, CME: 0}
    while d < date(2026, 12, 31):
        for cls in external:
            for h in range(24):
                if ss.phase_of_class(cls, datetime.combine(d, time(h, 30), tzinfo=ET)) in (R, X):
                    external[cls] += 1
        d += timedelta(days=1)
    # samples at :30 on about 250 trading days: 24/5 ~ 24 a weekday, regular 7 (09:30 to 15:30), CME ~ 23
    assert 5800 < external[US_24_5] < 6100
    assert 1700 < external[US_REGULAR] < 1800
    assert 5600 < external[CME] < 5900


def test_the_shipped_table_is_the_refreshed_index_of_2026_12_15():
    from datetime import date

    from hxt.sessions import SESSION_CLASS, TABLE_DATE

    assert date(2026, 12, 15) == TABLE_DATE
    assert (
        SESSION_CLASS["xyz:TQQQ"] == "us_24_5" and SESSION_CLASS["xyz:ANT"] == "us_24_5"
    )  # new in the index
    # the index moved these off 24/5: to 23/5 with a daily internal session it does not time, or to 16/5
    for coin in ("xyz:KORU", "xyz:SOXL", "xyz:PURRDAT", "xyz:USAR", "xyz:LYTE", "xyz:TWST"):
        assert coin not in SESSION_CLASS
    assert len(SESSION_CLASS) == 92
