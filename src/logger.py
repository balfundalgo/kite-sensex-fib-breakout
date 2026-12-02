"""
logger.py
=========
One app log per day plus two CSV trails:

  logs/app_YYYY-MM-DD.log     everything the engine does
  logs/trades_YYYY-MM-DD.csv  one row per strategy trade (entry -> exit)
  logs/orders_YYYY-MM-DD.csv  one row per broker order, per account
  logs/candles_YYYY-MM-DD.csv the REST reference candles used for the levels

v2.0: a CSV that is open in Excel (locked on Windows) no longer loses rows.
Each write is retried; if the file stays locked the row goes to
<name>_pending.csv and is moved into the real file on the next write that
succeeds (25 Nov: 14 trades were lost with "Permission denied").
"""

import csv
import logging
import threading
import time
from datetime import datetime

import config

_gui_sinks = []
_csv_lock = threading.Lock()


class _GuiHandler(logging.Handler):
    def emit(self, record):
        line = self.format(record)
        for sink in list(_gui_sinks):
            try:
                sink(line)
            except Exception:
                pass


def add_gui_sink(fn):
    _gui_sinks.append(fn)


def _today() -> str:
    return config.now_ist().strftime("%Y-%m-%d")


def setup() -> logging.Logger:
    log = logging.getLogger("fib")
    if log.handlers:
        return log
    log.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s  %(levelname)-7s %(message)s", "%H:%M:%S")

    fh = logging.FileHandler(config.LOG_DIR / f"app_{_today()}.log", encoding="utf-8")
    fh.setFormatter(logging.Formatter("%(asctime)s  %(levelname)-7s %(message)s"))
    log.addHandler(fh)

    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    log.addHandler(sh)

    gh = _GuiHandler()
    gh.setFormatter(fmt)
    log.addHandler(gh)

    logging.getLogger("kiteconnect").setLevel(logging.WARNING)
    return log


logger = setup()


TRADE_FIELDS = ["date", "side", "symbol", "level", "level_price", "entry_time",
                "entry_price", "sl", "target", "exit_time", "exit_price",
                "reason", "qty", "pnl", "mode"]

ORDER_FIELDS = ["time", "account", "broker", "symbol", "txn", "order_type",
                "level", "qty", "price", "trigger", "entry", "sl", "target",
                "order_id", "result", "mode"]


CANDLE_FIELDS = ["time", "side", "symbol", "minute", "open", "high", "low", "close",
                 "colour", "event", "lag_s", "previous"]


_locked_warned = set()


def _write_rows(path, fields: list, rows: list) -> None:
    new = not path.exists() or path.stat().st_size == 0
    with open(path, "a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        if new:
            w.writeheader()
        for r in rows:
            w.writerow(r)


def _read_rows(path) -> list:
    try:
        with open(path, newline="", encoding="utf-8") as f:
            return list(csv.DictReader(f))
    except FileNotFoundError:
        return []


def _append(prefix: str, fields: list, row: dict, attempts: int = 3,
            pause: float = 0.25) -> None:
    path = config.LOG_DIR / f"{prefix}_{_today()}.csv"
    pending = config.LOG_DIR / f"{prefix}_{_today()}_pending.csv"
    with _csv_lock:
        if path.name in _locked_warned:
            attempts = 1          # known to be locked: one quick try, no waiting on the tick path
        for i in range(attempts):
            try:
                rows = _read_rows(pending) + [row]
                _write_rows(path, fields, rows)
            except PermissionError:
                if i + 1 < attempts:
                    time.sleep(pause)
                continue
            except OSError as e:
                logger.error("%s: write failed: %s", path.name, e)
                break
            if len(rows) > 1:
                try:
                    pending.unlink()
                except OSError:
                    # cannot remove it: empty it so its rows are not written twice
                    open(pending, "w").close()
                logger.info("%s: %d held row(s) written now that the file is free",
                            path.name, len(rows) - 1)
                _locked_warned.discard(path.name)
            return
        try:
            _write_rows(pending, fields, [row])
            if path.name not in _locked_warned:
                _locked_warned.add(path.name)
                logger.warning("%s is open in another program (Excel?). Rows are kept in %s "
                               "and moved in when it is closed.", path.name, pending.name)
        except OSError as e:
            logger.error("%s: could not save the row anywhere: %s  ROW: %s", path.name, e, row)


def flush_pending() -> None:
    """At start-up: move rows held in *_pending.csv (file was open in Excel
    last time) into the real files, if they are free now."""
    today = _today()
    for prefix, fields in (("trades", TRADE_FIELDS), ("orders", ORDER_FIELDS),
                           ("candles", CANDLE_FIELDS)):
        path = config.LOG_DIR / f"{prefix}_{today}.csv"
        pending = config.LOG_DIR / f"{prefix}_{today}_pending.csv"
        with _csv_lock:
            rows = _read_rows(pending)
            if not rows:
                continue
            try:
                _write_rows(path, fields, rows)
            except OSError:
                logger.warning("%s still open in another program; %d row(s) stay in %s",
                               path.name, len(rows), pending.name)
                continue
            try:
                pending.unlink()
            except OSError:
                open(pending, "w").close()
            logger.info("%s: %d held row(s) moved in from %s", path.name, len(rows), pending.name)


def trade_row(row: dict) -> None:
    row.setdefault("date", _today())
    _append("trades", TRADE_FIELDS, row)


def order_row(row: dict) -> None:
    row.setdefault("time", datetime.now().strftime("%H:%M:%S"))
    row.setdefault("broker", config.BROKER)
    _append("orders", ORDER_FIELDS, row)


def candle_row(row: dict) -> None:
    row.setdefault("time", datetime.now().strftime("%H:%M:%S"))
    _append("candles", CANDLE_FIELDS, row)
