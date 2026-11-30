"""
strategy.py
===========
The rules from the spec, with no broker, network or GUI in here, so every
rule can be tested offline (see test_logic.py).

v2.0 rules:
  * reference = the 09:15 one-minute candle of the chosen CE and PE (REST, once)
  * contract  = premium (09:15 close) in [min, max], closest to target (500)
  * Day High = H + sqrt(H), Day Low = L - sqrt(L), decimals cut off
      550 -> 550 + 23.45 = 573.45 -> 573      460 -> 460 - 21.45 = 438.55 -> 438
  * levels 0, 0.5, 1, 1.618, 2.618 ... 10.618 from Day Low (0) to Day High (1)
  * no trade below 0.5
  * level 1 is traded only if no trade was taken at 0.5 that day ("missed
    0.5"). Once any 0.5 trade happens, level 1 is off until the next day,
    so a 0.5 trade targets 1.618.
  * BUY the moment a tick crosses UP through a tradable level (WebSocket LTP,
    no candle check). Price already above a level must come back below it
    and cross again.
  * SL = broken level - 10
  * target = next tradable level; reaching it exits and opens a new trade
    there (no limit on trades)
  * 10.618 (top level): no target, SL only, runs to square-off
  * downward breaks never trade; CE and PE are fully independent

Breakeven:
  Once price has covered `breakeven_pct` of the way from the entry price to
  the target, the SL moves up to the entry price. Once per trade; never moves
  the SL down; not used on the top level (no target).
"""

import math
from dataclasses import dataclass
from typing import Optional

from config import BACKUP_LEVEL, FIB_LEVELS, FIRST_LEVEL, MIN_TRADE_LEVEL


# ----------------------------------------------------------------------
# math
# ----------------------------------------------------------------------
def day_high(h: float) -> float:
    """H + sqrt(H), decimals cut off."""
    return float(math.floor(h + math.sqrt(h)))


def day_low(l: float) -> float:
    """L - sqrt(L), decimals cut off."""
    return float(math.floor(l - math.sqrt(l)))


def fib_prices(dh: float, dl: float, levels=FIB_LEVELS) -> list:
    """[(level, price)] ascending. 0 = Day Low, 1 = Day High."""
    rng = dh - dl
    return [(lvl, dl + lvl * rng) for lvl in levels]


def round_down_tick(x: float, tick: float = 0.05) -> float:
    return round(math.floor(round(x / tick, 6)) * tick, 2)


def round_up_tick(x: float, tick: float = 0.05) -> float:
    return round(math.ceil(round(x / tick, 6)) * tick, 2)


def pick_contract(cands: list, lo: float, hi: float, target: float):
    """cands: [{'premium': float, ...}]. Premium inside [lo, hi], closest to target."""
    ok = [c for c in cands if c.get("premium") and lo <= c["premium"] <= hi]
    if not ok:
        return None
    return min(ok, key=lambda c: (abs(c["premium"] - target), c["premium"]))


def walk_to_target(n: int, start: int, close_at, target: float, cheaper: int,
                   max_fetch: int = 20) -> dict:
    """
    Find the strikes whose 09:15 close sits either side of `target`.

    Strikes are indexed 0..n-1 in strike order. `cheaper` is the index step
    in which the premium falls: +1 for CE (higher strike, cheaper), -1 for PE.
    close_at(i) returns that strike's 09:15 close, or None if it has none.

    Starting at `start` (the strike whose CURRENT price is nearest the
    target), step towards the target until the 09:15 close crosses it, then
    check one strike beyond, so a late start finds the same contract as an
    on-time start.

    Returns {index: close} for every strike read (close may be None).
    """
    got = {}

    def get(i):
        if 0 <= i < n and i not in got and len(got) < max_fetch:
            got[i] = close_at(i)
        return got.get(i)

    i, direction = start, None
    while 0 <= i < n and len(got) < max_fetch:
        c = get(i)
        if c is None:
            if i not in got:
                break                              # fetch limit reached
            i += direction or cheaper              # no candle: keep going the same way
            continue
        step = cheaper if c > target else -cheaper
        if direction is not None and step != direction:
            get(i + direction)                     # crossed: one more beyond, for safety
            break
        direction = step
        i += step
    return got


# ----------------------------------------------------------------------
# candles (only the REST reference candle)
# ----------------------------------------------------------------------
@dataclass
class Candle:
    minute: object          # datetime truncated to the minute
    open: float
    high: float
    low: float
    close: float

    @property
    def green(self) -> bool:
        return self.close > self.open


