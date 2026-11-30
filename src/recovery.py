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

2. LIVE: the saved trades are checked against Zerodha (positions + orders).
     * position gone at Zerodha -> the stop (or a manual exit) filled while
       the app was off: the trade is closed at that fill price
     * position still there, stop order no longer pending -> a new stop
     * position in the chosen contract with no saved trade -> adopted
       (entry = Zerodha average price, level = highest level at or below it)
"""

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


def save_state(data: dict, path=None, attempts: int = 3) -> bool:
    """Atomic write (temp file + replace), retried if the file is locked."""
    path = path or state_path()
    tmp = path.with_suffix(".tmp")
    for i in range(attempts):
        try:
            tmp.write_text(json.dumps(data, indent=1, default=str), encoding="utf-8")
            os.replace(tmp, path)
            return True
        except OSError:
            time.sleep(0.2)
    logger.warning("could not save %s (file locked?)", path.name)
    return False


def load_state(path=None) -> Optional[dict]:
    path = path or state_path()
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        logger.error("state file %s unreadable (%s); starting fresh", path.name, e)
        return None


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
