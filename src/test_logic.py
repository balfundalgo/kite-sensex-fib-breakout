"""
test_logic.py
=============
Offline checks of every rule. No broker, no network, no GUI.

    python3 src/test_logic.py

CI runs this on Ubuntu before building the EXE; the build only happens
if everything passes. Logs and state files of the test go to a temp folder.
"""

import json
import math
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import config  # noqa: E402

config.LOG_DIR = Path(tempfile.mkdtemp(prefix="fibtest_"))   # keep the real logs clean

from strategy import (Candle, Position, SideStrategy, day_high, day_low,  # noqa: E402
                      fib_prices, pick_contract, round_down_tick, walk_to_target)
from restfeed import (fetch_1m, fetch_minute, fetch_session, floor_minute,  # noqa: E402
                      is_closed, same_ohlc, to_ist_naive)

PASSED = 0
FAILED = 0


def check(name, cond):
    global PASSED, FAILED
    if cond:
        PASSED += 1
    else:
        FAILED += 1
        print(f"FAIL  {name}")


def near(a, b, tol=0.01):
    return a is not None and b is not None and abs(a - b) <= tol


# ================================================================ v2.0 formula
check("Day High 550 -> 573 (573.45, decimals cut)", day_high(550) == 573.0)
check("Day Low 460 -> 438 (438.55, decimals cut, not rounded)", day_low(460) == 438.0)
check("Day High cuts, never rounds up (H + sqrt H = x.99)",
      day_high(99.0) == math.floor(99 + math.sqrt(99)))
check("whole-number results", day_high(497.30) == float(int(day_high(497.30))))

LV = fib_prices(573.0, 438.0)
lv = dict(LV)
check("13 levels", len(LV) == 13)
check("level list", [l for l, _ in LV] == [0.0, 0.5, 1.0, 1.618, 2.618, 3.618, 4.618,
                                           5.618, 6.618, 7.618, 8.618, 9.618, 10.618])
check("0 = Day Low 438", lv[0.0] == 438.0)
check("0.5 = 505.50", near(lv[0.5], 505.50))
check("1 = Day High 573", near(lv[1.0], 573.0))
check("1.618 = 656.43", near(lv[1.618], 656.43))
check("2.618 = 791.43", near(lv[2.618], 791.43))
check("10.618 = 1871.43", near(lv[10.618], 1871.43))
check("old levels gone (0.2, 0.8, 1.309)", not ({0.2, 0.8, 1.309} & set(lv)))
check("ascending", all(LV[i][1] < LV[i + 1][1] for i in range(12)))
check("round down tick", round_down_tick(495.5) == 495.50 and round_down_tick(646.43) == 646.40)


# ================================================================ entries (ticks only)
def fresh(first=None):
    st = SideStrategy("SENSEX CE", LV, 10.0, 0.05)
    if first is not None:
        st.on_tick(first, True)
    return st


st = fresh(500.0)
acts = st.on_tick(506.0, True)
check("cross of 0.5 buys at once (no candle check)", acts and acts[0]["kind"] == "ENTER"
      and st.position.level == 0.5)
check("SL = 0.5 level - 10 = 495.50", st.position.sl == 495.50)
check("0.5 trade targets 1.618 (level 1 skipped)", st.position.target_level == 1.618
      and near(st.position.target_price, 656.43))
check("0.5 traded -> level 1 off", st.first_level_traded and not st.tradable(1.0))
check("no action crossing level 1 inside a 0.5 trade", st.on_tick(580.0, True) == []
      and st.position.level == 0.5)
acts = st.on_tick(495.0, True)
check("SL exit", acts and acts[0]["kind"] == "EXIT" and acts[0]["reason"] == "SL")
st.on_tick(560.0, False)                                 # up past 0.5 while blocked
check("level 1 cross after a 0.5 trade: no entry", st.on_tick(575.0, True) == []
      and st.position is None)
st.on_tick(500.0, True)
acts = st.on_tick(507.0, True)
check("0.5 can be traded again", acts and acts[0]["kind"] == "ENTER" and st.position.level == 0.5)

