"""Synthetic market for `--demo`: lets you watch the whole desk work with no network access.

Each coin random-walks. Leveraged positions are opened around price, which builds liquidation
bands. Every so often a flush (or squeeze) drives price through a band, liquidations fire as the
mark crosses their liq prices, the cascade burns out, and price mean-reverts. Nothing here touches
Hyperliquid; it only drives the same engine code paths as the live feed.
"""
from __future__ import annotations

import asyncio
import random
import time

from . import liqmath as lm
from .market import Candle
from .tracker import TrackedPos

BASE = {"BTC": 97000, "ETH": 3600, "SOL": 240, "HYPE": 38, "XRP": 2.3, "DOGE": 0.38, "SUI": 4.4, "FARTCOIN": 1.2}


class DemoMarket:
    def __init__(self, engine, seed: int | None = None):
        self.e = engine
        self.rng = random.Random(seed)
        self.px = {c: BASE.get(c, 10.0) * self.rng.uniform(0.95, 1.05) for c in engine.cfg.scanner.coins}
        self.anchor = dict(self.px)
        self.shock: dict[str, tuple[float, float]] = {}   # coin -> (target px, ends at)
        self.n = 0
        for c in self.px:
            self.e.markets[c].sz_decimals = 5 if self.px[c] > 1000 else (2 if self.px[c] > 1 else 0)
            self._seed_positions(c, 120)
            self._backfill_candles(c)

    def _new_pos(self, c: str, now: float) -> TrackedPos:
        r = self.rng
        px = self.px[c]
        side = r.choice(("long", "short"))
        # leverage clusters create bands: lots of 10x, 20x and 25x
        lev = r.choice((3, 5, 10, 10, 10, 20, 20, 25, 25, 40))
        entry = px * (1 + r.gauss(0, 0.004))
        liq = lm.liq_price(entry, lev, side, 0.005)
        usd = r.paretovariate(1.6) * 120_000
        self.n += 1
        return TrackedPos(f"0xdemo{self.n:036x}", c, side, usd / entry, entry, liq, usd, lev, now)

    def _seed_positions(self, c: str, k: int) -> None:
        now = time.time()
        for _ in range(k):
            self.e.tracker.insert(self._new_pos(c, now))

    def _backfill_candles(self, c: str) -> None:
        px = self.px[c]
        t0 = (int(time.time()) // 60 - 90) * 60_000
        for i in range(90):
            o = px
            px *= 1 + self.rng.gauss(0, 0.0015)
            hi, lo = max(o, px) * (1 + abs(self.rng.gauss(0, 0.0008))), min(o, px) * (1 - abs(self.rng.gauss(0, 0.0008)))
            self.e.markets[c].on_candle(Candle(t0 + i * 60_000, o, hi, lo, px, self.rng.uniform(10, 100)))
        self.px[c] = px
        self.anchor[c] = px

    def _book(self, c: str, move: float = 0.0) -> None:
        px = self.px[c]
        step = px * 0.0004
        depth = self.rng.uniform(3e6, 9e6) / 24
        tilt = 0.4 if move > 0 else (-0.4 if move < 0 else 0.0)
        bids = [(px - step * (i + 1), depth / px * self.rng.uniform(0.5, 1.5) * (1 + tilt)) for i in range(12)]
        asks = [(px + step * (i + 1), depth / px * self.rng.uniform(0.5, 1.5) * (1 - tilt)) for i in range(12)]
        self.e.markets[c].set_book(bids, asks, 2.0)

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            now = time.time()
            for c in list(self.px):
                r = self.rng
                p = self.px[c]
                if c in self.shock:
                    tgt, end = self.shock[c]
                    if now >= end:
                        del self.shock[c]
                        # exhausted flush: price drifts back part of the way (the fade's edge)
                        self.anchor[c] = p + (self.anchor[c] - p) * 0.6
                    else:
                        p += (tgt - p) * 0.18
                elif r.random() < 0.004:
                    # pick the biggest band and drive price through it
                    board = self.e.strategy.board(c, p, self.e.markets[c].depth_usd or 5e6, self.e.tracker.liqs(c))
                    if board:
                        b = max(board, key=lambda x: x["band"].usd)["band"]
                        tgt = b.lo * 0.997 if b.side == "long" else b.hi * 1.003
                        self.shock[c] = (tgt, now + r.uniform(12, 25))
                else:
                    p *= 1 + r.gauss(0, 0.0006) + (self.anchor[c] - p) / p * 0.003
                prev = self.px[c]
                self.px[c] = p
                self.e.on_mark(c, p, now)
                self._book(c, p - prev)
                if self.e.scalper:
                    bias = 0.5 + (0.3 if p > prev else -0.3)
                    m = self.e.markets[c]
                    for _ in range(r.randint(1, 6)):
                        buy = r.random() < bias
                        tpx = (m.asks[0][0] if buy else m.bids[0][0]) * (1 + r.gauss(0, 0.0004))
                        self.e.scalper.on_trade(c, buy, tpx, r.uniform(2000, 15000) / p, now)
                m = self.e.markets[c]
                t = int(now // 60) * 60_000
                last = m.candles[-1] if m.candles else None
                if last and last.t == t:
                    m.on_candle(Candle(t, last.o, max(last.h, p), min(last.l, p), p, last.v + r.uniform(0, 3)))
                else:
                    m.on_candle(Candle(t, p, p, p, p, 0))
                if r.random() < 0.15:
                    self.e.tracker.insert(self._new_pos(c, now))
            await asyncio.sleep(0.5)
