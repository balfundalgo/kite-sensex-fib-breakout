"""
engine.py
=========
The daily flow, for SENSEX, BANK NIFTY or both (setting "index").

  start      -> per index: load its instruments (SENSEX: BFO, Bank Nifty: NFO),
                nearest expiry, spot, candidate strikes
  ref + 10 s -> per index: read the reference (09:15) candle of the strikes
                from REST - the ONLY REST candle read of the day - and pick
                the CE / PE whose 09:15 HIGH is in range (400-600) and closest
                to the target (500)
  levels     -> Day High = H + sqrt H, Day Low = L - sqrt L (decimals cut),
                Fib levels 0 .. 10.618
  trading    -> WebSocket LTP only: crosses, SL, target, breakeven, P/L
  risk       -> daily rupee loss lock, daily rupee profit target, emergency stop
  15:15      -> square off everything

Every contract is a "side", keyed "SENSEX CE", "SENSEX PE", "BANKNIFTY CE",
"BANKNIFTY PE". Each is fully independent; P/L, loss lock and profit target
cover all of them together, across all accounts.

v2.1
  * Strike choice on the 09:15 candle's HIGH (was its close). 2 Dec: a CE
    with high 1111 / close 514.80 was chosen.
  * A restart the same day reuses the morning's 09:15 candle and contracts
    (state file, else the candles CSV) instead of reading the candle again,
    so the levels never change during the day.
  * State file forced to disk with a .bak copy; if both are lost, closed
    trades are rebuilt from the trades CSV. Held *_pending.csv rows are moved
    in at start-up.

v2.0
  * No candle polling and no candle-colour check: a tick crossing a level
    enters at once (the 6-9 s wait for the REST candle bought late).
  * New Day High / Day Low formula and levels (strategy.py).
  * Restart safety (recovery.py): open trades, the day's P/L and locks are
    saved continuously and restored; in LIVE they are checked against
    Zerodha's positions and orders.
  * Feed watchdog: no tick at all for `stall_alarm_seconds` in market hours
    -> loud alarm. After a real outage - the WebSocket dropped, or the app /
    PC was frozen or asleep - crosses restart from the first new price, so a
    jump across a level during the outage is not bought. A quiet market (no
    trades, so no ticks) only raises the alarm: a genuine cross on the next
    tick is still taken. Windows is kept awake while the engine runs.
"""

import sys
import threading
import time
from datetime import time as dtime
from datetime import timedelta

from kiteconnect import KiteTicker

import broker
import config
import recovery
from broker import Leg, OrderRouter, Trade
from logger import candle_row, flush_pending, logger, trade_row
from restfeed import fetch_minute
from strategy import (Candle, Position, SideStrategy, day_high, day_low, fib_prices,
                      pick_contract, walk_to_target)

SIDES = ("CE", "PE")
MARKET_OPEN = dtime(9, 15)
MARKET_CLOSE = dtime(15, 30)


def _naive_now():
    return config.now_ist().replace(tzinfo=None)


# ----------------------------------------------------------------------
# keep Windows awake (25 Nov: the PC went quiet from 10:10 to 12:51)
# ----------------------------------------------------------------------
_ES_CONTINUOUS = 0x80000000
_ES_SYSTEM_REQUIRED = 0x00000001


def _keep_awake(on: bool) -> None:
    if not sys.platform.startswith("win"):
        return
    try:
        import ctypes
        flags = _ES_CONTINUOUS | (_ES_SYSTEM_REQUIRED if on else 0)
        ctypes.windll.kernel32.SetThreadExecutionState(flags)
        if on:
            logger.info("Windows sleep blocked while the engine runs")
    except Exception as e:
        logger.warning("could not block Windows sleep: %s", e)


class IndexData:
    """Instruments and contract facts for one index (SENSEX or BANKNIFTY)."""

    def __init__(self, name):
        spec = config.INDICES[name]
        self.name = name
        self.label = spec["label"]
        self.exchange = spec["exchange"]
        self.inst_name = spec["name"]
        self.spot_key = spec["spot"]
        self.expiry = None
        self.lot_size = 0
        self.tick_size = 0.05
        self.spot = None
        self.cand = {}               # token -> instrument row (strike window)
        self.by_symbol = {}          # tradingsymbol -> instrument row (whole expiry)
        self.ref_start = None        # reference candle minute (naive IST)
        self.selected = False


class SideData:
    def __init__(self, index, side):
        self.index = index           # "SENSEX" | "BANKNIFTY"
        self.side = side             # "CE" | "PE"
        self.key = f"{index} {side}"
        self.symbol = ""
        self.token = None
        self.exchange = config.INDICES[index]["exchange"]
        self.lot_size = 0
        self.tick_size = 0.05
        self.ref = None              # REST reference Candle
        self.day_high = None
        self.day_low = None
        self.levels = []             # [(level, price)]
        self.ltp = None
        self.strategy = None
        self.trade = None            # open Trade