# 0.5 missed: price already above 0.5 at start, then breaks 1
st = fresh(540.0)
check("first tick above 0.5: no entry", st.position is None)
acts = st.on_tick(575.0, True)
check("missed 0.5 -> level 1 cross buys", acts and acts[0]["kind"] == "ENTER"
      and st.position.level == 1.0)
check("level 1 trade targets 1.618", st.position.target_level == 1.618)
check("level 1 trade does not switch level 1 off", not st.first_level_traded)
st.on_tick(562.0, True)                                  # SL 563 hit
check("level 1 trade stopped", st.position is None)
st.on_tick(500.0, True)
st.on_tick(506.0, True)                                  # now 0.5 traded
st.on_tick(495.0, True)                                  # stopped
st.on_tick(560.0, False)
check("after a 0.5 trade, level 1 is off for the day", st.on_tick(580.0, True) == []
      and st.position is None)

# one tick jumping over 0.5 and 1 while 0.5 was never traded: highest = 1
st = fresh(500.0)
st.on_tick(580.0, True)
check("jump over 0.5 and 1: trade at 1", st.position.level == 1.0 and not st.first_level_traded)

# must cross again
st = fresh(520.0)
check("already above: no entry on the next tick up", st.on_tick(530.0, True) == [])
st.on_tick(500.0, True)
check("back below and up again: entry", st.on_tick(506.0, True)[0]["kind"] == "ENTER")

# downward crosses never trade
st = fresh(700.0)
check("downward cross: nothing", st.on_tick(600.0, True) == [] and st.position is None)

# entries blocked
st = fresh(500.0)
check("blocked: no entry", st.on_tick(506.0, False) == [] and st.position is None)
check("blocked cross does not switch level 1 off", not st.first_level_traded)

# ================================================================ targets / roll
st = fresh(500.0)
st.on_tick(506.0, True)
acts = st.on_tick(657.0, True)
check("target 1.618 -> ROLL (exit + new trade there)", acts and acts[0]["kind"] == "ROLL")
check("new trade at 1.618, SL 646.40, target 2.618",
      st.position.level == 1.618 and st.position.sl == 646.40 and st.position.target_level == 2.618)
st2 = fresh(500.0)
st2.on_tick(506.0, True)
acts = st2.on_tick(657.0, False)
check("target with entries blocked -> plain exit", acts[0]["kind"] == "EXIT"
      and acts[0]["reason"] == "TARGET" and st2.position is None)

top = [(l, p) for l, p in LV]
st = SideStrategy("SENSEX CE", top, 10.0, 0.05)
st.on_tick(lv[4.618] - 1, True)
st.on_tick(lv[4.618] + 1, True)
check("4.618 is a normal level now (target 5.618)", st.position.target_level == 5.618)
st = SideStrategy("SENSEX CE", top, 10.0, 0.05)
st.on_tick(lv[10.618] - 1, True)
st.on_tick(lv[10.618] + 1, True)
check("10.618: no target (runs to square-off)", st.position.level == 10.618
      and st.position.target_price is None)
check("10.618: nothing at any higher price", st.on_tick(5000.0, True) == [])

# ================================================================ breakeven
st = fresh(500.0)
st.on_tick(506.0, True)                                 # entry 506, target 656.43
check("no breakeven below 20%", st.check_breakeven(535.0, 506.0, 20) is None)
be = st.check_breakeven(537.0, 506.0, 20)               # 506 + 0.2 * 150.43 = 536.09
check("breakeven at 20%: SL -> 506", be and st.position.sl == 506.0)
check("breakeven once", st.check_breakeven(600.0, 506.0, 20) is None)
acts = st.on_tick(505.0, True)
check("breakeven SL exit labelled", acts[0]["reason"] == "BREAKEVEN SL")
st = SideStrategy("SENSEX CE", top, 10.0, 0.05)
st.on_tick(lv[10.618] - 1, True)
st.on_tick(lv[10.618] + 1, True)
check("no breakeven on 10.618", st.check_breakeven(9999.0, lv[10.618], 20) is None)

