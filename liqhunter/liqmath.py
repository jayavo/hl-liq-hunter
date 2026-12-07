"""The desk's mathematics. Pure functions, no I/O, fully unit tested."""
from __future__ import annotations

import math
from dataclasses import dataclass


def liq_price(entry: float, lev: float, side: str, mmr: float = 0.005) -> float:
    """Isolated liquidation price.

    long  = entry * (1 - 1/lev + mmr)
    short = entry * (1 + 1/lev - mmr)
    """
    if lev <= 0:
        raise ValueError("leverage must be > 0")
    if side == "long":
        return entry * (1 - 1 / lev + mmr)
    if side == "short":
        return entry * (1 + 1 / lev - mmr)
    raise ValueError("side must be 'long' or 'short'")


def leverage_stack(entry: float, mmr: float = 0.005,
                   levs: tuple[int, ...] = (2, 3, 5, 10, 20, 25, 40, 50)) -> list[tuple[int, float, float]]:
    """[(lev, long_liq, short_liq), ...] for an entry at `entry`."""
    return [(l, liq_price(entry, l, "long", mmr), liq_price(entry, l, "short", mmr)) for l in levs]


def pull(cluster_usd: float, distance_pct: float, depth_usd: float) -> float:
    """Pull = cluster $M / (distance % * book depth $M).

    Big cluster, close to price, thin book => strong pull.
    """
    if distance_pct <= 0 or depth_usd <= 0:
        return 0.0
    return (cluster_usd / 1e6) / (distance_pct * (depth_usd / 1e6))


def burn(liquidated_usd: float, cluster_usd: float) -> float:
    """Burn = liquidated $ / cluster $ (share of the cluster already flushed)."""
    if cluster_usd <= 0:
        return 0.0
    return liquidated_usd / cluster_usd


def gate(burn_v: float, rate: float, peak_rate: float, min_burn: float = 0.80,
         cool_ratio: float = 0.25) -> tuple[bool, str]:
    """Enter only when burn >= min_burn AND rate <= cool_ratio * peak."""
    if burn_v < min_burn:
        return False, f"burn {burn_v:.2f} < {min_burn:.2f}"
    if peak_rate <= 0:
        return False, "no peak yet"
    if rate > cool_ratio * peak_rate:
        return False, f"rate {rate / peak_rate:.0%} of peak > {cool_ratio:.0%}"
    return True, f"burn {burn_v:.2f}, rate {rate / peak_rate:.0%} of peak"


def size_tier(burn_v: float, cluster_usd: float, burn_split: float = 0.85,
              high_cluster_usd: float = 20e6, low: float = 0.5, mid: float = 1.0, high: float = 1.5) -> float:
    """tier 0.5 under burn 0.85, 1 above, 1.5 above on $20M+ clusters."""
    if burn_v < burn_split:
        return low
    if cluster_usd >= high_cluster_usd:
        return high
    return mid


def position_size(equity: float, risk_pct: float, tier: float) -> float:
    """Size = equity * risk% * tier (in USD)."""
    return max(0.0, equity) * risk_pct / 100.0 * tier


# ---------- order rounding (Hyperliquid tick/lot rules) ----------

def round_size(sz: float, sz_decimals: int) -> float:
    q = 10 ** sz_decimals
    return math.floor(abs(sz) * q) / q


def round_price(px: float, sz_decimals: int, is_perp: bool = True) -> float:
    """Max 5 significant figures and at most (6 - szDecimals) decimals for perps."""
    if px <= 0:
        return 0.0
    max_dec = (6 if is_perp else 8) - sz_decimals
    if px >= 100_000:
        return float(round(px))
    sig = float(f"{px:.5g}")
    return round(sig, max(0, max_dec))


# ---------- liquidation bands ----------

@dataclass
class Band:
    side: str            # "long" = longs get liquidated below mark; "short" = above
    lo: float
    hi: float
    usd: float
    n_positions: int

    @property
    def mid(self) -> float:
        return (self.lo + self.hi) / 2

    def distance_pct(self, mark: float) -> float:
        return abs(self.mid - mark) / mark * 100 if mark else 0.0


def densest_band(liqs: list[tuple[float, float]], mark: float, side: str,
                 band_pct: float, max_distance_pct: float) -> Band | None:
    """Find the band of width band_pct (relative to mark) holding the most liquidation $.

    liqs: [(liq_px, notional_usd)]. For side='long' only liq prices below mark count,
    for 'short' only above. Sliding window over sorted prices, O(n log n).
    """
    if mark <= 0:
        return None
    lo_lim = mark * (1 - max_distance_pct / 100)
    hi_lim = mark * (1 + max_distance_pct / 100)
    if side == "long":
        pts = sorted((p, u) for p, u in liqs if lo_lim <= p < mark)
    else:
        pts = sorted((p, u) for p, u in liqs if mark < p <= hi_lim)
    if not pts:
        return None
    width = mark * band_pct / 100
    best: Band | None = None
    j = 0
    run = 0.0
    for i, (p, u) in enumerate(pts):
        run += u
        while pts[j][0] < p - width:
            run -= pts[j][1]
            j += 1
        if best is None or run > best.usd:
            best = Band(side, pts[j][0], p, run, i - j + 1)
    return best


def bucketize(liqs: list[tuple[float, float]], mark: float, range_pct: float, n_buckets: int) -> list[float]:
    """Liquidation $ per price bucket over [mark*(1-r), mark*(1+r)], low to high. For the heatmap."""
    out = [0.0] * n_buckets
    if mark <= 0 or n_buckets <= 0:
        return out
    lo = mark * (1 - range_pct / 100)
    hi = mark * (1 + range_pct / 100)
    step = (hi - lo) / n_buckets
    for p, u in liqs:
        if lo <= p < hi:
            out[int((p - lo) / step)] += u
    return out


def book_depth_usd(levels: list[tuple[float, float]], mid: float, range_pct: float) -> float:
    """Sum of px*sz for book levels within +-range_pct of mid."""
    if mid <= 0:
        return 0.0
    lo = mid * (1 - range_pct / 100)
    hi = mid * (1 + range_pct / 100)
    return sum(p * s for p, s in levels if lo <= p <= hi)
