"""Per-coin market state fed by the websocket (or the demo simulator)."""
from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass, field

from .liqmath import book_depth_usd


@dataclass
class Candle:
    t: int          # open time, ms
    o: float
    h: float
    l: float
    c: float
    v: float


@dataclass
class CoinMarket:
    coin: str
    mark: float = 0.0
    mid: float = 0.0
    sz_decimals: int = 2
    max_leverage: int = 20
    bids: list[tuple[float, float]] = field(default_factory=list)
    asks: list[tuple[float, float]] = field(default_factory=list)
    depth_usd: float = 0.0
    candles: deque = field(default_factory=lambda: deque(maxlen=240))
    prices: deque = field(default_factory=lambda: deque(maxlen=3600))   # (ts, px)
    heat: deque = field(default_factory=lambda: deque(maxlen=120))       # (ts, mark, [bucket $])
    updated: float = 0.0

    @property
    def px(self) -> float:
        return self.mark or self.mid

    def set_mark(self, px: float, ts: float | None = None) -> None:
        if px <= 0:
            return
        self.mark = px
        ts = ts or time.time()
        self.updated = ts
        if not self.prices or ts - self.prices[-1][0] >= 1:
            self.prices.append((ts, px))

    def set_book(self, bids, asks, depth_range_pct: float) -> None:
        self.bids, self.asks = bids, asks
        if bids and asks:
            self.mid = (bids[0][0] + asks[0][0]) / 2
        self.depth_usd = book_depth_usd(bids + asks, self.mid or self.mark, depth_range_pct)

    def on_candle(self, c: Candle) -> None:
        if self.candles and self.candles[-1].t == c.t:
            self.candles[-1] = c
        elif not self.candles or c.t > self.candles[-1].t:
            self.candles.append(c)

    def change_pct(self, sec: int) -> float:
        if not self.prices:
            return 0.0
        now_ts, now_px = self.prices[-1]
        for ts, px in self.prices:
            if ts >= now_ts - sec:
                return (now_px - px) / px * 100 if px else 0.0
        return 0.0


class Markets(dict):
    """coin -> CoinMarket"""

    def get_or_add(self, coin: str) -> CoinMarket:
        if coin not in self:
            self[coin] = CoinMarket(coin)
        return self[coin]