# ================================================================ restart / stall
st = fresh()
st.restore(Position(0.5, 505.5, 495.5, 1.618, 656.43), True)
acts = st.on_tick(490.0, True)
check("restored trade: SL works on the very first tick", acts and acts[0]["kind"] == "EXIT")
check("restored flag keeps level 1 off", not st.tradable(1.0))
st = fresh(500.0)
st.reset_cross()
check("after a feed stall a jump over a level is not bought", st.on_tick(580.0, True) == [])
check("... but the next real cross is", st.on_tick(500.0, True) == []
      and st.on_tick(506.0, True)[0]["kind"] == "ENTER")

# ================================================================ selection
cands = [{"sym": "A", "premium": 380}, {"sym": "B", "premium": 455},
         {"sym": "C", "premium": 520}, {"sym": "D", "premium": 610}]
check("closest to 500 inside range", pick_contract(cands, 400, 600, 500)["sym"] == "C")
check("none in range", pick_contract([{"premium": 300}], 400, 600, 500) is None)
check("boundary inclusive", pick_contract([{"sym": "X", "premium": 400}], 400, 600, 500)["sym"] == "X")

ce_strikes = [81600, 81700, 81800, 81900, 82000, 82100, 82200, 82300, 82400, 82500]
ce_close = dict(zip(ce_strikes, [976.40, 892.35, 819.75, 745.15, 670.40, 600.45,
                                 533.80, 471.20, 412.95, 360.10]))
reads = []


def ce_at(i):
    reads.append(ce_strikes[i])
    return ce_close[ce_strikes[i]]


got = walk_to_target(len(ce_strikes), 0, ce_at, 500, cheaper=1)
check("late start: CE walk picks 82300 (471.20)",
      pick_contract([{"sym": ce_strikes[i], "premium": c} for i, c in got.items() if c],
                    400, 600, 500)["sym"] == 82300)
check("walk stops one strike past the crossing", reads[-1] == 82400 and len(reads) == 9)
pe_strikes = [82100, 82200, 82300, 82400, 82500, 82600, 82700]
pe_close = dict(zip(pe_strikes, [263.00, 299.25, 341.00, 386.10, 435.50, 497.30, 560.00]))
got = walk_to_target(len(pe_strikes), 0, lambda i: pe_close[pe_strikes[i]], 500, cheaper=-1)
check("PE walk finds 82600 (497.30)",
      pick_contract([{"sym": pe_strikes[i], "premium": c} for i, c in got.items() if c],
                    400, 600, 500)["sym"] == 82600)
got = walk_to_target(10, 0, lambda i: 900.0, 500, cheaper=1, max_fetch=5)
check("walk stops at the fetch limit", len(got) == 5)


# ================================================================ REST reference candle
class _TickKite:
    """historical_data built from raw trades, like Zerodha: buckets start at
    `from`, the candle is cut at `to`."""

    def __init__(self, ticks):
        self.ticks = ticks
        self.calls = []

    def historical_data(self, token, frm, to, interval):
        self.calls.append(frm)
        out, start = [], frm
        while start <= to:
            end = start + timedelta(minutes=1)
            px = [p for t, p in self.ticks if start <= t < end and t <= to]
            if px:
                out.append({"date": start, "open": px[0], "high": max(px),
                            "low": min(px), "close": px[-1]})
            start = end
        return out


T0 = datetime(2026, 11, 16, 9, 15)
ticks = [(T0 + timedelta(seconds=i), round(500 + 30 * math.sin(i / 7.0) + (i % 5), 2))
         for i in range(60 * 5)]
ticks.append((T0 + timedelta(seconds=59, microseconds=600000), 560.0))   # last-second trade
sk = _TickKite(ticks)
ref = fetch_minute(sk, 1, T0, T0 + timedelta(minutes=2, seconds=10))
px915 = [p for t, p in ticks if T0 <= t < T0 + timedelta(minutes=1)]
check("reference candle includes the minute's last second", ref and ref.high == 560.0)
check("reference candle = the exchange minute", ref and ref.open == px915[0]
      and ref.low == min(px915) and ref.close == px915[-1])
check("request starts on the whole minute", sk.calls[-1] == T0)
check("not returned before the minute is complete",
      fetch_minute(sk, 1, T0, T0 + timedelta(seconds=59)) is None)
