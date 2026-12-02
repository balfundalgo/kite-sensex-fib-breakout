"""
recovery.py
===========
v2.0 restart safety.

1. A state file, logs/state_YYYY-MM-DD.json, is rewritten every couple of
   seconds while the engine runs: every trade of the day (open and closed),
   the "0.5 already traded" flag per contract, and the loss / profit locks.
   After a restart (or Stop -> Start) the engine reloads it, so
     * open trades are managed again (SL, target, breakeven, square-off),
     * the day's P/L, loss lock and profit target carry on from where they were,
     * level 1 stays off if 0.5 was already traded.
   25 Nov: a restart at 13:43 dropped an open Bank Nifty PE trade.

   v2.1: the file is forced to disk on every save and the previous good copy
   is kept as state_YYYY-MM-DD.json.bak (2 Dec: the PC went down at 10:43 and
   the state file came back EMPTY, so the morning was lost). If both copies
   are unusable, the day's closed trades are rebuilt from the trades CSV and
   the 09:15 reference candles from the candles CSV.

   The 09:15 reference candle and the chosen contracts are saved too, and a
   restart the same day reuses them instead of reading the candle again
   (2 Dec: Zerodha corrected the 09:15 candle after 09:16, so the 12:03
   restart read a different low and every level above 1 moved, 652 -> 702).

2. LIVE: the saved trades are checked against Zerodha (positions + orders).
     * position gone at Zerodha -> the stop (or a manual exit) filled while
       the app was off: the trade is closed at that fill price
     * position still there, stop order no longer pending -> a new stop
     * position in the chosen contract with no saved trade -> adopted
       (entry = Zerodha average price, level = highest level at or below it)
"""

import csv
import dataclasses
import json
import os
import time
from typing import Optional

import config
from broker import Leg, Trade
from logger import logger

STOP_LIVE_STATES = ("TRIGGER PENDING", "OPEN", "AMO REQ RECEIVED", "MODIFY PENDING",
                    "OPEN PENDING", "VALIDATION PENDING", "PUT ORDER REQ RECEIVED")


def state_path(day: Optional[str] = None):
    day = day or config.now_ist().strftime("%Y-%m-%d")
    return config.LOG_DIR / f"state_{day}.json"


# ----------------------------------------------------------------------
# state file
# ----------------------------------------------------------------------
def trade_to_dict(t: Trade) -> dict:
    return dataclasses.asdict(t)


def trade_from_dict(d: dict) -> Trade:
    d = dict(d)
    legs = [Leg(**l) for l in d.pop("legs", [])]
    names = {f.name for f in dataclasses.fields(Trade)}
    t = Trade(**{k: v for k, v in d.items() if k in names})
    t.legs = legs
    return t


def _bak(path):
    return path.with_name(path.name + ".bak")


def save_state(data: dict, path=None, attempts: int = 3) -> bool:
    """Write to a temp file, force it to disk, keep the previous good file as
    .bak, then move the new one into place. A crash or power cut at any
    moment leaves at least one complete copy."""
    path = path or state_path()
    tmp = path.with_suffix(".tmp")
    text = json.dumps(data, indent=1, default=str)
    for i in range(attempts):
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(text)
                f.flush()
                os.fsync(f.fileno())
            if path.exists() and path.stat().st_size > 0:
                os.replace(path, _bak(path))
            os.replace(tmp, path)
            return True
        except OSError:
            time.sleep(0.2)
    logger.warning("could not save %s (file locked?)", path.name)
    return False


def _read_json(path) -> Optional[dict]:
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError) as e:
        logger.error("state file %s unreadable (%s)", path.name, e)
        return None


def load_state(path=None) -> Optional[dict]:
    """The state file, or its backup if the file is missing, empty or broken."""
    path = path or state_path()
    st = _read_json(path)
    if st is not None:
        return st
    st = _read_json(_bak(path))
    if st is not None:
        logger.warning("using the backup %s (saved at %s)", _bak(path).name, st.get("saved_at", "?"))
    return st


