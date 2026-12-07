"""Betfair price ladder. Prices only move in these steps ("ticks")."""
from __future__ import annotations

from bisect import bisect_left

_BANDS = [(1.01, 2, 0.01), (2, 3, 0.02), (3, 4, 0.05), (4, 6, 0.1), (6, 10, 0.2), (10, 20, 0.5),
          (20, 30, 1), (30, 50, 2), (50, 100, 5), (100, 1000, 10)]


def _build() -> list[float]:
    out: list[float] = []
    for lo, hi, step in _BANDS:
        n = round((hi - lo) / step)
        for i in range(n):
            p = round(lo + i * step, 2)
            if not out or p > out[-1]:
                out.append(p)
    out.append(1000.0)
    return out


PRICES = _build()


def idx(price: float) -> int:
    """Index of the ladder price nearest to `price`."""
    i = bisect_left(PRICES, price - 1e-9)
    if i >= len(PRICES):
        return len(PRICES) - 1
    if i > 0 and abs(PRICES[i - 1] - price) < abs(PRICES[i] - price):
        return i - 1
    return i


def add(price: float, n: int) -> float:
    """Move `n` ticks from `price` (negative = shorter price)."""
    return PRICES[max(0, min(len(PRICES) - 1, idx(price) + n))]


def between(a: float, b: float) -> int:
    """Ticks from a to b (positive when b is the longer price)."""
    return idx(b) - idx(a)


def valid(price: float) -> bool:
    return abs(PRICES[idx(price)] - price) < 1e-9