cs, to = fetch_session(sk, 1, T0, T0 + timedelta(minutes=3, seconds=31, microseconds=5))
check("fetch_session: to without microseconds, forming minute included",
      to.microsecond == 0 and cs[-1].minute == T0 + timedelta(minutes=3))
check("is_closed", is_closed(T0 + timedelta(minutes=2), to) and not is_closed(T0 + timedelta(minutes=3), to))
check("fetch_1m floors from", fetch_1m(sk, 1, T0 + timedelta(seconds=17), T0 + timedelta(minutes=2))
      and sk.calls[-1].second == 0)
check("floor_minute", floor_minute(datetime(2026, 1, 1, 10, 5, 3, 400)) == datetime(2026, 1, 1, 10, 5))
check("same_ohlc", same_ohlc(Candle(T0, 1, 2, 0.5, 1.5), Candle(T0, 1, 2, 0.5, 1.5)))
aware = datetime(2026, 11, 12, 3, 46, tzinfo=__import__("datetime").timezone.utc)
check("tz-aware UTC -> naive IST", to_ist_naive(aware) == datetime(2026, 11, 12, 9, 16))


# ================================================================ settings
dflt = config.DEFAULT_SETTINGS
check("index BOTH", config.active_indices({"index": "BOTH"}) == ["SENSEX", "BANKNIFTY"])
check("Bank Nifty bn_ keys", config.index_setting({**dflt, "bn_premium_min": 300.0},
                                                  "BANKNIFTY", "premium_min") == 300.0)
mig = config._migrate({"settings_version": 5, "candle_settle_seconds": 6.0,
                       "rest_poll_seconds": 2.0, "bar_grace_seconds": 15.0, "index": "BOTH",
                       "breakeven_pct": 20.0, "max_daily_profit": 25000.0})
check("v1.6 settings.json: candle polling keys removed",
      not ({"candle_settle_seconds", "rest_poll_seconds", "bar_grace_seconds"} & set(mig)))
check("v1.6 settings.json: user values kept", mig["index"] == "BOTH" and mig["breakeven_pct"] == 20.0
      and mig["max_daily_profit"] == 25000.0 and mig["settings_version"] == 6)
check("new defaults: ref settle 10 s, alarm 30 s, keep awake",
      dflt["ref_settle_seconds"] == 10.0 and dflt["stall_alarm_seconds"] == 30.0 and dflt["keep_awake"])
check("version 2.1.0", config.APP_VERSION == "2.1.0")


# ================================================================ router (paper, per index)
import broker  # noqa: E402
import logger as logmod  # noqa: E402
import recovery  # noqa: E402


class _Sess:
    def __init__(self, n, lots):
        self.cfg = {"name": n, "lots": lots, "api_key": "k"}
        self.kite = object()
        self.name = n
        self.user_id = n.upper()
        self.lots = lots
        self.enabled = True
        self.logged_in = True


closed = []
rt = broker.OrderRouter({"mode": "PAPER", "product": "MIS", "sl_order_type": "SL",
                         "sl_limit_buffer": 5.0, "market_protection": -1}, closed.append)
broker.SESSIONS.clear()
broker.SESSIONS.update({"a": _Sess("a", 2), "b": _Sess("b", 1)})
tb = broker.Trade(id=1, side="BANKNIFTY CE", symbol="BANKNIFTY26DEC62000CE", level=0.5,
                  level_price=500, sl=490, target_level=1.618, target_price=600,
                  entry_time="09:20:00", signal_price=501, exchange="NFO", lot_size=30)
rt.enter(tb, 501)
check("Bank Nifty qty = lots x 30", tb.qty == 90 and tb.filled)


class _K:
    VARIETY_REGULAR = "regular"
    VALIDITY_DAY = "DAY"
    ORDER_TYPE_MARKET = "MARKET"
    ORDER_TYPE_SLM = "SL-M"

    def __init__(self):
        self.sent = []

    def place_order(self, **kw):
        self.sent.append(kw)
        return "1"


