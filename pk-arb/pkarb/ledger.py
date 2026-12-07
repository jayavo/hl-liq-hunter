"""Paper ledger: cash, positions locked until both markets resolve, settled P&L."""
from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path


@dataclass
class Position:
    id: str
    match_id: str
    poly_text: str
    kalshi_text: str
    direction: str
    contracts: float
    cost: float
    fees: float
    edge_pct: float
    apr_pct: float
    opened: float
    settle_ts: float
    confirmed: bool
    poly_url: str = ""
    kalshi_url: str = ""

    @property
    def profit(self) -> float:
        return self.contracts - self.cost


@dataclass
class Ledger:
    path: Path
    bankroll: float
    cash: float = 0.0
    realised: float = 0.0
    open: list[Position] = field(default_factory=list)
    closed: list[dict] = field(default_factory=list)

    @classmethod
    def load(cls, path: Path, bankroll: float) -> "Ledger":
        led = cls(path=path, bankroll=bankroll, cash=bankroll)
        if path.exists():
            d = json.loads(path.read_text())
            led.cash = d["cash"]
            led.realised = d["realised"]
            led.open = [Position(**p) for p in d.get("open", [])]
            led.closed = d.get("closed", [])[-200:]
        return led

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"cash": self.cash, "realised": self.realised,
                                   "open": [asdict(p) for p in self.open], "closed": self.closed[-200:]}, indent=1))
        tmp.replace(self.path)

    @property
    def locked(self) -> float:
        return sum(p.cost for p in self.open)

    @property
    def expected(self) -> float:
        return sum(p.profit for p in self.open)

    def holds(self, match_id: str) -> bool:
        return any(p.match_id == match_id for p in self.open)

    def add(self, pos: Position) -> None:
        self.cash -= pos.cost
        self.open.append(pos)
        self.save()

    def settle_due(self, now: float | None = None) -> list[Position]:
        """Paper assumption: both legs resolve the same way, so each pair pays $1."""
        now = now or time.time()
        done = [p for p in self.open if p.settle_ts <= now]
        for p in done:
            self.open.remove(p)
            self.cash += p.contracts
            self.realised += p.profit
            self.closed.append({**asdict(p), "settled": now, "pnl": round(p.profit, 4)})
        if done:
            self.save()
        return done
