"""Settlement date of US share trades, for brokers whose export only has the trade date.

US shares settle one business day after the trade (T+1, since 28 May 2024).
Weekends, exchange holidays and the two bank holidays on which nothing settles
(Columbus Day, Veterans Day) are skipped.
"""

from __future__ import annotations

from datetime import date, timedelta


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    first = date(year, month, 1)
    return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (n - 1))


def _good_friday(year: int) -> date:
    # Anonymous Gregorian algorithm for Easter Sunday.
    a, b, c = year % 19, year // 100, year % 100
    d, e = divmod(b, 4)
    g = (8 * b + 13) // 25
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    m = (32 + 2 * e + 2 * i - h - k) % 7
    n = (a + 11 * h + 22 * m) // 451
    month, day = divmod(h + m - 7 * n + 114, 31)
    return date(year, month, day + 1) - timedelta(days=2)


def _non_settlement_days(year: int) -> set[date]:
    monday, thursday = 0, 3
    days = {
        _nth_weekday(year, 1, monday, 3),     # Martin Luther King Jr.
        _nth_weekday(year, 2, monday, 3),     # Presidents' Day
        _good_friday(year),
        _nth_weekday(year, 6, monday, 1) - timedelta(days=7),  # Memorial Day
        _nth_weekday(year, 9, monday, 1),     # Labor Day
        _nth_weekday(year, 10, monday, 2),    # Columbus Day
        _nth_weekday(year, 11, thursday, 4),  # Thanksgiving
    }
    for month, day in ((1, 1), (6, 19), (7, 4), (11, 11), (12, 25)):
        holiday = date(year, month, day)
        if holiday.weekday() == 6:
            holiday += timedelta(days=1)
        elif holiday.weekday() == 5 and (month, day) in ((6, 19), (7, 4), (12, 25)):
            holiday -= timedelta(days=1)
        days.add(holiday)
    return days


def us_settlement_date(trade_date: date) -> date:
    day = trade_date + timedelta(days=1)
    while day.weekday() >= 5 or day in _non_settlement_days(day.year):
        day += timedelta(days=1)
    return day