kk = _K()
rt._place(kk, tb, "BUY", 30, "MARKET")
check("order goes to the trade's exchange", kk.sent[-1]["exchange"] == "NFO")


# ================================================================ state file round trip
t = broker.Trade(id=7, side="SENSEX CE", symbol="SENSEX26DEC83700CE", level=0.5,
                 level_price=505.5, sl=506.0, target_level=1.618, target_price=656.43,
                 entry_time="10:01:02", signal_price=506.0, exchange="BFO", lot_size=20,
                 breakeven=True)
t.legs = [broker.Leg(account="a", qty=40, entry_price=506.0, sl_order_id="X1")]
back = recovery.trade_from_dict(json.loads(json.dumps(recovery.trade_to_dict(t))))
check("trade survives the state file", back.id == 7 and back.breakeven and back.legs[0].qty == 40
      and back.legs[0].sl_order_id == "X1" and back.target_level == 1.618)
p = config.LOG_DIR / "state_test.json"
check("save + load state", recovery.save_state({"a": 1}, p) and recovery.load_state(p) == {"a": 1})
p.write_text("{broken", encoding="utf-8")
check("corrupt state file -> fresh start", recovery.load_state(p) is None)
check("level for an adopted position", recovery.level_for_price(LV, lambda l: l >= 0.5, 520.0)[0] == 0.5
      and recovery.level_for_price(LV, lambda l: l >= 0.5, 700.0)[0] == 1.618
      and recovery.level_for_price(LV, lambda l: l >= 0.5, 400.0)[0] == 0.5)
orders = [
    {"order_id": "1", "tradingsymbol": "S", "transaction_type": "SELL", "status": "COMPLETE",
     "average_price": 480.0, "order_timestamp": "2026-12-01 10:00:00", "order_type": "SL"},
    {"order_id": "2", "tradingsymbol": "S", "transaction_type": "SELL", "status": "COMPLETE",
     "average_price": 470.0, "order_timestamp": "2026-12-01 11:00:00", "order_type": "MARKET"},
    {"order_id": "3", "tradingsymbol": "S", "transaction_type": "SELL",
     "status": "TRIGGER PENDING", "order_timestamp": "2026-12-01 11:05:00", "order_type": "SL"},
]
check("last sell fill = latest", recovery.last_sell_fill(orders, "S") == 470.0)
check("live stop found", recovery.open_stop(orders, "S") == "3")
check("stop status", recovery.stop_status(orders, "3") == "TRIGGER PENDING"
      and recovery.stop_status(orders, "9") is None)


class _PK:
    def positions(self):
        return {"net": [{"tradingsymbol": "S", "quantity": 40, "average_price": 506.0},
                        {"tradingsymbol": "Z", "quantity": 0, "average_price": 0}]}


check("broker positions: open only", recovery.broker_positions(_PK()) == {
    "S": {"qty": 40, "avg": 506.0, "product": None}})


# ================================================================ CSV kept when the file is locked
real_write = logmod._write_rows
locked = {"on": True}


def _flaky(path, fields, rows):
    if locked["on"] and not path.name.endswith("_pending.csv"):
        raise PermissionError("locked by Excel")
    return real_write(path, fields, rows)


logmod._write_rows = _flaky
logmod.trade_row({"side": "SENSEX CE", "symbol": "A", "pnl": "1.00"})
logmod.trade_row({"side": "SENSEX CE", "symbol": "B", "pnl": "2.00"})
pend = list(config.LOG_DIR.glob("trades_*_pending.csv"))
check("locked trades file: rows held in _pending.csv", pend and len(logmod._read_rows(pend[0])) == 2)
locked["on"] = False
logmod.trade_row({"side": "SENSEX CE", "symbol": "C", "pnl": "3.00"})
main = [p for p in config.LOG_DIR.glob("trades_*.csv") if "_pending" not in p.name]
rows = logmod._read_rows(main[0]) if main else []
check("file free again: held rows moved in, in order", [r["symbol"] for r in rows] == ["A", "B", "C"])
check("pending file removed", not list(config.LOG_DIR.glob("trades_*_pending.csv")))
logmod._write_rows = real_write


