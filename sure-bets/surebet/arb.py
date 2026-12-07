"""Arbitrage math. Pure functions, no I/O.

Decimal odds throughout. Exchange commission is charged on net winnings, so a back bet at odds O
with commission c pays like a commission-free bet at  1 + (O - 1) * (1 - c).

Back-back arb (n outcomes, one back bet on each):
    inverse sum  S = sum(1 / O_eff_i)            arb when S < 1
    stake_i      = total * (1 / O_eff_i) / S     every outcome returns total / S
    profit       = total / S - total

Back-lay arb (back outcome X at a bookie, lay X on an exchange with commission c):
    lay stake    L = B_eff * back / (lay_odds - c)     equalises both results
    profit       = L * (1 - c) - back                 arb when B_eff > lay_odds - c ... i.e. profit > 0
    liability    = L * (lay_odds - 1)                  money the exchange holds
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass


def eff_odds(odds: float, commission: float = 0.0) -> float:
    return 1.0 + (odds - 1.0) * (1.0 - commission)


def round_stake(x: float, step: float) -> float:
    if step <= 0:
        return round(x, 2)
    return max(step, round(x / step) * step)


@dataclass
class Leg:
    outcome: str
    book: str
    odds: float
    kind: str = "back"          # back | lay
    commission: float = 0.0
    stake: float = 0.0          # back stake, or lay stake (backer's stake) for a lay leg
    liability: float = 0.0      # lay only: what you lose if the outcome wins
    returns: float = 0.0        # back only: stake * effective odds

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class Arb:
    kind: str                   # "back" (all outcomes backed) or "lay" (back + lay one outcome)
    legs: list[Leg]
    outlay: float               # money you need across all accounts
    profit: float               # worst-case profit after commission, with rounded stakes
    pct: float                  # profit / outlay * 100
    inverse_sum: float          # back arbs: S; lay arbs: outlay ratio (for reference)


def back_arb(prices: list[tuple[str, str, float, float]], total: float, step: float = 0.0) -> Arb | None:
    """prices: (outcome, book, odds, commission), one per outcome. None unless every outcome is priced >1."""
    if len(prices) < 2 or any(o <= 1.0 for _, _, o, _ in prices):
        return None
    effs = [eff_odds(o, c) for _, _, o, c in prices]
    s = sum(1.0 / e for e in effs)
    legs = []
    for (name, book, odds, comm), e in zip(prices, effs):
        stake = round_stake(total * (1.0 / e) / s, step)
        legs.append(Leg(name, book, odds, "back", comm, stake, 0.0, stake * e))
    outlay = sum(lg.stake for lg in legs)
    profit = min(lg.returns for lg in legs) - outlay
    return Arb("back", legs, outlay, profit, profit / outlay * 100 if outlay else 0.0, s)


def back_lay_arb(outcome: str, back_book: str, back_odds: float, back_comm: float,
                 lay_book: str, lay_odds: float, lay_comm: float, total: float, step: float = 0.0) -> Arb | None:
    """Back `outcome` at back_book, lay it at lay_book. `total` = back stake + lay liability."""
    if back_odds <= 1.0 or lay_odds <= 1.0 or lay_odds - lay_comm <= 0:
        return None
    be = eff_odds(back_odds, back_comm)
    k = be / (lay_odds - lay_comm)                 # lay stake per unit back stake
    back = round_stake(total / (1.0 + k * (lay_odds - 1.0)), step)
    lay = round(back * k, 2)                       # exchanges take pennies, so no coarse rounding here
    liability = lay * (lay_odds - 1.0)
    win = back * (be - 1.0) - liability            # outcome happens
    lose = lay * (1.0 - lay_comm) - back           # outcome doesn't happen
    profit = min(win, lose)
    outlay = back + liability
    legs = [Leg(outcome, back_book, back_odds, "back", back_comm, back, 0.0, back * be),
            Leg(outcome, lay_book, lay_odds, "lay", lay_comm, lay, liability, 0.0)]
    return Arb("lay", legs, outlay, profit, profit / outlay * 100 if outlay else 0.0, k)


def outcome_table(a: Arb) -> list[tuple[str, float]]:
    """Net result for each way the event can go, for the bet-slip panel."""
    if a.kind == "back":
        return [(lg.outcome, lg.returns - a.outlay) for lg in a.legs]
    back, lay = a.legs
    win = back.stake * (eff_odds(back.odds, back.commission) - 1.0) - lay.liability
    lose = lay.stake * (1.0 - lay.commission) - back.stake
    return [(f"{back.outcome} wins", win), (f"{back.outcome} doesn't", lose)]


def implied_margin(odds: list[float]) -> float:
    """Bookmaker overround in % for one book's full market (for display)."""
    if not odds or any(o <= 1 for o in odds):
        return math.nan
    return (sum(1 / o for o in odds) - 1) * 100