# ----------------------------------------------------------------------
# last resort: rebuild from the CSV logs
# ----------------------------------------------------------------------
def _csv_rows(prefix: str, day: str) -> list:
    rows = []
    for name in (f"{prefix}_{day}.csv", f"{prefix}_{day}_pending.csv"):
        p = config.LOG_DIR / name
        try:
            with open(p, newline="", encoding="utf-8") as f:
                rows.extend(csv.DictReader(f))
        except (OSError, ValueError):
            pass
    return rows


def _f(x, default=0.0):
    try:
        return float(x)
    except (TypeError, ValueError):
        return default


def trades_from_csv(mode: str, day: Optional[str] = None) -> list:
    """Today's closed trades from trades_<day>.csv (+ _pending.csv)."""
    day = day or config.now_ist().strftime("%Y-%m-%d")
    out = []
    for i, r in enumerate(_csv_rows("trades", day), 1):
        if r.get("mode") and r["mode"] != mode:
            continue
        qty = int(_f(r.get("qty")))
        tgt = r.get("target")
        t = Trade(id=i, side=r.get("side", ""), symbol=r.get("symbol", ""), level=_f(r.get("level")),
                  level_price=_f(r.get("level_price")), sl=_f(r.get("sl")),
                  target_level=None, target_price=None if tgt in (None, "", "NONE") else _f(tgt),
                  entry_time=r.get("entry_time", ""), signal_price=_f(r.get("entry_price")))
        t.legs = [Leg(account="csv", qty=qty, entry_price=_f(r.get("entry_price")),
                      exit_price=_f(r.get("exit_price")), closed=True)]
        t.exit_time = r.get("exit_time")
        t.reason = r.get("reason", "")
        t.status = "CLOSED"
        out.append(t)
    return out


def refs_from_csv(day: Optional[str] = None) -> dict:
    """{side key: {'symbol', 'minute', 'open', 'high', 'low', 'close'}} - the
    FIRST reference candle logged today per contract."""
    day = day or config.now_ist().strftime("%Y-%m-%d")
    refs = {}
    for r in _csv_rows("candles", day):
        if r.get("event") == "REFERENCE" and r.get("side") not in refs:
            refs[r["side"]] = {"symbol": r.get("symbol"), "minute": r.get("minute"),
                               "open": _f(r.get("open")), "high": _f(r.get("high")),
                               "low": _f(r.get("low")), "close": _f(r.get("close"))}
    return refs


# ----------------------------------------------------------------------
# Zerodha checks (LIVE)
# ----------------------------------------------------------------------
def broker_positions(kite) -> dict:
    """{tradingsymbol: {'qty': net qty, 'avg': average price}} for open positions."""
    out = {}
    for p in (kite.positions() or {}).get("net", []):
        q = int(p.get("quantity") or 0)
        if q:
            out[p["tradingsymbol"]] = {"qty": q, "avg": float(p.get("average_price") or 0),
                                       "product": p.get("product")}
    return out


def _ts(o):
    return str(o.get("order_timestamp") or o.get("exchange_timestamp") or "")


def last_sell_fill(orders: list, symbol: str) -> Optional[float]:
    fills = [o for o in orders if o.get("tradingsymbol") == symbol
             and o.get("transaction_type") == "SELL" and o.get("status") == "COMPLETE"]
    if not fills:
        return None
    o = max(fills, key=_ts)
    return float(o.get("average_price") or 0) or None


def open_stop(orders: list, symbol: str) -> Optional[str]:
    live = [o for o in orders if o.get("tradingsymbol") == symbol
            and o.get("transaction_type") == "SELL" and o.get("status") in STOP_LIVE_STATES
            and o.get("order_type") in ("SL", "SL-M")]
    if not live:
        return None
    return max(live, key=_ts)["order_id"]


def stop_status(orders: list, order_id: Optional[str]) -> Optional[str]:
    for o in orders:
        if o.get("order_id") == order_id:
            return o.get("status")
    return None


def level_for_price(prices: list, tradable, price: float):
    """Highest tradable level at or below `price`; else the lowest tradable."""
    ok = [(l, p) for l, p in prices if tradable(l)]
    below = [(l, p) for l, p in ok if p <= price]
    if below:
        return below[-1]
    return ok[0] if ok else (None, None)