# ================================================================ engine: ticks, restart, stall
import engine as eng_mod  # noqa: E402

broker.SESSIONS.clear()
broker.SESSIONS["acc"] = _Sess("acc", 2)
config.SETTINGS.update({"mode": "PAPER", "index": "SENSEX", "breakeven_pct": 20.0,
                        "max_daily_loss": 0, "max_daily_profit": 0})


def make_engine():
    e = eng_mod.Engine()
    e.running = True
    e.router = broker.OrderRouter(e.s, e._on_trade_closed)
    ix = e.indices["SENSEX"]
    ix.lot_size, ix.tick_size = 20, 0.05
    row = {"tradingsymbol": "SENSEX26DEC83700CE", "instrument_token": 111}
    refc = Candle(datetime(2026, 12, 1, 9, 15), 400.0, 550.0, 460.0, 500.0)
    e._setup_side(e.sides["SENSEX CE"], ix, row, refc)
    return e, ix


E, IX = make_engine()
sd = E.sides["SENSEX CE"]
check("engine levels from the new formula", sd.day_high == 573.0 and sd.day_low == 438.0)
E._on_ticks([{"instrument_token": 111, "last_price": 500.0}])
E._on_ticks([{"instrument_token": 111, "last_price": 506.0}])
check("engine: cross buys on the tick", sd.trade is not None and sd.trade.entry_price == 506.0
      and sd.trade.qty == 40)
E._on_ticks([{"instrument_token": 111, "last_price": 537.0}])
check("engine: breakeven moves the trade's SL", sd.trade.sl == 506.0 and sd.trade.breakeven)
st_before = E._state()
check("state has the open trade and the level-1 flag",
      st_before["sides"]["SENSEX CE"]["first_level_traded"]
      and any(d["status"] == "OPEN" for d in st_before["trades"]))
recovery.save_state(st_before)

# a restart: new engine, same day
E2, IX2 = make_engine()
E2._load_saved_state()
E2._restore(IX2)
sd2 = E2.sides["SENSEX CE"]
check("restart: open trade restored", sd2.trade is not None and sd2.trade.id == sd.trade.id
      and sd2.strategy.position.sl == 506.0 and sd2.strategy.position.breakeven)
check("restart: level 1 still off", not sd2.strategy.tradable(1.0))
E2._on_ticks([{"instrument_token": 111, "last_price": 505.0}])
check("restart: first tick below the SL closes it", sd2.trade is None
      and E2.trades[-1].reason == "BREAKEVEN SL")
r, u = E2.day_pnl()
check("restart: day P/L carries on", near(r, (505.0 - 506.0) * 40))
recovery.save_state(E2._state())
E3, IX3 = make_engine()
E3._load_saved_state()
check("second restart: closed trade and P/L kept", len(E3.trades) == 1 and near(E3.day_pnl()[0], -40.0))

# quiet market (connected, nobody trading): alarm only, the next real cross is taken
E4, _ = make_engine()
sd4 = E4.sides["SENSEX CE"]
E4._sub_tokens = [111]
E4._on_ticks([{"instrument_token": 111, "last_price": 500.0}])
E4.last_tick_at -= 60
eng_mod._naive_now = lambda: datetime(2026, 12, 1, 11, 0)
E4._watchdog()
check("no tick for 60 s in market hours -> alarm", E4.stalled)
E4._on_ticks([{"instrument_token": 111, "last_price": 506.0}])
check("quiet market: the cross on the next tick is still bought", sd4.trade is not None
      and not E4.stalled)

# real outage (WebSocket dropped): the jump is not bought
E6, _ = make_engine()
sd6 = E6.sides["SENSEX CE"]
E6._sub_tokens = [111]
E6._on_ticks([{"instrument_token": 111, "last_price": 500.0}])
E6._feed_gap = True                                    # what on_close / on_error set
E6._on_ticks([{"instrument_token": 111, "last_price": 580.0}])
check("after a disconnect the jump over 0.5 / 1 is not bought", sd6.trade is None)
E6._on_ticks([{"instrument_token": 111, "last_price": 500.0}])
E6._on_ticks([{"instrument_token": 111, "last_price": 506.0}])
check("... the next real cross is", sd6.trade is not None)

