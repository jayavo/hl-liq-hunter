"""Small async Hyperliquid /info client with a weight-based rate limiter."""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

import aiohttp

log = logging.getLogger("fundbot.api")
LIGHT = {"l2Book", "allMids", "clearinghouseState", "spotClearinghouseState", "orderStatus"}


class Limiter:
    def __init__(self, per_min: int = 600):
        self.cap, self.tokens, self.rate, self.ts = per_min, float(per_min), per_min / 60, time.monotonic()
        self.lock = asyncio.Lock()

    async def take(self, w: int) -> None:
        async with self.lock:
            while True:
                now = time.monotonic()
                self.tokens = min(self.cap, self.tokens + (now - self.ts) * self.rate)
                self.ts = now
                if self.tokens >= w:
                    self.tokens -= w
                    return
                await asyncio.sleep((w - self.tokens) / self.rate)


class Info:
    def __init__(self, api_url: str):
        self.url = api_url.rstrip("/") + "/info"
        self.lim = Limiter()
        self.s: aiohttp.ClientSession | None = None
        self.calls = self.errors = 0
        self.last_error = ""

    async def close(self):
        if self.s and not self.s.closed:
            await self.s.close()

    async def post(self, body: dict, tries: int = 3) -> Any:
        w = 2 if body["type"] in LIGHT else 20
        for i in range(tries):
            await self.lim.take(w)
            try:
                if self.s is None or self.s.closed:
                    self.s = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15))
                async with self.s.post(self.url, json=body) as r:
                    self.calls += 1
                    if r.status == 429:
                        await asyncio.sleep(5 * (i + 1))
                        continue
                    r.raise_for_status()
                    return await r.json()
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                self.errors += 1
                self.last_error = f"{body['type']}: {e}"
                log.warning("info %s failed (%s), retry %d", body["type"], e, i + 1)
                await asyncio.sleep(1.5 * (i + 1))
        raise RuntimeError(f"info {body['type']} failed after {tries} tries")

    async def perps(self) -> tuple[dict, list]:
        m, c = await self.post({"type": "metaAndAssetCtxs"})
        return m, c

    async def spots(self) -> tuple[dict, list]:
        m, c = await self.post({"type": "spotMetaAndAssetCtxs"})
        return m, c

    async def funding_history(self, coin: str, start_ms: int) -> list[tuple[int, float]]:
        rows = await self.post({"type": "fundingHistory", "coin": coin, "startTime": start_ms})
        return [(int(r["time"]), float(r["fundingRate"])) for r in rows]

    async def book(self, coin: str) -> dict:
        return await self.post({"type": "l2Book", "coin": coin})
