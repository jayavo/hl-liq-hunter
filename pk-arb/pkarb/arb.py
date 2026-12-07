"""Fee and arbitrage math.

A binary arb buys one side on each venue so that exactly one leg pays $1 at settlement:
  direction "PY_KN": Polymarket YES + Kalshi NO
  direction "PN_KY": Polymarket NO  + Kalshi YES
Profit per pair = 1 - price_a - price_b - fees. It is only risk-free if both markets
settle on the same event the same way; different rulebooks break that.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

Level = tuple[float, float]  # (price in $, size in contracts)


def kalshi_fee(contracts: float, price: float, rate: float = 0.07) -> float:
    """Kalshi taker fee for one order, rounded up to the next cent."""
    raw = rate * contracts * price * (1 - price)
    return math.ceil(round(raw * 100, 6)) / 100


def poly_fee(contracts: float, price: float, rate: float = 0.05) -> float:
    """Polymarket taker fee (USDC, 5 dp)."""
    return round(rate * contracts * price * (1 - price), 5)


def complement(bids: list[Level]) -> list[Level]:
    """Bids on one side are asks on the other at 1 - price. Returns asks sorted cheapest first."""
    return sorted(((round(1 - p, 4), s) for p, s in bids if 0 < p < 1 and s > 0), key=lambda x: x[0])


@dataclass
class Fill:
    direction: str
    contracts: float = 0.0
    poly_cost: float = 0.0       # $ spent on the Polymarket leg (before fee)
    kalshi_cost: float = 0.0
    poly_fee: float = 0.0
    kalshi_fee: float = 0.0
    fixed_cost: float = 0.0
    poly_vwap: float = 0.0
    kalshi_vwap: float = 0.0
    legs: list = field(default_factory=list)

    @property
    def cost(self) -> float:
        return self.poly_cost + self.kalshi_cost + self.poly_fee + self.kalshi_fee + self.fixed_cost

    @property
    def profit(self) -> float:
        return self.contracts - self.cost

    @property
    def edge_pct(self) -> float:
        return 100 * self.profit / self.cost if self.cost > 0 else 0.0


def walk(direction: str, poly_asks: list[Level], kalshi_asks: list[Level], budget: float,
         k_rate: float, p_rate: float, min_edge_pct: float, fixed_cost: float = 0.0) -> Fill:
    """Walk both ask ladders together, buying matched pairs while each extra pair still
    clears min_edge_pct after fees, up to `budget` dollars all-in."""
    f = Fill(direction=direction, fixed_cost=fixed_cost)
    pa = [list(x) for x in poly_asks]
    ka = [list(x) for x in kalshi_asks]
    i = j = 0
    pc = kc = spent = 0.0
    budget -= fixed_cost
    while i < len(pa) and j < len(ka):
        p, ps = pa[i]
        k, ks = ka[j]
        unit = p + k + p_rate * p * (1 - p) + k_rate * k * (1 - k)
        if unit <= 0 or (1 - unit) / unit * 100 < min_edge_pct:
            break
        room = math.floor((budget - spent) / unit)
        q = math.floor(min(ps, ks, room))
        if q <= 0:
            break
        f.legs.append((p, k, q))
        f.contracts += q
        pc += p * q
        kc += k * q
        spent += unit * q
        pa[i][1] -= q
        ka[j][1] -= q
        if pa[i][1] < 1:
            i += 1
        if ka[j][1] < 1:
            j += 1
    if f.contracts <= 0:
        return Fill(direction=direction)
    f.poly_cost, f.kalshi_cost = pc, kc
    f.poly_vwap, f.kalshi_vwap = pc / f.contracts, kc / f.contracts
    f.poly_fee = sum(poly_fee(q, p, p_rate) for p, _, q in f.legs)
    f.kalshi_fee = kalshi_fee(f.contracts, f.kalshi_vwap, k_rate)  # one Kalshi order, fee on avg px
    return f


def apr_pct(edge_pct: float, days: float) -> float:
    return edge_pct * 365 / max(days, 1.0)