# PC asleep / app frozen: the main loop notices the gap
E7, _ = make_engine()
sd7 = E7.sides["SENSEX CE"]
E7._on_ticks([{"instrument_token": 111, "last_price": 500.0}])
E7._housekeeping()
E7._last_loop -= 120
E7._housekeeping()
check("main loop gap of 120 s -> treated as an outage", E7._feed_gap)
E7._on_ticks([{"instrument_token": 111, "last_price": 580.0}])
check("after a freeze the jump is not bought", sd7.trade is None)
E7._feed_gap = False
E7._last_loop = None                                   # what the engine does after selection
E7._housekeeping()
check("no false freeze alarm after a long strike selection", not E7._feed_gap)

# profit target and loss lock still work on tick P/L
E5, _ = make_engine()
config.SETTINGS["max_daily_profit"] = 1000.0
s5 = E5.sides["SENSEX CE"]
E5._on_ticks([{"instrument_token": 111, "last_price": 500.0}])
E5._on_ticks([{"instrument_token": 111, "last_price": 506.0}])
E5._on_ticks([{"instrument_token": 111, "last_price": 532.0}])   # +26 x 40 = 1040
E5._risk_check()
check("max profit: squared off and locked", E5.profit_locked and s5.trade is None)
config.SETTINGS["max_daily_profit"] = 0

# ================================================================ v2.1: selection on the 09:15 HIGH
# 2 Dec: SENSEX CE with 09:15 O 1110.95 H 1110.95 C 514.80 was chosen on its close.
class _LtpKite:
    def __init__(self, px):
        self.px = px

    def ltp(self, names):
        return {n: {"last_price": self.px[n]} for n in names if n in self.px}


E8, IX8 = make_engine()
IX8.ref_start = datetime(2026, 12, 2, 9, 15)
strikes = [85000, 85100, 85200, 85300, 85400]
ohlc = {85000: (1110.95, 1110.95, 505.00, 514.80),   # high way above 600
        85100: (560.00, 640.00, 420.00, 455.00),     # high above 600
        85200: (470.00, 590.00, 360.00, 400.00),     # high 590
        85300: (380.00, 515.00, 300.00, 330.00),     # high 515 -> closest to 500
        85400: (300.00, 430.00, 240.00, 260.00)}
IX8.cand = {}
for k in strikes:
    IX8.cand[k] = {"instrument_token": k, "tradingsymbol": f"SENSEX26DEC{k}CE",
                   "instrument_type": "CE", "strike": k}
E8.data = type("D", (), {})()
E8.data.kite = _LtpKite({f"BFO:SENSEX26DEC{k}CE": ohlc[k][3] for k in strikes})
E8._ref_candle = lambda tok, start: Candle(start, *ohlc[tok])
real_sleep = eng_mod.time.sleep
eng_mod.time.sleep = lambda s: None
pick8 = E8._select_side(IX8, "CE")
eng_mod.time.sleep = real_sleep
check("strike chosen on the 09:15 HIGH (515), not the close (514.80 at 1111 high)",
      pick8 and pick8[0]["strike"] == 85300 and pick8[1].high == 515.0)
ohlc[85300] = (380.00, 615.00, 300.00, 330.00)
ohlc[85400] = (300.00, 399.00, 240.00, 260.00)
ohlc[85200] = (470.00, 601.00, 360.00, 400.00)
eng_mod.time.sleep = lambda s: None
check("no 09:15 HIGH inside 400-600 -> nothing chosen", E8._select_side(IX8, "CE") is None)
eng_mod.time.sleep = real_sleep

# ================================================================ v2.1: restart keeps the morning candle
E9, IX9 = make_engine()                     # morning: 09:15 O 400 H 550 L 460 C 500
st9 = E9._state()
check("state saves the 09:15 candle", st9["sides"]["SENSEX CE"]["ref"] ==
      {"minute": "09:15", "open": 400.0, "high": 550.0, "low": 460.0, "close": 500.0})
