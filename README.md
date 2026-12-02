# SENSEX Fib Breakout — Zerodha Kite

SENSEX options breakout + Fibonacci strategy on the Zerodha Kite Connect API.
Implements *SENSEX & BANK NIFTY Automated Options Breakout + Fibonacci Strategy — UPDATED*
SENSEX, Bank Nifty or both.

## The day (v2.1)

| Time | What happens |
|---|---|
| before 09:16 | Login, load instruments (SENSEX: BFO, Bank Nifty: NFO), nearest expiry, candidate strikes |
| 09:16:10 | Read the 09:15 candle of the strikes from REST (**the only REST candle read of the day**), pick one CE and one PE whose 09:15 **High** is in ₹400–₹600, closest to ₹500. A restart the same day reuses this candle and these contracts |
| levels | Day High = H + √H, Day Low = L − √L, decimals cut off (550 → 573, 460 → 438). Levels 0, 0.5, 1, 1.618, 2.618 … 10.618 from Day Low (0) to Day High (1) |
| trading | WebSocket only. BUY the moment a tick crosses UP through a level ≥ 0.5. No candle check. Price already above a level must come back below and cross again |
| level 1 | Traded only if no 0.5 trade was taken that day. Once 0.5 is traded, level 1 is off for the day and a 0.5 trade targets 1.618 |
| exits | SL = broken level − ₹10. Target = next level; reaching it exits and opens a new trade there. 10.618 has no target and runs to square-off |
| risk | Daily rupee loss limit and profit target across all accounts; breakeven stop; emergency stop |
| 15:15 | Square-off |

CE and PE are fully independent. No trade below 0.5, no trade on downward breaks.

## Restart safety and feed watchdog (v2.1)

* `logs/state_YYYY-MM-DD.json` is rewritten every 2 s (forced to disk, previous copy kept
  as `.bak`; if both are lost, closed trades are rebuilt from the trades CSV): every trade of the day, the
  "0.5 traded" flag per contract, and the loss / profit locks. After a restart (or
  Stop → Start) the same day, open trades are managed again and the day's P/L carries on.
* LIVE: on start the saved trades are checked against Zerodha's positions and orders.
  A position that closed while the app was off is booked at its fill; a missing stop is
  placed again; a position in the chosen contract with no saved trade is adopted.
* No tick at all for 30 s in market hours → red alarm in the status strip and the log.
  After a real outage (WebSocket dropped, or the PC / app was asleep or frozen) crosses
  restart from the first new price, so a jump across a level during the outage is not
  bought. A merely quiet market only raises the alarm. Windows is kept awake while the
  engine runs.
* The 09:15 candle and the chosen contracts are saved too. A restart the same day uses
  them again (from the state file, else the candles CSV) and does **not** read the
  09:15 candle again, so the levels stay the same all day even if Zerodha corrects
  that candle later.
* A CSV that is open in Excel no longer loses rows: they wait in `<name>_pending.csv`
  and are moved in once the file is closed (or at the next start-up).

## Index, profit target, breakeven (v1.6)

| Setting | What it does |
|---|---|
| **Index** = SENSEX / BANKNIFTY / BOTH | SENSEX options on BFO (spot `BSE:SENSEX`), Bank Nifty options on NFO (spot `NSE:NIFTY BANK`), nearest expiry from Kite's instrument list. BOTH runs four independent contracts (SENSEX CE/PE, BANK NIFTY CE/PE). Bank Nifty has its own premium range, target, strike window and reference-candle time (`bn_` settings); each index starts trading as soon as its own reference candle is in. |
| **Max daily profit** (₹, 0 = off) | Closed + open P/L of every index and account together. When reached, every open trade is squared off and no new entries are taken (status PROFIT DONE). |
| **Breakeven %** (default 30, 0 = off) | Entry 500, target 600: once LTP reaches 530 the stop moves to 500 (the entry fill, rounded up to the tick). Once per trade, never lowers the stop, not used on 10.618 (no target). LIVE modifies the stop order at Zerodha. |

Lots per account apply to both indices; quantity = lots × that index's lot size.

## Data

| Source | Used for |
|---|---|
| REST `historical_data` (1-minute) | the 09:15 reference candle of each strike, once, at selection |
| WebSocket (LTP mode) | everything else: level crosses, stop-loss, target, breakeven, P/L |

## Running from source (Mac)

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python src/test_logic.py     # offline rule checks
python src/main.py
```

1. **Accounts** tab: add name, API key, API secret, lots → *Add / Update* → *Login selected*.
2. **Settings** tab: check values, keep **PAPER** for testing → *Save settings*.
3. **Start**.

Redirect URL on developers.kite.trade must be exactly `http://127.0.0.1:8765/`.

## Files

| | |
|---|---|
| `src/strategy.py` | All rules, pure Python, no broker |
| `src/engine.py` | Daily flow, selection, ticks, risk, square-off |
| `src/restfeed.py` | REST read of the 09:15 reference candle |
| `src/recovery.py` | State file, restart restore, Zerodha position check |
| `src/broker.py` | Account sessions, paper/live order router, stop handling |
| `src/kite_auth.py` | Daily Kite login with local redirect catcher |
| `src/gui.py` | CustomTkinter dashboard |
| `src/test_logic.py` | Offline tests (CI runs these before building) |

Logs (next to the EXE): `logs/app_*.log`, `logs/trades_*.csv`, `logs/orders_*.csv`,
`logs/state_*.json`.
`settings.json` and `tokens/` hold secrets and are git-ignored.

## Notes

* LIVE orders: MARKET buy (Kite auto market protection) → SELL stop at level − 10.
  Default stop type is **SL** (stop-limit, limit = trigger − buffer) because Zerodha
  generally rejects SL-M on options; switch in Settings if your account allows SL-M.
* **Roll mode HOLD** (default): when a target level is reached, the old trade
  is booked and the position is carried into the new one by moving the stop — same
  result as sell + buy without two extra orders. **REORDER** really sells and buys.
* Since 1 April 2026 API order placement needs a static IP registered in the Kite
  developer console. Run LIVE from that machine/VPS.

## Build

Every push to `main` runs the tests on Ubuntu, then builds `SENSEX_Fib_Breakout.exe`
on Windows. Download it from the Actions run page.
