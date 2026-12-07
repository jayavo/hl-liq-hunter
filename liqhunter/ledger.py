"""SQLite trade ledger: all-time stats survive restarts."""
from __future__ import annotations

import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path


def day_start(ts: float | None = None) -> float:
    d = datetime.fromtimestamp(ts or time.time(), tz=timezone.utc)
    return d.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


class Ledger:
    def __init__(self, path: str | Path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path))
        self.db.execute("""CREATE TABLE IF NOT EXISTS trades(
            id INTEGER PRIMARY KEY, mode TEXT, coin TEXT, side TEXT, size REAL,
            entry REAL, exit REAL, opened REAL, closed REAL, pnl REAL, fees REAL, reason TEXT, trace TEXT)""")
        self.db.commit()

    def record(self, mode, coin, side, size, entry, exit_, opened, closed, pnl, fees, reason, trace="") -> None:
        self.db.execute("INSERT INTO trades(mode,coin,side,size,entry,exit,opened,closed,pnl,fees,reason,trace)"
                        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                        (mode, coin, side, size, entry, exit_, opened, closed, pnl, fees, reason, trace))
        self.db.commit()

    def stats(self, mode: str) -> dict:
        q = self.db.execute
        tot = q("SELECT COUNT(*), COALESCE(SUM(pnl),0), COALESCE(SUM(pnl>0),0), COALESCE(SUM(pnl<=0),0),"
                " COALESCE(SUM(side='long'),0), COALESCE(SUM(side='short'),0) FROM trades WHERE mode=?",
                (mode,)).fetchone()
        today = q("SELECT COUNT(*), COALESCE(SUM(pnl),0) FROM trades WHERE mode=? AND closed>=?",
                  (mode, day_start())).fetchone()
        best = q("SELECT coin, SUM(pnl) s FROM trades WHERE mode=? GROUP BY coin ORDER BY s DESC LIMIT 1",
                 (mode,)).fetchone()
        return {"trades": tot[0], "pnl_all": tot[1], "wins": tot[2], "losses": tot[3],
                "longs": tot[4], "shorts": tot[5], "trades_today": today[0], "pnl_today": today[1],
                "best_coin": f"{best[0]} {best[1]:+,.2f}" if best else "-"}

    def recent(self, mode: str, n: int = 20) -> list[tuple]:
        return self.db.execute("SELECT closed, coin, side, entry, exit, pnl, reason FROM trades WHERE mode=?"
                               " ORDER BY closed DESC LIMIT ?", (mode, n)).fetchall()

    def realized_before(self, mode: str, ts: float) -> float:
        return self.db.execute("SELECT COALESCE(SUM(pnl),0) FROM trades WHERE mode=? AND closed<?",
                               (mode, ts)).fetchone()[0]