# ----------------------------------------------------------------------
# per-side state machine
# ----------------------------------------------------------------------
@dataclass
class Position:
    level: float
    level_price: float
    sl: float
    target_level: Optional[float]
    target_price: Optional[float]
    breakeven: bool = False      # SL already moved to entry


class SideStrategy:
    def __init__(self, side: str, prices: list, sl_points: float = 10.0,
                 tick: float = 0.05, min_level: float = MIN_TRADE_LEVEL):
        self.side = side
        self.prices = prices                     # [(level, price)] ascending
        self.sl_points = sl_points
        self.tick = tick
        self.min_level = min_level
        self.position: Optional[Position] = None
        self.prev_ltp: Optional[float] = None
        self.first_level_traded = False          # a 0.5 trade happened today

    # -- level rules ----------------------------------------------------
    def tradable(self, level: float) -> bool:
        if level < self.min_level:
            return False
        if level == BACKUP_LEVEL and self.first_level_traded:
            return False                         # level 1 only if 0.5 was missed
        return True

    def crossed_up(self, prev: float, ltp: float) -> list:
        """Tradable levels a move from prev to ltp crossed upward."""
        return [(lvl, p) for lvl, p in self.prices
                if self.tradable(lvl) and prev <= p < ltp]

    def _next_level(self, level: float):
        for lvl, p in self.prices:
            if lvl > level and self.tradable(lvl):
                return lvl, p
        return None, None

    def _open(self, level: float, level_price: float) -> Position:
        if level == FIRST_LEVEL:
            self.first_level_traded = True       # level 1 is off from now on
        tl, tp = self._next_level(level)
        self.position = Position(
            level=level,
            level_price=level_price,
            sl=round_down_tick(level_price - self.sl_points, self.tick),
            target_level=tl,
            target_price=tp,
        )
        return self.position

    def reset_cross(self) -> None:
        """Forget the last price (after a feed stall), so a jump across a
        level while the feed was down is not taken as a fresh cross."""
        self.prev_ltp = None

    # -- main entry -----------------------------------------------------
    def on_tick(self, ltp: float, entries_allowed: bool) -> list:
        """Returns actions: {'kind': 'ENTER'|'EXIT'|'ROLL', ...}"""
        prev, self.prev_ltp = self.prev_ltp, ltp
        pos = self.position

        if pos is not None and ltp <= pos.sl:    # the stop works even on a first tick
            self.position = None
            return [{"kind": "EXIT", "reason": "BREAKEVEN SL" if pos.breakeven else "SL",
                     "price": ltp, "old": pos}]
        if prev is None:
            return []                            # need a previous tick to see a cross

        if pos is not None:
            if pos.target_price is not None and ltp >= pos.target_price:
                crossed = self.crossed_up(prev, ltp)
                if crossed and entries_allowed:
                    lvl, p = crossed[-1]
                    new = self._open(lvl, p)
                    return [{"kind": "ROLL", "reason": "TARGET", "price": ltp,
                             "old": pos, "position": new}]
                self.position = None
                return [{"kind": "EXIT", "reason": "TARGET", "price": ltp, "old": pos}]
            return []

        if not entries_allowed:
            return []
        crossed = self.crossed_up(prev, ltp)
        if crossed:
            lvl, p = crossed[-1]
            return [{"kind": "ENTER", "reason": f"BREAK {lvl:g}", "price": ltp,
                     "position": self._open(lvl, p)}]
        return []

    def check_breakeven(self, ltp: float, entry: Optional[float], pct: float):
        """Move the SL to the entry price once price has covered `pct` % of the
        way from entry to target. Returns a BREAKEVEN action, or None."""
        pos = self.position
        if (pos is None or pos.breakeven or pos.target_price is None or not pct
                or pct <= 0 or entry is None or ltp is None):
            return None
        span = pos.target_price - entry
        if span <= 0:
            return None                          # filled at/above the target: nothing to protect
        trigger = entry + span * pct / 100.0
        if ltp < trigger:
            return None
        pos.breakeven = True
        new_sl = round_up_tick(entry, self.tick)
        if new_sl <= pos.sl:
            return None                          # never move the SL down
        old = pos.sl
        pos.sl = new_sl
        return {"kind": "BREAKEVEN", "sl": new_sl, "old_sl": old, "trigger": trigger,
                "entry": entry, "price": ltp}

    def force_exit(self, reason: str, ltp: float) -> list:
        pos, self.position = self.position, None
        if pos is None:
            return []
        return [{"kind": "EXIT", "reason": reason, "price": ltp, "old": pos}]

    def restore(self, pos: Optional[Position], first_level_traded: bool) -> None:
        """Bring back an open position after a restart (from the saved state)."""
        self.position = pos
        self.first_level_traded = bool(first_level_traded)
        self.prev_ltp = None