class Engine:
    def __init__(self, status_cb=None):
        self.status_cb = status_cb or (lambda snap: None)
        self.s = dict(config.SETTINGS)
        self.lock = threading.RLock()
        self.status = "IDLE"
        self.running = False
        self.halted = False          # emergency stop: no new entries
        self.locked = False          # daily loss lock
        self.profit_locked = False   # daily profit target reached
        self.squared_off = False
        self.thread = None
        self.kws = None
        self.feed_live = False
        self.ticks = 0
        self.last_tick_at = None     # time.time() of the last tick of any contract
        self.stalled = False         # alarm raised: no tick for stall_alarm_seconds
        self._feed_gap = False       # WebSocket dropped / app frozen since the last tick
        self._last_loop = None
        self.index_names = config.active_indices(self.s)
        self.indices = {n: IndexData(n) for n in self.index_names}
        self.sides = {}
        for n in self.index_names:
            for side in SIDES:
                sd = SideData(n, side)
                self.sides[sd.key] = sd
        self.trades = []             # all Trades today
        self.trade_seq = 0
        self.router = None
        self._sub_tokens = []
        self._last_poll = 0.0
        self._last_save = 0.0
        self._saved = None           # today's state file, loaded at start
        self._restored_keys = set()

    # ==================================================================
    # control
    # ==================================================================
    def start(self):
        self.running = True
        self.thread = threading.Thread(target=self._run, daemon=True, name="engine")
        self.thread.start()

    def stop(self):
        self.running = False
        self._save_state(force=True)
        self._close_feed()
        self._set_status("STOPPED")
        logger.info("Engine stopped. Open positions (if any) are NOT closed by Stop; "
                    "they are picked up again on the next Start today.")

    def emergency_stop(self):
        logger.warning("EMERGENCY STOP: entries blocked, closing all strategy positions")
        with self.lock:
            self.halted = True
            self._close_all("EMERGENCY")
        self._set_status("HALTED")

    def unlock(self):
        with self.lock:
            if self.locked or self.profit_locked:
                self.locked = False
                self.profit_locked = False
                logger.warning("Lock released manually. It locks again if the day's P/L is "
                               "still beyond the loss limit or the profit target; change "
                               "the limit to continue.")
                self._set_status("TRADING")

    def resume_entries(self):
        with self.lock:
            self.halted = False
        logger.info("Entries resumed")

    # ==================================================================
    # main thread
    # ==================================================================
    def _run(self):
        awake = bool(self.s.get("keep_awake", True))
        try:
            if awake:
                _keep_awake(True)
            self._set_status("STARTING")
            sessions = broker.active_sessions()
            if not sessions:
                raise RuntimeError("No enabled account is logged in. Log in on the Accounts tab first.")
            self.data = sessions[0]
            logger.info("Mode %s | index %s | data account %s (%s) | order accounts: %s",
                        self.s["mode"], " + ".join(self.index_names), self.data.name,
                        self.data.user_id,
                        ", ".join(f"{x.name} x{x.lots} lot" for x in sessions))
            logger.info("Data: REST once for the reference candle, then WebSocket LTP only "
                        "(entries on the cross, no candle check)")
            be = float(self.s.get("breakeven_pct", 0) or 0)
            mp = float(self.s.get("max_daily_profit", 0) or 0)
            ml = float(self.s.get("max_daily_loss", 0) or 0)
            logger.info("Breakeven: %s | Max daily profit: %s | Max daily loss: %s",
                        f"SL to entry at {be:g}% of the way to target" if be > 0 else "off",
                        f"{mp:,.0f}" if mp > 0 else "off", f"{ml:,.0f}" if ml > 0 else "off")

            flush_pending()
            self._load_saved_state()

            for ix in self.indices.values():
                self._load_instruments(ix)
                ix.ref_start = config.today_at(
                    config.index_setting(self.s, ix.name, "ref_candle_time")).replace(tzinfo=None)

            sq = config.today_at(self.s["squareoff_time"]).replace(tzinfo=None)
            if _naive_now() >= sq:
                if self._saved and any(t.get("status") != "CLOSED"
                                       for t in self._saved.get("trades", [])):
                    logger.error("Started after square-off with trades still open in today's "
                                 "state file. CHECK AND CLOSE POSITIONS AT ZERODHA MANUALLY.")
                raise RuntimeError(f"Started after square-off time {self.s['squareoff_time']}; nothing to do today.")

            self.router = OrderRouter(self.s, self._on_trade_closed)
            settle = float(self.s.get("ref_settle_seconds", 10))

            # each index starts trading as soon as its own reference candle is in
            for ix in sorted(self.indices.values(), key=lambda x: x.ref_start):
                saved = self._saved_refs(ix)
                # restart the same day: the morning's 09:15 candle and contracts
                for side, (row, ref) in saved.items():
                    self._setup_side(self.sides[f"{ix.name} {side}"], ix, row, ref, saved=True)
                todo = [side for side in SIDES if side not in saved]
                if not todo:
                    ix.selected = True
                    self._restore(ix)
                    self._subscribe([sd.token for sd in self.sides.values()
                                     if sd.index == ix.name and sd.token])
                    self._last_loop = None
                    self._set_status("TRADING")
                    continue
                ready = ix.ref_start + timedelta(minutes=1, seconds=settle)
                if _naive_now() < ready:
                    if not self._sub_tokens:
                        self._set_status(f"WAITING {ready.strftime('%H:%M:%S')}")
                    logger.info("%s: reference candle %s is read at %s", ix.label,
                                ix.ref_start.strftime("%H:%M"), ready.strftime("%H:%M:%S"))
                self._wait_until(ready, quiet=bool(self._sub_tokens))
                if not self.running:
                    return
                if not self._sub_tokens:
                    self._set_status("SELECTING")
                picked = len(saved)
                for side in todo:
                    pick = self._select_side(ix, side)
                    if pick:
                        self._setup_side(self.sides[f"{ix.name} {side}"], ix, *pick)
                        picked += 1
                if not picked:
                    logger.error("%s: no CE or PE with a %s HIGH inside the premium range; "
                                 "%s is not traded today", ix.label,
                                 ix.ref_start.strftime("%H:%M"), ix.label)
                    continue
                ix.selected = True
                self._restore(ix)
                self._subscribe([sd.token for sd in self.sides.values()
                                 if sd.index == ix.name and sd.token])
                self._last_loop = None           # selection takes a while; not a freeze
                self._set_status("TRADING")

            if not any(ix.selected for ix in self.indices.values()):
                raise RuntimeError("No contract selected for any index.")
            self._report_unmatched()

            while self.running:
                now = _naive_now()
                if not self.squared_off and now >= sq:
                    logger.info("%s square-off", self.s["squareoff_time"])
                    with self.lock:
                        self.squared_off = True
                        self._close_all("SQUAREOFF")
                    self._set_status("SQUARED OFF")
                self._housekeeping()
                self._emit()
                time.sleep(0.5)
        except Exception as e:
            logger.exception("Engine error: %s", e)
            self._set_status("ERROR")
            self.running = False
        finally:
            self._save_state(force=True)
            if awake:
                _keep_awake(False)
            self._emit()

    def _housekeeping(self):
        now = time.time()
        if self._last_loop is not None and now - self._last_loop > 15:
            logger.error("The app did not run for %.0f s (PC asleep or frozen?). Crosses "
                         "restart from the next price.", now - self._last_loop)
            self._feed_gap = True
        self._last_loop = now
        self._risk_check()
        self._watchdog()
        self._poll_stops()
        self._save_state()

    def _poll_stops(self):
        if self.s["mode"] == "LIVE" and self.router and time.time() - self._last_poll > 2:
            self._last_poll = time.time()
            with self.lock:
                open_trades = [sd.trade for sd in self.sides.values() if sd.trade]
            if open_trades:
                self.router.poll_broker_stops(self._on_broker_stop, open_trades)

    # ==================================================================
    # setup
    # ==================================================================
    def _load_instruments(self, ix: IndexData):
        kite = self.data.kite
        logger.info("%s: loading %s instruments...", ix.label, ix.exchange)
        rows = [r for r in kite.instruments(ix.exchange)
                if r.get("name") == ix.inst_name and r.get("instrument_type") in SIDES]
        today = _naive_now().date()
        expiries = sorted({r["expiry"] for r in rows if r["expiry"] and r["expiry"] >= today})
        if not expiries:
            raise RuntimeError(f"No {ix.inst_name} option expiries found on {ix.exchange}")
        ix.expiry = expiries[0]
        rows = [r for r in rows if r["expiry"] == ix.expiry]
        ix.by_symbol = {r["tradingsymbol"]: r for r in rows}
        ix.lot_size = int(rows[0]["lot_size"])
        ix.tick_size = float(rows[0].get("tick_size") or 0.05)

        try:
            q = kite.ltp([ix.spot_key])
            ix.spot = q[ix.spot_key]["last_price"]
        except Exception as e:
            ix.spot = None
            logger.warning("%s: spot %s not available (%s); scanning every strike",
                           ix.label, ix.spot_key, e)
        win = float(config.index_setting(self.s, ix.name, "strike_window"))
        ix.cand = {r["instrument_token"]: r for r in rows
                   if ix.spot is None or abs(float(r["strike"]) - ix.spot) <= win}
        logger.info("%s expiry %s | lot %d | spot %s | %d candidate contracts within +/-%g",
                    ix.label, ix.expiry, ix.lot_size,
                    f"{ix.spot:.2f}" if ix.spot else "n/a", len(ix.cand), win)

    def _ref_candle(self, token, ref_start):
        """The reference candle from REST, or None if not published yet."""
        try:
            return fetch_minute(self.data.kite, token, ref_start, _naive_now())
        except Exception as e:
            logger.warning("historical_data %s: %s", token, e)
        return None

    def _select_side(self, ix: IndexData, side):
        """
        Choose on the reference candle's HIGH, read from REST: the high must
        be inside [premium_min, premium_max] (400-600) and the closest to
        premium_target (500) wins. Start at the strike whose current LTP is
        nearest the target and walk strike by strike until the high crosses
        the target (walk_to_target), so a late start finds the same contract
        as an on-time start.
        """
        kite = self.data.kite
        key = f"{ix.name} {side}"
        rows = sorted((r for r in ix.cand.values() if r["instrument_type"] == side),
                      key=lambda r: float(r["strike"]))
        lo = float(config.index_setting(self.s, ix.name, "premium_min"))
        hi = float(config.index_setting(self.s, ix.name, "premium_max"))
        target = float(config.index_setting(self.s, ix.name, "premium_target"))
        if not rows:
            logger.warning("%s: no contracts in the strike window", key)
            return None
        ltps = {}
        names = [f"{ix.exchange}:{r['tradingsymbol']}" for r in rows]
        for i in range(0, len(names), 500):              # Kite: up to 1000 per call
            ltps.update(kite.ltp(names[i:i + 500]))
        now_px = [ltps.get(n, {}).get("last_price") or 0 for n in names]
        start = min(range(len(rows)), key=lambda i: abs(now_px[i] - target))
        cheaper = 1 if side == "CE" else -1           # direction in which the premium falls

        got = {}

        def close_at(i):
            r = rows[i]
            for attempt in range(4):                  # not published yet: retry briefly
                if not self.running:
                    return None
                c = self._ref_candle(r["instrument_token"], ix.ref_start)
                time.sleep(0.35)                      # historical API: ~3 requests / second
                if c:
                    got[i] = (r, c)
                    return c.high
                time.sleep(1.0)
            logger.warning("%s: no %s candle for %s", key, ix.ref_start.strftime("%H:%M"),
                           r["tradingsymbol"])
            return None

        walk_to_target(len(rows), start, close_at, target, cheaper,
                       max_fetch=int(self.s.get("selection_shortlist", 20)))

        cands = [{"premium": c.high, "row": r, "candle": c} for r, c in got.values()]
        for x in sorted(cands, key=lambda x: abs(x["premium"] - target)):
            c = x["candle"]
            logger.info("  %s %-26s %s high %.2f  (O %.2f L %.2f C %.2f)", key,
                        x["row"]["tradingsymbol"], ix.ref_start.strftime("%H:%M"),
                        c.high, c.open, c.low, c.close)
        pick = pick_contract(cands, lo, hi, target)
        if not pick:
            logger.warning("%s: no contract with a %s HIGH in %.0f-%.0f",
                           key, ix.ref_start.strftime("%H:%M"), lo, hi)
            return None
        logger.info("%s selected: %s (REST %s high %.2f)", key, pick["row"]["tradingsymbol"],
                    ix.ref_start.strftime("%H:%M"), pick["premium"])
        return pick["row"], pick["candle"]

    def _setup_side(self, sd, ix, row, ref, saved=False):
        sd.symbol = row["tradingsymbol"]
        sd.token = row["instrument_token"]
        sd.lot_size = ix.lot_size
        sd.tick_size = ix.tick_size
        sd.ref = ref
        sd.day_high = day_high(ref.high)
        sd.day_low = day_low(ref.low)
        sd.levels = fib_prices(sd.day_high, sd.day_low)
        sd.strategy = SideStrategy(sd.key, sd.levels, float(self.s["sl_points"]), sd.tick_size)
        logger.info("%s %s | %s O %.2f H %.2f L %.2f C %.2f | Day High %.0f Day Low %.0f%s",
                    sd.key, sd.symbol, ref.minute.strftime("%H:%M"), ref.open, ref.high,
                    ref.low, ref.close, sd.day_high, sd.day_low,
                    "  (this morning's candle, kept for the whole day)" if saved else "")
        logger.info("%s levels: %s", sd.key,
                    "  ".join(f"{lvl:g}={p:.2f}" for lvl, p in sd.levels))
        if saved:
            return
        candle_row({
            "side": sd.key, "symbol": sd.symbol, "minute": ref.minute.strftime("%H:%M"),
            "open": f"{ref.open:.2f}", "high": f"{ref.high:.2f}", "low": f"{ref.low:.2f}",
            "close": f"{ref.close:.2f}", "colour": "GREEN" if ref.green else "red",
            "event": "REFERENCE", "lag_s": "", "previous": "",
        })

    # ==================================================================
    # restart safety
    # ==================================================================
    def _saved_refs(self, ix: IndexData) -> dict:
        """The 09:15 candle and contract chosen earlier today for this index,
        from the state file, else from the candles CSV. {side: (row, Candle)}"""
        sides = (self._saved or {}).get("sides", {})
        found = {}
        for side in SIDES:
            key = f"{ix.name} {side}"
            info = sides.get(key) or {}
            ref = info.get("ref")
            if ref:
                found[side] = (info.get("symbol"), ref)
        if not found:
            csv_refs = recovery.refs_from_csv()
            for side in SIDES:
                r = csv_refs.get(f"{ix.name} {side}")
                if r:
                    found[side] = (r["symbol"], r)
        out = {}
        for side, (symbol, ref) in found.items():
            row = ix.by_symbol.get(symbol)
            if row is None:
                logger.warning("%s %s: saved contract %s not in today's instruments - "
                               "choosing again", ix.label, side, symbol)
                return {}
            hh, mm = str(ref.get("minute", "09:15")).split(":")[:2]
            minute = ix.ref_start.replace(hour=int(hh), minute=int(mm))
            out[side] = (row, Candle(minute, float(ref["open"]), float(ref["high"]),
                                     float(ref["low"]), float(ref["close"])))
        if out:
            logger.info("%s: restart - using the 09:15 candle and contracts chosen earlier "
                        "today (%s); the candle is not read again", ix.label,
                        ", ".join(row["tradingsymbol"] for row, _ in out.values()))
        return out

    def _load_saved_state(self):
        st = recovery.load_state()
        if not st:
            closed = recovery.trades_from_csv(self.s["mode"])
            if closed:
                self._saved = {"rebuilt": True, "trades": [], "sides": {}}
                with self.lock:
                    self.trades.extend(closed)
                    self.trade_seq = len(closed)
                logger.warning("No usable state file: rebuilt %d closed trade(s) from the "
                               "trades CSV, realised P/L %+.2f. Open trades from before "
                               "the restart could not be recovered - check positions.",
                               len(closed), sum(t.pnl(None) for t in closed))
            return
        if st.get("mode") != self.s["mode"]:
            logger.warning("Today's saved state is from %s mode; running %s - not restored",
                           st.get("mode"), self.s["mode"])
            return
        self._saved = st
        closed = [recovery.trade_from_dict(d) for d in st.get("trades", [])
                  if d.get("status") == "CLOSED"]
        with self.lock:
            self.trades.extend(closed)
            self.trade_seq = max([int(st.get("trade_seq", 0))] + [t.id for t in closed])
            self.locked = bool(st.get("locked"))
            self.profit_locked = bool(st.get("profit_locked"))
        r = sum(t.pnl(None) for t in closed)
        logger.info("Restored today's state: %d closed trade(s), realised P/L %+.2f%s%s",
                    len(closed), r, " | LOSS LOCK on" if self.locked else "",
                    " | PROFIT TARGET reached" if self.profit_locked else "")

    def _restore(self, ix: IndexData):
        """Bring back this index's open trades and level-1 flags."""
        st = self._saved or {}
        saved_sides = st.get("sides", {})
        open_saved = [d for d in st.get("trades", []) if d.get("status") != "CLOSED"]
        for sd in self.sides.values():
            if sd.index != ix.name or sd.strategy is None:
                continue
            info = saved_sides.get(sd.key, {})
            flag = info.get("symbol") == sd.symbol and bool(info.get("first_level_traded"))
            flag = flag or any(t.side == sd.key and t.symbol == sd.symbol
                               and t.level == config.FIRST_LEVEL for t in self.trades)
            trade = None
            for d in open_saved:
                if d.get("side") == sd.key and d.get("symbol") == sd.symbol:
                    trade = recovery.trade_from_dict(d)
                    self._restored_keys.add(sd.key)
                    break
            pos = None
            if trade is not None:
                trade.status = "OPEN"
                pos = Position(level=trade.level, level_price=trade.level_price, sl=trade.sl,
                               target_level=trade.target_level, target_price=trade.target_price,
                               breakeven=trade.breakeven)
                with self.lock:
                    self.trades.append(trade)
                    sd.trade = trade
                logger.warning("%s RESTORED open trade #%d %s: level %g, entry %.2f, SL %.2f, "
                               "target %s", sd.key, trade.id, trade.symbol, trade.level,
                               trade.entry_price, trade.sl,
                               f"{trade.target_price:.2f}" if trade.target_price else "NONE")
            sd.strategy.restore(pos, flag)
            if flag:
                logger.info("%s: 0.5 already traded today - level 1 stays off", sd.key)
        if self.s["mode"] == "LIVE":
            self._reconcile_live(ix)

    def _report_unmatched(self):
        st = self._saved or {}
        for d in st.get("trades", []):
            if d.get("status") != "CLOSED" and d.get("side") not in self._restored_keys:
                logger.error("Saved open trade #%s %s %s is not the contract chosen now; it is "
                             "NOT managed. CHECK THIS POSITION AT ZERODHA.",
                             d.get("id"), d.get("side"), d.get("symbol"))

    def _reconcile_live(self, ix: IndexData):
        """LIVE: check restored trades against Zerodha, adopt unknown positions."""
        for sess in broker.active_sessions():
            try:
                pos = recovery.broker_positions(sess.kite)
                orders = sess.kite.orders() or []
            except Exception as e:
                logger.error("%s: could not read positions/orders (%s) - check positions "
                             "at Zerodha", sess.name, e)
                continue
            for sd in self.sides.values():
                if sd.index != ix.name or not sd.symbol:
                    continue
                held = pos.get(sd.symbol, {}).get("qty", 0)
                t = sd.trade
                leg = next((l for l in t.legs if l.account == sess.name), None) if t else None
                if leg is not None and not leg.failed and not leg.closed:
                    if held <= 0:
                        px = recovery.last_sell_fill(orders, sd.symbol) or t.sl
                        leg.exit_price = px
                        leg.closed = True
                        logger.warning("%s %s: position closed at Zerodha while the app was off "
                                       "(exit %.2f)", sess.name, sd.symbol, px)
                        continue
                    if held != leg.qty:
                        logger.warning("%s %s: Zerodha holds %d, saved %d - using %d",
                                       sess.name, sd.symbol, held, leg.qty, held)
                        leg.qty = held
                    if recovery.stop_status(orders, leg.sl_order_id) not in recovery.STOP_LIVE_STATES:
                        leg.sl_order_id = recovery.open_stop(orders, sd.symbol)
                        if leg.sl_order_id is None:
                            logger.warning("%s %s: no live stop at Zerodha - placing one",
                                           sess.name, sd.symbol)
                            self.router.move_sl(t, "RESTORE")
                elif t is None and held > 0:
                    self._adopt(sd, sess, pos[sd.symbol], orders)
            for sym, p in pos.items():
                if p["qty"] > 0 and sym.startswith(ix.inst_name) and not any(
                        sd.symbol == sym for sd in self.sides.values()):
                    logger.error("%s holds %d %s, which is not a contract chosen today. "
                                 "It is NOT managed - check it at Zerodha.", sess.name, p["qty"], sym)
        for sd in self.sides.values():
            t = sd.trade
            if sd.index == ix.name and t is not None and t.legs and t.all_legs_closed:
                with self.lock:
                    sd.strategy.position = None
                    sd.trade = None
                    t.reason = "CLOSED WHILE APP WAS OFF"
                    t.exit_time = _naive_now().strftime("%H:%M:%S")
                    self.router._finish(t)

    def _adopt(self, sd, sess, p, orders):
        """A position in the chosen contract with no saved trade: manage it."""
        st = sd.strategy
        lvl, lp = recovery.level_for_price(sd.levels, st.tradable, p["avg"])
        if lvl is None:
            return
        with self.lock:
            if sd.trade is None:
                pos = st._open(lvl, lp)
                self.trade_seq += 1
                t = Trade(id=self.trade_seq, side=sd.key, symbol=sd.symbol, level=lvl,
                          level_price=lp, sl=pos.sl, target_level=pos.target_level,
                          target_price=pos.target_price,
                          entry_time=_naive_now().strftime("%H:%M:%S"), signal_price=p["avg"],
                          exchange=sd.exchange, lot_size=sd.lot_size, tick=sd.tick_size)
                self.trades.append(t)
                sd.trade = t
            t = sd.trade
            leg = Leg(account=sess.name, qty=p["qty"], entry_price=p["avg"],
                      sl_order_id=recovery.open_stop(orders, sd.symbol))
            t.legs.append(leg)
        logger.warning("%s ADOPTED %s x%d @ %.2f from Zerodha (no saved trade): level %g, "
                       "SL %.2f, target %s", sd.key, sd.symbol, p["qty"], p["avg"], lvl,
                       t.sl, f"{t.target_price:.2f}" if t.target_price else "NONE")
        if leg.sl_order_id is None:
            self.router.move_sl(t, "ADOPT")

    def _state(self) -> dict:
        with self.lock:
            return {
                "date": config.now_ist().strftime("%Y-%m-%d"),
                "saved_at": config.now_ist().strftime("%H:%M:%S"),
                "version": config.APP_VERSION,
                "mode": self.s["mode"],
                "trade_seq": self.trade_seq,
                "locked": self.locked,
                "profit_locked": self.profit_locked,
                "sides": {k: {"symbol": sd.symbol,
                              "first_level_traded": bool(sd.strategy and
                                                         sd.strategy.first_level_traded),
                              "ref": ({"minute": sd.ref.minute.strftime("%H:%M"),
                                       "open": sd.ref.open, "high": sd.ref.high,
                                       "low": sd.ref.low, "close": sd.ref.close}
                                      if sd.ref else None)}
                          for k, sd in self.sides.items() if sd.symbol},
                "trades": [recovery.trade_to_dict(t) for t in self.trades],
            }

    def _save_state(self, force=False):
        if not force and time.time() - self._last_save < 2:
            return
        if not any(sd.symbol for sd in self.sides.values()):
            return                                # nothing chosen yet: keep any earlier file
        self._last_save = time.time()
        recovery.save_state(self._state())

    # ==================================================================
    # WebSocket (LTP only)
    # ==================================================================
    def _subscribe(self, tokens):
        tokens = [t for t in tokens if t and t not in self._sub_tokens]
        if not tokens:
            return
        self._sub_tokens.extend(tokens)
        if self.last_tick_at is None:
            self.last_tick_at = time.time()      # watchdog baseline: ticks expected from now
        if self.kws is None:
            self._connect_feed()
            return
        if self.feed_live:
            try:
                self.kws.subscribe(tokens)
                self.kws.set_mode(self.kws.MODE_LTP, tokens)
                logger.info("WebSocket: added %d instruments (%d total)", len(tokens),
                            len(self._sub_tokens))
            except Exception as e:
                logger.error("WebSocket subscribe failed: %s", e)
        # if not connected right now, on_connect subscribes the full list

    def _connect_feed(self):
        self.kws = KiteTicker(self.data.cfg["api_key"].strip(), self.data.kite.access_token)

        def on_connect(ws, resp):
            self.feed_live = True
            ws.subscribe(list(self._sub_tokens))
            ws.set_mode(ws.MODE_LTP, list(self._sub_tokens))
            logger.info("WebSocket connected (LTP), %d instruments", len(self._sub_tokens))

        def on_close(ws, code, reason):
            self.feed_live = False
            self._feed_gap = True
            if self.running:
                logger.warning("WebSocket closed: %s %s", code, reason)

        def on_error(ws, code, reason):
            self.feed_live = False
            self._feed_gap = True
            logger.warning("WebSocket error: %s %s", code, reason)

        def on_reconnect(ws, n):
            logger.warning("WebSocket reconnecting, attempt %d", n)

        def on_noreconnect(ws):
            logger.error("WebSocket could not reconnect - NO PRICES. Restart the engine.")

        self.kws.on_connect = on_connect
        self.kws.on_ticks = lambda ws, ticks: self._on_ticks(ticks)
        self.kws.on_close = on_close
        self.kws.on_error = on_error
        self.kws.on_reconnect = on_reconnect
        self.kws.on_noreconnect = on_noreconnect
        self.kws.connect(threaded=True)

    def _close_feed(self):
        if self.kws is not None:
            try:
                self.kws.close(1000, "stop")   # never kws.stop(): the reactor cannot restart
            except Exception:
                pass
            self.kws = None
        self.feed_live = False

    def _on_ticks(self, ticks):
        with self.lock:
            gap = time.time() - (self.last_tick_at or time.time())
            if self._feed_gap:
                self._feed_gap = False
                for sd in self.sides.values():
                    if sd.strategy is not None:
                        sd.strategy.reset_cross()
                logger.warning("Prices resumed after a disconnect / freeze (%.0f s since the last "
                               "tick). Crosses restart from the current price; nothing is bought "
                               "on the jump.", gap)
            if self.stalled:
                self.stalled = False
                logger.warning("Prices are back after %.0f s without ticks.", gap)
            self.last_tick_at = time.time()
            for t in ticks:
                self.ticks += 1
                ltp = t.get("last_price")
                if not ltp:
                    continue
                for sd in self.sides.values():
                    if sd.token == t["instrument_token"] and sd.strategy is not None:
                        sd.ltp = ltp
                        self._step(sd, ltp)

    def _watchdog(self):
        """No tick at all for stall_alarm_seconds while the market is open -> alarm."""
        if not self._sub_tokens or self.squared_off:
            return
        now = _naive_now().time()
        if not (MARKET_OPEN <= now <= MARKET_CLOSE):
            return
        limit = float(config.SETTINGS.get("stall_alarm_seconds",
                                          self.s.get("stall_alarm_seconds", 30)) or 0)
        if limit <= 0 or self.last_tick_at is None:
            return                                # off, or first tick not in yet
        quiet = time.time() - self.last_tick_at
        if quiet >= limit and not self.stalled:
            with self.lock:
                self.stalled = True
            logger.error("NO PRICES FOR %.0f s (WebSocket %s). While no prices arrive, SL / "
                         "target / entries cannot act. If the market is active, check the "
                         "internet connection and that the PC is awake.",
                         quiet, "connected" if self.feed_live else "DISCONNECTED")

    # ==================================================================
    # trading
    # ==================================================================
    def _entries_allowed(self):
        return self.running and not (self.halted or self.locked or self.profit_locked
                                     or self.squared_off)

    def _step(self, sd, ltp):
        acts = sd.strategy.on_tick(ltp, self._entries_allowed())
        self._apply(sd, acts, ltp)
        self._breakeven(sd, ltp)

    def _breakeven(self, sd, ltp):
        t = sd.trade
        if t is None or t.status != "OPEN" or not t.filled or sd.strategy.position is None:
            return
        pct = float(config.SETTINGS.get("breakeven_pct", self.s.get("breakeven_pct", 0)) or 0)
        act = sd.strategy.check_breakeven(ltp, t.entry_price, pct)
        if act is None:
            return
        t.sl = act["sl"]
        t.breakeven = True
        logger.info("%s BREAKEVEN %s: LTP %.2f covered %g%% of %.2f -> %.2f; SL %.2f -> %.2f (entry)",
                    sd.key, sd.symbol, ltp, pct, act["entry"], sd.strategy.position.target_price,
                    act["old_sl"], act["sl"])
        self.router.move_sl(t, "BREAKEVEN")

    def _apply(self, sd, actions, ltp):
        now = _naive_now()
        for a in actions:
            k = a["kind"]
            if k == "ENTER":
                self._open_trade(sd, a["position"], ltp, now)
            elif k == "EXIT":
                self._close_trade(sd, a["reason"], ltp, now)
            elif k == "ROLL":
                self._roll_trade(sd, a["position"], ltp, now)

    def _new_trade(self, sd, pos, ltp, now):
        self.trade_seq += 1
        t = Trade(id=self.trade_seq, side=sd.key, symbol=sd.symbol, level=pos.level,
                  level_price=pos.level_price, sl=pos.sl, target_level=pos.target_level,
                  target_price=pos.target_price, entry_time=now.strftime("%H:%M:%S"),
                  signal_price=ltp, exchange=sd.exchange, lot_size=sd.lot_size,
                  tick=sd.tick_size)
        self.trades.append(t)
        return t

    def _tgt(self, pos):
        return f"{pos.target_price:.2f} ({pos.target_level:g})" if pos.target_price else "NONE (run to square-off)"

    def _open_trade(self, sd, pos, ltp, now):
        t = self._new_trade(sd, pos, ltp, now)
        sd.trade = t
        logger.info("%s BUY %s @ %.2f | break %g (%.2f) | SL %.2f | target %s",
                    sd.key, sd.symbol, ltp, pos.level, pos.level_price, pos.sl, self._tgt(pos))
        if pos.level == config.FIRST_LEVEL:
            logger.info("%s: 0.5 traded - level 1 is off for the rest of the day", sd.key)
        self.router.enter(t, ltp)
        self._last_save = 0

    def _close_trade(self, sd, reason, ltp, now):
        t = sd.trade
        sd.trade = None
        if t is None:
            return
        t.reason = reason
        t.exit_time = now.strftime("%H:%M:%S")
        t.exit_signal = ltp
        logger.info("%s EXIT %s @ %.2f (%s)", sd.key, sd.symbol, ltp, reason)
        self.router.exit(t, ltp)

    def _roll_trade(self, sd, pos, ltp, now):
        old = sd.trade
        if old is None:
            self._open_trade(sd, pos, ltp, now)
            return
        old.reason = "TARGET"
        old.exit_time = now.strftime("%H:%M:%S")
        old.exit_signal = ltp
        logger.info("%s TARGET %g hit @ %.2f -> new trade at level %g, SL %.2f, target %s",
                    sd.key, old.target_level, ltp, pos.level, pos.sl, self._tgt(pos))
        if self.s.get("roll_mode", "HOLD") == "REORDER":
            sd.trade = None
            self.router.exit(old, ltp)
            self._open_trade(sd, pos, ltp, now)
        else:
            new = self._new_trade(sd, pos, ltp, now)
            sd.trade = new
            self.router.roll_hold(old, new, ltp)
            self._last_save = 0

    def _close_all(self, reason):
        now = _naive_now()
        for sd in self.sides.values():
            if sd.strategy is not None and sd.trade is not None:
                sd.strategy.force_exit(reason, sd.ltp or 0)
                self._close_trade(sd, reason, sd.ltp or sd.trade.signal_price, now)

    def _on_broker_stop(self, trade):
        with self.lock:
            sd = self.sides[trade.side]
            if sd.trade is trade:
                logger.info("%s stop filled at the broker for %s", trade.side, trade.symbol)
                was_be = sd.strategy.position is not None and sd.strategy.position.breakeven
                sd.strategy.position = None
                sd.trade = None
                trade.reason = "BREAKEVEN SL (broker)" if was_be else "SL (broker)"
                trade.exit_time = _naive_now().strftime("%H:%M:%S")
                trade.exit_signal = trade.sl
                self.router._finish(trade)

    def _on_trade_closed(self, t: Trade):
        pnl = t.pnl(None)
        trade_row({
            "side": t.side, "symbol": t.symbol, "level": f"{t.level:g}",
            "level_price": f"{t.level_price:.2f}", "entry_time": t.entry_time,
            "entry_price": f"{t.entry_price:.2f}", "sl": f"{t.sl:.2f}",
            "target": f"{t.target_price:.2f}" if t.target_price else "NONE",
            "exit_time": t.exit_time or "",
            "exit_price": f"{t.exit_price:.2f}" if t.exit_price is not None else "",
            "reason": t.reason, "qty": t.qty, "pnl": f"{pnl:.2f}", "mode": self.s["mode"],
        })
        logger.info("Trade #%d %s %s closed (%s) P/L %+.2f", t.id, t.side, t.symbol, t.reason, pnl)
        self._last_save = 0                      # save the state on the next loop

    # ==================================================================
    # risk
    # ==================================================================
    def day_pnl(self):
        realized = unrealized = 0.0
        for t in self.trades:
            sd = self.sides.get(t.side)
            ltp = sd.ltp if sd else None
            if t.status == "CLOSED":
                realized += t.pnl(None)
            else:
                unrealized += t.pnl(ltp)
        return realized, unrealized

    def _risk_check(self):
        """Loss lock and profit target, on closed + open P/L of every index
        and account together. Limits are read live, so a change in Settings
        applies at once."""
        with self.lock:
            if self.locked or self.profit_locked:
                return
            r, u = self.day_pnl()
            total = r + u
            loss = float(config.SETTINGS.get("max_daily_loss", self.s.get("max_daily_loss", 0)) or 0)
            if loss > 0 and total <= -loss:
                self.locked = True
                logger.warning("DAILY LOSS LIMIT HIT: P/L %.2f <= -%.2f. Entries LOCKED.", total, loss)
                if config.SETTINGS.get("close_on_lock", self.s["close_on_lock"]):
                    self._close_all("LOSS LOCK")
                self.status = "LOCKED"
                return
            profit = float(config.SETTINGS.get("max_daily_profit",
                                               self.s.get("max_daily_profit", 0)) or 0)
            if profit > 0 and total >= profit:
                self.profit_locked = True
                logger.warning("MAX DAILY PROFIT REACHED: P/L %.2f >= %.2f (closed %.2f + open %.2f). "
                               "Squaring off everything; no new entries today.", total, profit, r, u)
                self._close_all("PROFIT TARGET")
                self.status = "PROFIT DONE"

    # ==================================================================
    # status
    # ==================================================================
    def _wait_until(self, dt, quiet=False):
        while self.running and _naive_now() < dt:
            if quiet:
                # other indices are already trading while this one waits
                self._housekeeping()
            self._emit()
            time.sleep(0.25)

    def _set_status(self, st):
        self.status = st
        self._emit()

    def _emit(self):
        try:
            self.status_cb(self.snapshot())
        except Exception as e:
            logger.debug("status cb: %s", e)

    def snapshot(self):
        with self.lock:
            r, u = self.day_pnl()
            sides = {}
            for key, sd in self.sides.items():
                st = sd.strategy
                pos = st.position if st else None
                if pos:
                    state = "IN TRADE"
                elif st:
                    state = "WATCHING"
                else:
                    state = "—"
                sides[key] = {
                    "index": sd.index, "side": sd.side,
                    "symbol": sd.symbol, "ltp": sd.ltp, "ref": sd.ref,
                    "day_high": sd.day_high, "day_low": sd.day_low, "levels": sd.levels,
                    "state": state,
                    "first_level_traded": bool(st and st.first_level_traded),
                    "pos_level": pos.level if pos else None,
                    "entry": sd.trade.entry_price if sd.trade else None,
                    "sl": pos.sl if pos else None,
                    "breakeven": bool(pos and pos.breakeven),
                    "target": pos.target_price if pos else None,
                    "target_level": pos.target_level if pos else None,
                    "pnl": sd.trade.pnl(sd.ltp) if sd.trade else None,
                }
            trades = []
            for t in self.trades:
                sd = self.sides.get(t.side)
                trades.append({
                    "id": t.id, "side": t.side, "symbol": t.symbol, "level": t.level,
                    "entry_time": t.entry_time, "entry": t.entry_price, "sl": t.sl,
                    "target": t.target_price, "exit_time": t.exit_time, "exit": t.exit_price,
                    "reason": t.reason, "qty": t.qty, "status": t.status,
                    "pnl": t.pnl(sd.ltp if sd else None),
                })
            idx = {n: {"label": ix.label, "expiry": ix.expiry, "lot_size": ix.lot_size,
                       "spot": ix.spot} for n, ix in self.indices.items()}
            if self.locked:
                status = "LOCKED"
            elif self.profit_locked:
                status = "PROFIT DONE"
            else:
                status = self.status
            quiet = (time.time() - self.last_tick_at) if self.last_tick_at else None
            return {
                "status": status,
                "mode": self.s["mode"], "halted": self.halted, "locked": self.locked,
                "profit_locked": self.profit_locked,
                "feed": self.feed_live, "ticks": self.ticks, "stalled": self.stalled,
                "quiet_s": quiet, "indices": idx,
                "realized": r, "unrealized": u, "pnl": r + u,
                "max_loss": float(config.SETTINGS.get("max_daily_loss", 0) or 0),
                "max_profit": float(config.SETTINGS.get("max_daily_profit", 0) or 0),
                "sides": sides, "trades": trades,
            }
