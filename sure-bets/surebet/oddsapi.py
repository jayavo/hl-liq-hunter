"""The Odds API v4 client with a credit budget.

Every /odds call costs (markets x regions) credits; /sports is free. The free plan has 500 credits a
month, so the pacer spreads the remaining credits evenly until the monthly reset instead of burning
them in the first hour.
"""
from __future__ import annotations

import calendar
import time
from datetime import datetime, timezone

import aiohttp

BASE = "https://api.the-odds-api.com/v4"


class ApiError(Exception):
    pass


class OddsApi:
    def __init__(self, session: aiohttp.ClientSession, key: str):
        self.s = session
        self.key = key
        self.remaining: int | None = None
        self.used: int | None = None
        self.last_cost = 0

    async def _get(self, path: str, **params):
        if not self.key:
            raise ApiError("no ODDS_API_KEY set (run: betkey YOUR_KEY)")
        params["apiKey"] = self.key
        async with self.s.get(BASE + path, params=params, timeout=aiohttp.ClientTimeout(total=30)) as r:
            h = r.headers
            if h.get("x-requests-remaining") is not None:
                self.remaining = int(float(h["x-requests-remaining"]))
                self.used = int(float(h.get("x-requests-used", 0)))
                self.last_cost = int(float(h.get("x-requests-last", 0)))
            body = await r.json(content_type=None)
            if r.status != 200:
                msg = body.get("message") if isinstance(body, dict) else body
                raise ApiError(f"HTTP {r.status}: {msg}")
            return body

    async def sports(self) -> list[dict]:
        return await self._get("/sports")

    async def odds(self, sport: str, regions: list[str], markets: list[str]) -> list[dict]:
        return await self._get(f"/sports/{sport}/odds", regions=",".join(regions), markets=",".join(markets),
                               oddsFormat="decimal", dateFormat="iso")


def next_reset(now: float, day: int) -> float:
    d = datetime.fromtimestamp(now, timezone.utc)
    y, m = d.year, d.month
    cand = datetime(y, m, min(day, calendar.monthrange(y, m)[1]), tzinfo=timezone.utc)
    if cand.timestamp() <= now:
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
        cand = datetime(y, m, min(day, calendar.monthrange(y, m)[1]), tzinfo=timezone.utc)
    return cand.timestamp()


def pace_interval(remaining: int | None, cost: int, now: float, reset_day: int, reserve: int,
                  lo: float, hi: float) -> float:
    """Seconds to wait before the next paid call so the credits last until the reset."""
    if remaining is None:
        return lo
    calls_left = (remaining - reserve) // max(1, cost)
    left_s = next_reset(now, reset_day) - now
    if calls_left <= 0:
        return max(lo, min(left_s + 60, 31 * 86400))   # out of credits: sleep until reset
    return max(lo, min(hi, left_s / calls_left))


def now() -> float:
    return time.time()
