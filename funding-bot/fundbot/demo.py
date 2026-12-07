"""Made-up Hyperliquid data for `fundbot run --demo` and the tests. No network."""
from __future__ import annotations

import math
import random
import time

COINS = [  # perp, spot token, price, typical funding APR %, spot 24h volume
    ("BTC", "UBTC", 91000.0, 11, 40e6), ("ETH", "UETH", 3100.0, 13, 20e6), ("SOL", "USOL", 140.0, 18, 6e6),
    ("HYPE", "HYPE", 32.0, 26, 60e6), ("FARTCOIN", "UFART", 0.45, 45, 1.5e6), ("PUMP", "UPUMP", 0.004, 60, 0.9e6),
    ("XRP", None, 2.1, 9, 0), ("DOGE", None, 0.15, 12, 0), ("PURR", "PURR", 0.12, 4, 0.4e6),
]
HOUR_MS = 3_600_000


def _rate(coin: str, base_apr: float, hour: int) -> float:
    """deterministic hourly funding: a slow wave around the coin's typical level plus noise"""
    rnd = random.Random(f"{coin}:{hour}")
    wave = math.sin(hour / 17 + len(coin)) * 0.6
    a = base_apr * (1 + wave) + rnd.gauss(0, base_apr * 0.25)
    return a / 100 / (24 * 365)


class FakeInfo:
    def __init__(self, seed: int = 7):
        self.rnd = random.Random(seed)
        self.px = {c[0]: c[2] for c in COINS}
        self.calls = self.errors = 0

    def _step(self):
        for c in self.px:
            self.px[c] *= math.exp(self.rnd.gauss(0, 0.0015))

    async def perps(self):
        self.calls += 1
        self._step()
        hour = int(time.time() * 1000) // HOUR_MS
        uni, ctx = [], []
        for coin, _, _, a, _ in COINS:
            p = self.px[coin]
            uni.append({"name": coin, "szDecimals": 5 if p > 1000 else 2 if p > 1 else 0, "maxLeverage": 40 if coin == "BTC" else 10})
            ctx.append({"funding": str(_rate(coin, a, hour)), "markPx": str(p * 1.0003), "oraclePx": str(p),
                        "openInterest": str(5e7 / p), "dayNtlVlm": "90000000"})
        return {"universe": uni}, ctx

    async def spots(self):
        self.calls += 1
        tokens = [{"name": "USDC", "index": 0, "szDecimals": 8}]
        uni, ctx = [], []
        for i, (coin, tok, _, _, vol) in enumerate(COINS):
            if not tok:
                continue
            p = self.px[coin]
            tokens.append({"name": tok, "index": i + 1, "szDecimals": 5 if p > 1000 else 2 if p > 1 else 0})
            name = "PURR/USDC" if tok == "PURR" else f"@{100 + i}"
            uni.append({"name": name, "tokens": [i + 1, 0], "index": 100 + i})
            ctx.append({"coin": name, "midPx": str(p), "markPx": str(p), "dayNtlVlm": str(vol)})
        return {"tokens": tokens, "universe": uni}, ctx

    async def funding_history(self, coin: str, start_ms: int):
        self.calls += 1
        a = next(c[3] for c in COINS if c[0] == coin)
        now = int(time.time() * 1000)
        h0, h1 = start_ms // HOUR_MS + (1 if start_ms % HOUR_MS else 0), now // HOUR_MS
        return [(h * HOUR_MS + 50, _rate(coin, a, h)) for h in range(h0, h1 + 1) if h * HOUR_MS + 50 >= start_ms]

    async def book(self, name: str):
        self.calls += 1
        spot = {("PURR/USDC" if c[1] == "PURR" else f"@{100 + i}"): c[0] for i, c in enumerate(COINS) if c[1]}
        coin = name if name in self.px else spot[name]
        p = self.px[coin]
        half = p * (0.0002 if name in self.px else 0.0005)
        lv = lambda sgn: [{"px": str(p + sgn * (half + k * p * 0.0002)), "sz": str(20000 / p), "n": 1} for k in range(10)]
        return {"levels": [lv(-1), lv(1)]}

    async def close(self):
        pass
