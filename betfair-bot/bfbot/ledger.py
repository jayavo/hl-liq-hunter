"""Results: trades.csv per closed trade, races.csv per settled race, and the day's totals.

Betfair charges commission on your NET winnings in each market, so profit is settled race by race once
the result is known (paper mode reads the real result from Betfair)."""
from __future__ import annotations

import csv
import json
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger("bfbot.ledger")


@dataclass
class Pending:
    market_id: str
    name: str
    closed_at: float
    legs: list[tuple[int, float, float]] = field(default_factory=list)   # (selection, if wins, if loses)


class Ledger:
    def __init__(self, data_dir: str, commission: float):
        self.dir = Path(data_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.commission = commission
        self.pending: dict[str, Pending] = {}
        self.day = time.strftime("%Y-%m-%d")
        self.today = self._blank()
        self.total = self._blank()
        self._load()

    @staticmethod
    def _blank() -> dict:
        return dict(net=0.0, gross=0.0, commission=0.0, races=0, trades=0, wins=0, losses=0, scratches=0)

    def _load(self) -> None:
        p = self.dir / "state.json"
        if p.exists():
            try:
                j = json.loads(p.read_text())
                self.total.update(j.get("total", {}))
                if j.get("day") == self.day:
                    self.today.update(j.get("today", {}))
            except Exception as e:  # noqa: BLE001
                log.warning("could not read state.json: %s", e)

    def _save(self) -> None:
        (self.dir / "state.json").write_text(json.dumps({"day": self.day, "today": self.today, "total": self.total}))

    def roll_day(self) -> None:
        d = time.strftime("%Y-%m-%d")
        if d != self.day:
            log.info("new day. Yesterday: %+.2f net over %d trades", self.today["net"], self.today["trades"])
            self.day, self.today = d, self._blank()
            self._save()

    def add_trade(self, t, mode: str) -> None:
        w, lo = t.pnl()
        p = self.pending.setdefault(t.market_id, Pending(t.market_id, t.market, time.time()))
        p.legs.append((t.sel, w, lo))
        p.closed_at = time.time()
        est = (w + lo) / 2
        for d in (self.today, self.total):
            d["trades"] += 1
            key = "wins" if est > 0.01 else ("losses" if est < -0.01 else "scratches")
            d[key] += 1
        f = self.dir / "trades.csv"
        new = not f.exists()
        with f.open("a", newline="") as fh:
            wr = csv.writer(fh)
            if new:
                wr.writerow(["closed", "mode", "race", "runner", "side", "stake", "entry", "target", "reason",
                             "secs_held", "if_wins", "if_loses", "orders"])
            orders = " | ".join(f"{o.role}:{o.side} {o.matched:.2f}/{o.size:.2f}@{o.avg or o.price:.2f}" for o in t.orders)
            wr.writerow([time.strftime("%Y-%m-%d %H:%M:%S"), mode, t.market, t.runner, t.side, t.stake, t.entry, t.target,
                         t.reason, round(t.closed - t.opened), f"{w:.2f}", f"{lo:.2f}", orders])
        self._save()

    def settle(self, market_id: str, winner: int | None, estimated: bool = False) -> dict | None:
        p = self.pending.pop(market_id, None)
        if p is None:
            return None
        if winner is None:
            gross = sum((w + lo) / 2 for _, w, lo in p.legs)
        else:
            gross = sum(w if sel == winner else lo for sel, w, lo in p.legs)
        comm = round(self.commission * gross, 2) if gross > 0 else 0.0
        net = gross - comm
        for d in (self.today, self.total):
            d["gross"] += gross
            d["commission"] += comm
            d["net"] += net
            d["races"] += 1
        f = self.dir / "races.csv"
        new = not f.exists()
        with f.open("a", newline="") as fh:
            wr = csv.writer(fh)
            if new:
                wr.writerow(["settled", "race", "trades", "gross", "commission", "net", "result"])
            wr.writerow([time.strftime("%Y-%m-%d %H:%M:%S"), p.name, len(p.legs), f"{gross:.2f}", f"{comm:.2f}", f"{net:.2f}",
                         "estimated (no result)" if winner is None else ("estimated" if estimated else "result")])
        self._save()
        log.info("SETTLED %s: %d trades, gross %+.2f, commission %.2f, net %+.2f", p.name, len(p.legs), gross, comm, net)
        return {"name": p.name, "gross": gross, "commission": comm, "net": net}

    def pending_value(self) -> float:
        return sum((w + lo) / 2 for p in self.pending.values() for _, w, lo in p.legs)
