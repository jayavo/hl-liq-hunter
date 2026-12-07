"""Positions and the money they made, saved to data/state.json so restarts lose nothing.
Every opened/closed pair goes to trades.csv and every funding payment to funding.csv."""
from __future__ import annotations

import csv
import json
import os
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path


@dataclass
class Position:
    coin: str
    spot_name: str
    qty: float
    spot_entry: float
    perp_entry: float
    margin: float          # USDC set aside for the isolated short
    lev: int
    liq_px: float
    stop_px: float
    opened: float
    fees: float            # entry fees so far (exit fees added on close)
    exp_apr: float         # what we expected when entering
    funding: float = 0.0   # funding collected
    last_funding_ms: int = 0
    payments: int = 0
    stop_oid: int | None = None

    def value(self, spot_px: float, perp_px: float) -> float:
        """what this pair is worth now: spot + perp margin + short P&L"""
        return self.qty * spot_px + self.margin + (self.perp_entry - perp_px) * self.qty

    def cost(self) -> float:
        return self.qty * self.spot_entry + self.margin

    def held_h(self, now: float | None = None) -> float:
        return ((now or time.time()) - self.opened) / 3600


@dataclass
class Ledger:
    start: float
    cash: float
    positions: dict[str, Position] = field(default_factory=dict)
    funding_total: float = 0.0
    fees_total: float = 0.0
    realised: float = 0.0          # closed-pair P&L incl. funding and fees
    closed: list[dict] = field(default_factory=list)
    started: float = field(default_factory=time.time)

    # ---------------------------------------------------------------- persistence
    @classmethod
    def load(cls, data_dir: str, start: float) -> "Ledger":
        p = Path(data_dir) / "state.json"
        Path(data_dir).mkdir(parents=True, exist_ok=True)
        if not p.exists():
            return cls(start=start, cash=start)
        d = json.loads(p.read_text())
        d["positions"] = {k: Position(**v) for k, v in d.get("positions", {}).items()}
        return cls(**d)

    def save(self, data_dir: str) -> None:
        p = Path(data_dir) / "state.json"
        tmp = p.with_suffix(".tmp")
        d = asdict(self)
        d["closed"] = d["closed"][-200:]
        tmp.write_text(json.dumps(d, indent=1))
        os.replace(tmp, p)

    @staticmethod
    def _csv(data_dir: str, name: str, row: dict) -> None:
        p = Path(data_dir) / name
        new = not p.exists()
        with open(p, "a", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(row))
            if new:
                w.writeheader()
            w.writerow(row)

    # ---------------------------------------------------------------- bookkeeping
    def equity(self, marks: dict[str, tuple[float, float]]) -> float:
        tot = self.cash
        for p in self.positions.values():
            s, f = marks.get(p.coin, (p.spot_entry, p.perp_entry))
            tot += p.value(s, f)
        return tot

    def open(self, pos: Position, data_dir: str) -> None:
        self.cash -= pos.cost() + pos.fees
        self.fees_total += pos.fees
        self.positions[pos.coin] = pos
        self._csv(data_dir, "trades.csv", dict(ts=int(time.time()), action="open", coin=pos.coin, qty=pos.qty,
                                               spot_px=pos.spot_entry, perp_px=pos.perp_entry, fees=round(pos.fees, 4),
                                               funding=0, pnl=0, reason=f"exp {pos.exp_apr:.1f}% APR"))

    def add_funding(self, coin: str, t_ms: int, rate: float, amount: float, data_dir: str) -> None:
        p = self.positions[coin]
        p.funding += amount
        p.payments += 1
        p.last_funding_ms = max(p.last_funding_ms, t_ms)
        self.cash += amount
        self.funding_total += amount
        self._csv(data_dir, "funding.csv", dict(ts=t_ms // 1000, coin=coin, rate=rate, usd=round(amount, 6)))

    def close(self, coin: str, spot_px: float, perp_px: float, fees: float, reason: str, data_dir: str) -> dict:
        p = self.positions.pop(coin)
        back = p.value(spot_px, perp_px) - fees
        self.cash += back
        self.fees_total += fees
        pnl = back - p.cost() - p.fees + p.funding
        self.realised += pnl
        rec = dict(coin=coin, opened=p.opened, closed=time.time(), held_h=round(p.held_h(), 1),
                   funding=round(p.funding, 4), fees=round(p.fees + fees, 4), pnl=round(pnl, 4), reason=reason,
                   price_pnl=round(back + fees - p.cost(), 4))
        self.closed.append(rec)
        self._csv(data_dir, "trades.csv", dict(ts=int(time.time()), action="close", coin=coin, qty=p.qty,
                                               spot_px=spot_px, perp_px=perp_px, fees=round(fees, 4),
                                               funding=round(p.funding, 4), pnl=round(pnl, 4), reason=reason))
        return rec
