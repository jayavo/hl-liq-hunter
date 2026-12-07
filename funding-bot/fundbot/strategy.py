"""Decision maths for the cash-and-carry: long spot + short perp collects funding while
price moves cancel out. All pure functions."""
from __future__ import annotations

from dataclasses import dataclass, field

from .config import AppCfg
from .market import Pair, apr


def avg_rate(history: list[tuple[int, float]], hours: float, now_ms: int) -> float | None:
    """mean hourly funding over the last `hours` (history = [(time_ms, rate)])"""
    cut = now_ms - hours * 3_600_000
    xs = [r for t, r in history if t >= cut]
    return sum(xs) / len(xs) if xs else None


def expected_rate(history: list[tuple[int, float]], now_rate: float, now_ms: int) -> float:
    """What we plan on earning: a blend of the 24h and 3-day averages, never above the
    current hour. Funding spikes fade fast, so the conservative number wins."""
    a24 = avg_rate(history, 24, now_ms)
    a72 = avg_rate(history, 72, now_ms)
    if a24 is None:
        return min(now_rate, 0.0) if now_rate < 0 else now_rate * 0.5
    blend = 0.5 * a24 + 0.5 * (a72 if a72 is not None else a24)
    return min(blend, now_rate) if now_rate > 0 else min(blend, 0.0)


def round_trip_cost_pct(cfg: AppCfg, spot_spread: float, perp_spread: float) -> float:
    """taker fees on 4 fills (spot buy/sell, perp sell/buy) + half-spread crossed on each"""
    f = cfg.fees
    return 2 * (f.spot_taker_pct + f.perp_taker_pct) + spot_spread + perp_spread


def breakeven_hours(cost_pct: float, rate_hr: float) -> float:
    if rate_hr <= 0:
        return float("inf")
    return cost_pct / (rate_hr * 100)


def short_liq_px(entry: float, lev: int, max_lev: int) -> float:
    """isolated short liquidation price (maintenance margin = half of initial margin at max leverage)"""
    mmr = 1 / (2 * max_lev)
    return entry * (1 + 1 / lev - mmr)


def hedge_stop_px(entry: float, lev: int, max_lev: int, frac: float) -> float:
    return entry + (short_liq_px(entry, lev, max_lev) - entry) * frac


def slot_notional(cfg: AppCfg, equity: float) -> float:
    """notional of each leg for one slot: slot = spot cost + perp margin = n + n/lev"""
    c = cfg.capital
    slot = equity / c.max_positions
    return slot / (1 + 1 / c.leverage)


@dataclass
class Candidate:
    pair: Pair
    exp_rate: float
    a24: float | None
    a72: float | None
    reasons: list[str] = field(default_factory=list)
    cost_pct: float | None = None
    breakeven_h: float | None = None

    @property
    def exp_apr(self) -> float:
        return apr(self.exp_rate)

    @property
    def ok(self) -> bool:
        return not self.reasons


def screen(cfg: AppCfg, p: Pair, history: list | None, now_ms: int, notional: float) -> Candidate:
    """Everything that can be checked without the order books."""
    e = cfg.entry
    h = history or []
    c = Candidate(p, expected_rate(h, p.funding_hr, now_ms) if history is not None else p.funding_hr * 0.5,
                  avg_rate(h, 24, now_ms), avg_rate(h, 72, now_ms))
    if history is None:
        c.reasons.append("no history yet")
    if c.exp_apr < e.min_apr:
        c.reasons.append(f"apr {c.exp_apr:.1f}<{e.min_apr:g}")
    if p.now_apr < e.min_now_apr:
        c.reasons.append(f"now {p.now_apr:.1f}%")
    if p.spot_vol_usd < e.min_spot_volume_usd:
        c.reasons.append("thin spot")
    if p.oi_usd < e.min_open_interest_usd:
        c.reasons.append("low OI")
    if notional < cfg.capital.min_leg_usd:
        c.reasons.append("size<min")
    if notional > p.spot_vol_usd * cfg.capital.max_pct_spot_volume / 100:
        c.reasons.append("too big vs volume")
    return c


def price_in(cfg: AppCfg, c: Candidate, spot_spread: float, perp_spread: float) -> Candidate:
    """Add the book-dependent checks: spreads and how long fees take to earn back."""
    e = cfg.entry
    if max(spot_spread, perp_spread) > e.max_spread_pct:
        c.reasons.append(f"spread {max(spot_spread, perp_spread):.2f}%")
    c.cost_pct = round_trip_cost_pct(cfg, spot_spread, perp_spread)
    c.breakeven_h = breakeven_hours(c.cost_pct, c.exp_rate)
    if c.breakeven_h > e.max_breakeven_h:
        c.reasons.append(f"breakeven {c.breakeven_h:.0f}h")
    return c


def exit_reason(cfg: AppCfg, held_h: float, recent_rate: float | None, mark: float,
                liq_px: float, stop_px: float) -> str | None:
    """Safety exits first (any time), then the funding exit after the minimum hold."""
    x = cfg.exit
    if mark >= stop_px:
        return "hedge stop"
    if (liq_px - mark) / mark * 100 < x.min_liq_dist_pct:
        return "near liquidation"
    if held_h >= x.min_hold_h and recent_rate is not None and apr(recent_rate) < x.exit_apr:
        return f"funding faded ({apr(recent_rate):.1f}% APR)"
    return None


def should_rotate(cfg: AppCfg, held_exp_rate: float, held_h: float, best: Candidate) -> bool:
    """Swap the weakest position for a clearly better one once it has served its minimum hold
    and the extra funding pays back the switch within the breakeven limit. Both pairs get exited
    some day anyway, so the extra cost of switching now is about one round trip."""
    if held_h < cfg.exit.min_hold_h or not best.ok or best.cost_pct is None:
        return False
    gain = best.exp_rate - held_exp_rate
    if apr(gain) < cfg.exit.rotate_margin_apr:
        return False
    return breakeven_hours(best.cost_pct, gain) <= cfg.entry.max_breakeven_h