E10 = eng_mod.Engine()
IX10 = E10.indices["SENSEX"]
IX10.ref_start = datetime(2026, 12, 1, 9, 15)
IX10.by_symbol = {"SENSEX26DEC83700CE": {"tradingsymbol": "SENSEX26DEC83700CE",
                                         "instrument_token": 111}}
E10._saved = st9
refs = E10._saved_refs(IX10)
check("restart: morning candle and contract reused from the state file",
      list(refs) == ["CE"] and refs["CE"][0]["instrument_token"] == 111
      and refs["CE"][1].low == 460.0 and refs["CE"][1].high == 550.0)
E10._saved = None
refs = E10._saved_refs(IX10)
check("restart without a state file: morning candle from the candles CSV",
      list(refs) == ["CE"] and refs["CE"][1].low == 460.0 and refs["CE"][1].close == 500.0)
IX10.lot_size, IX10.tick_size = 20, 0.05
sd10 = E10.sides["SENSEX CE"]
n_ref = sum(1 for r in logmod._read_rows(next(p for p in config.LOG_DIR.glob("candles_*.csv")
                                              if "_pending" not in p.name))
            if r.get("event") == "REFERENCE")
E10._setup_side(sd10, IX10, refs["CE"][0], refs["CE"][1], saved=True)
n_ref2 = sum(1 for r in logmod._read_rows(next(p for p in config.LOG_DIR.glob("candles_*.csv")
                                               if "_pending" not in p.name))
             if r.get("event") == "REFERENCE")
check("restart: same levels as the morning", sd10.day_high == 573.0 and sd10.day_low == 438.0)
check("restart: no second REFERENCE row", n_ref2 == n_ref)
IX10.by_symbol = {}
check("saved contract missing from instruments -> choose again", E10._saved_refs(IX10) == {})

# ================================================================ v2.1: state file durability
p = config.LOG_DIR / "state_dur.json"
recovery.save_state({"n": 1}, p)
recovery.save_state({"n": 2}, p)
check("previous good copy kept as .bak", json.loads((config.LOG_DIR / "state_dur.json.bak")
                                                   .read_text())["n"] == 1)
p.write_text("", encoding="utf-8")                      # what the 2 Dec crash left
check("empty state file -> backup used", recovery.load_state(p) == {"n": 1})
recovery.save_state({"n": 3}, p)
check("an empty file is never rotated over the good backup",
      json.loads((config.LOG_DIR / "state_dur.json.bak").read_text())["n"] == 1
      and recovery.load_state(p) == {"n": 3})

for f in list(config.LOG_DIR.glob("state_20*.json*")):
    f.unlink()
csv_trades = [r for r in logmod._read_rows(next(p for p in config.LOG_DIR.glob("trades_*.csv")
                                                if "_pending" not in p.name))
              if r.get("mode") in ("", None, "PAPER")]
E11, IX11 = make_engine()
E11._load_saved_state()
check("no state file at all: closed trades rebuilt from the trades CSV",
      len(E11.trades) == len(csv_trades) and all(t.status == "CLOSED" for t in E11.trades))
check("rebuilt P/L matches the CSV",
      near(E11.day_pnl()[0], sum(float(r["pnl"] or 0) for r in csv_trades
                                 if r.get("entry_price") and r.get("exit_price"))))
E11._restore(IX11)
check("rebuilt: 0.5 traded today -> level 1 stays off",
      not E11.sides["SENSEX CE"].strategy.tradable(1.0))

# ================================================================ v2.1: held rows moved in at start-up
today = logmod._today()
pend = config.LOG_DIR / f"orders_{today}_pending.csv"
logmod._write_rows(pend, logmod.ORDER_FIELDS, [{"symbol": "HELD1"}, {"symbol": "HELD2"}])
logmod.flush_pending()
orows = logmod._read_rows(config.LOG_DIR / f"orders_{today}.csv")
check("start-up: held rows moved into the orders CSV",
      [r["symbol"] for r in orows][-2:] == ["HELD1", "HELD2"] and not pend.exists())
broker.SESSIONS.clear()

print(f"\n{PASSED} passed, {FAILED} failed")
sys.exit(1 if FAILED else 0)
