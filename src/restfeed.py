"""
restfeed.py
===========
v2.0: REST is used ONCE per index, to read the reference (09:15) candle of
the strikes during contract selection. Everything after that runs on the
WebSocket. There is no candle polling any more.

The request is the one tested with candles_live.py (18 Nov): from the
reference minute (to the second, whole minute) up to now, keeping a minute
only if the request covered it completely. Kite buckets candles from the
`from` time and cuts them at the `to` time, so `from` is always floored to
a whole minute and a minute counts only once `to` is past its end.
"""

from datetime import datetime, timedelta
from typing import List, Optional

import config
from strategy import Candle


def to_ist_naive(dt) -> datetime:
    """Kite returns tz-aware IST datetimes; the engine works in naive IST."""
    if getattr(dt, "tzinfo", None) is not None:
        return dt.astimezone(config.IST).replace(tzinfo=None)
    return dt


def floor_minute(dt: datetime) -> datetime:
    return dt.replace(second=0, microsecond=0)


def same_ohlc(a: Candle, b: Candle) -> bool:
    return (abs(a.open - b.open) < 1e-6 and abs(a.high - b.high) < 1e-6
            and abs(a.low - b.low) < 1e-6 and abs(a.close - b.close) < 1e-6)


def fetch_session(kite, token: int, session_start: datetime, now: datetime):
    """Every candle from session_start to now, INCLUDING the minute still
    forming. Returns (candles, to); minute m is complete only if
    m + 60 s <= to (is_closed)."""
    start = floor_minute(session_start)
    to = now.replace(microsecond=0)
    rows = kite.historical_data(token, start, to, "minute")
    out = {}
    for d in rows or []:
        m = to_ist_naive(d["date"]).replace(second=0, microsecond=0)
        if m >= start:
            out[m] = Candle(m, float(d["open"]), float(d["high"]),
                            float(d["low"]), float(d["close"]))
    return [out[m] for m in sorted(out)], to


def is_closed(minute: datetime, to: datetime) -> bool:
    """True if a request that ended at `to` covered the whole minute."""
    return minute + timedelta(minutes=1) <= to


def fetch_1m(kite, token: int, frm: datetime, to: datetime) -> List[Candle]:
    """1-minute candles between frm and to (used by verify_candles.py for a
    finished day). `frm` is floored to a whole minute."""
    frm = floor_minute(frm)
    to = to.replace(microsecond=0)
    rows = kite.historical_data(token, frm, to, "minute")
    out = []
    for d in rows or []:
        m = to_ist_naive(d["date"]).replace(second=0, microsecond=0)
        out.append(Candle(m, float(d["open"]), float(d["high"]),
                          float(d["low"]), float(d["close"])))
    return out


def fetch_minute(kite, token: int, minute: datetime,
                 now: Optional[datetime] = None) -> Optional[Candle]:
    """One complete 1-minute candle (the reference candle), or None if the
    minute is not complete yet or had no trades."""
    minute = floor_minute(minute)
    if now is None:
        now = config.now_ist().replace(tzinfo=None)
    candles, to = fetch_session(kite, token, minute, now)
    for c in candles:
        if c.minute == minute:
            return c if is_closed(minute, to) else None
    return None
