"""Synthetic markets so the dashboard can be seen working with no network."""
from __future__ import annotations

import random
import time

from .matcher import Mkt

EVENTS = [
    ("Will the Fed cut rates in December 2026?", "Fed decision in Dec 2026: cut rates"),
    ("Will Bitcoin be above $150,000 on December 31, 2026?", "Bitcoin price on Dec 31, 2026 above $150,000"),
    ("Will Gavin Newsom win the 2028 Democratic presidential nomination?", "2028 Democratic presidential nominee Gavin Newsom"),
    ("Will the Chiefs win Super Bowl LXI?", "Super Bowl LXI champion Kansas City Chiefs"),
    ("Will US CPI inflation exceed 3% in November 2026?", "CPI inflation in November 2026 above 3%"),
    ("Will Arsenal win the 2026-27 Premier League?", "Premier League 2026-27 winner Arsenal"),
    ("Will Ethereum reach $8,000 in 2026?", "Ethereum price high in 2026 above $8,000"),
    ("Will a government shutdown begin before January 31, 2027?", "Government shutdown before Jan 31, 2027"),
    ("Will the US unemployment rate be above 4.5% in December 2026?", "Unemployment rate in December 2026 above 4.5%"),
    ("Will OpenAI release GPT-6 in 2026?", "OpenAI releases GPT-6 in 2026"),
    ("Will Taylor Swift announce a new album before March 2027?", "Taylor Swift new album announced before Mar 2027"),
    ("Will the S&P 500 close above 7,500 on December 31, 2026?", "S&P 500 close on Dec 31, 2026 above 7,500"),
]


class FakeFeeds:
    errors = 0
    last_error = ""

    def __init__(self, seed: int = 7):
        self.r = random.Random(seed)
        now = time.time()
        self.fair = {}
        self.poly, self.kalshi = [], []
        for i, (pq, kq) in enumerate(EVENTS):
            close = now + self.r.uniform(5, 200) * 86400
            fair = self.r.uniform(0.08, 0.9)
            self.fair[i] = fair
            self.poly.append(Mkt("poly", f"demo-poly-{i}", pq, close, url=f"https://polymarket.com/event/demo-{i}",
                                 yes_token=f"tok{i}", no_token=f"tokn{i}"))
            self.kalshi.append(Mkt("kalshi", f"KXDEMO-{i}", kq, close + self.r.uniform(-1, 1) * 86400,
                                   url=f"https://kalshi.com/markets/kxdemo{i}"))

    def _quote(self, i: int, venue: str):
        f = self.fair[i] = min(0.97, max(0.03, self.fair[i] + self.r.gauss(0, 0.004)))
        skew = self.r.gauss(0, 0.025) + (0.04 if self.r.random() < 0.08 else 0) * self.r.choice([-1, 1])
        mid = min(0.97, max(0.03, f + (skew if venue == "poly" else -skew / 2)))
        half = self.r.choice([0.005, 0.01, 0.015])
        return round(mid + half, 2), round(mid - half, 2)

    async def kalshi_markets(self):
        for i, m in enumerate(self.kalshi):
            a, b = self._quote(i, "kalshi")
            m.yes_ask, m.yes_bid, m.no_ask = a, b, round(1 - b, 2)
        return list(self.kalshi)

    async def poly_markets(self):
        for i, m in enumerate(self.poly):
            a, b = self._quote(i, "poly")
            m.yes_ask, m.yes_bid, m.no_ask = a, b, round(1 - b, 2)
        return list(self.poly)

    def _ladder(self, best: float, step: float):
        return [(round(best + step * n, 2), float(self.r.choice([20, 50, 120, 300]))) for n in range(5)
                if 0 < best + step * n < 1]

    async def kalshi_book(self, ticker: str):
        i = int(ticker.split("-")[1])
        a, b = self._quote(i, "kalshi")
        return self._ladder(a, 0.01), self._ladder(round(1 - b, 2), 0.01)

    async def poly_book(self, token: str):
        i = int(token[3:])
        a, b = self._quote(i, "poly")
        return self._ladder(a, 0.01), self._ladder(round(1 - b, 2), 0.01)
