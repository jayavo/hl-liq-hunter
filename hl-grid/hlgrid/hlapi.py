"""Thin async Hyperliquid client: rate-limited /info calls and a self-healing websocket (shared design with liqhunter)."""
from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, Awaitable, Callable

import aiohttp
import websockets

log = logging.getLogger("hlgrid.api")

# Request weights from Hyperliquid docs (rate limits page). Most info requests are 20;
# a few light ones are 2. Unknown types default to 20 to stay safe.
LIGHT_INFO = {"clearinghouseState", "allMids", "l2Book", "orderStatus", "spotClearinghouseState", "exchangeStatus"}


class WeightLimiter:
    """Token bucket over a 60s window so we never exceed our share of the IP budget."""

    def __init__(self, per_min: int):
        self.capacity = per_min
        self.tokens = float(per_min)
        self.rate = per_min / 60.0
        self.ts = time.monotonic()
        self._lock = asyncio.Lock()

    async def acquire(self, weight: int) -> None:
        async with self._lock:
            while True:
                now = time.monotonic()
                self.tokens = min(self.capacity, self.tokens + (now - self.ts) * self.rate)
                self.ts = now
                if self.tokens >= weight:
                    self.tokens -= weight
                    return
                await asyncio.sleep((weight - self.tokens) / self.rate)


class InfoClient:
    def __init__(self, api_url: str, weight_per_min: int):
        self.url = api_url.rstrip("/") + "/info"
        self.limiter = WeightLimiter(weight_per_min)
        self._session: aiohttp.ClientSession | None = None
        self.calls = 0
        self.errors = 0

    async def _sess(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15))
        return self._session

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()

    async def post(self, body: dict, retries: int = 3) -> Any:
        weight = 2 if body.get("type") in LIGHT_INFO else 20
        for attempt in range(retries):
            await self.limiter.acquire(weight)
            try:
                s = await self._sess()
                async with s.post(self.url, json=body) as r:
                    self.calls += 1
                    if r.status == 429:
                        log.warning("429 from /info, backing off")
                        await asyncio.sleep(5 * (attempt + 1))
                        continue
                    r.raise_for_status()
                    return await r.json()
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                self.errors += 1
                log.warning("info %s failed (%s), retry %d", body.get("type"), e, attempt + 1)
                await asyncio.sleep(1.5 * (attempt + 1))
        raise RuntimeError(f"info {body.get('type')} failed after {retries} tries")

    async def meta_and_ctxs(self) -> tuple[dict, list]:
        meta, ctxs = await self.post({"type": "metaAndAssetCtxs"})
        return meta, ctxs

    async def clearinghouse(self, user: str) -> dict:
        return await self.post({"type": "clearinghouseState", "user": user})

    async def candles(self, coin: str, interval: str, start_ms: int, end_ms: int) -> list[dict]:
        return await self.post({"type": "candleSnapshot",
                                "req": {"coin": coin, "interval": interval, "startTime": start_ms, "endTime": end_ms}})

    async def l2book(self, coin: str) -> dict:
        return await self.post({"type": "l2Book", "coin": coin})

    async def candles_1m(self, coin: str, minutes: int) -> list[dict]:
        """Up to the last `minutes` 1m candles (HL returns at most 5000 per call)."""
        end = int(time.time() * 1000)
        out: dict[int, dict] = {}
        start = end - minutes * 60_000
        while start < end:
            chunk = await self.candles(coin, "1m", start, min(end, start + 5000 * 60_000))
            if not chunk:
                break
            for c in chunk:
                out[int(c["t"])] = c
            nxt = int(chunk[-1]["t"]) + 60_000
            if nxt <= start:
                break
            start = nxt
        return [out[k] for k in sorted(out)]


Handler = Callable[[str, Any], Awaitable[None] | None]


class WsFeed:
    """One websocket, many subscriptions, reconnects forever with backoff and re-subscribes."""

    def __init__(self, ws_url: str, subscriptions: list[dict], handler: Handler):
        self.url = ws_url
        self.subs = subscriptions
        self.handler = handler
        self.connected = False
        self.reconnects = 0
        self.last_msg = 0.0
        self._stop = asyncio.Event()

    def stop(self) -> None:
        self._stop.set()

    async def run(self) -> None:
        backoff = 1.0
        while not self._stop.is_set():
            try:
                async with websockets.connect(self.url, ping_interval=None, max_size=2**23,
                                              open_timeout=15) as ws:
                    for s in self.subs:
                        await ws.send(json.dumps({"method": "subscribe", "subscription": s}))
                    self.connected = True
                    backoff = 1.0
                    log.info("websocket connected, %d subscriptions", len(self.subs))
                    pinger = asyncio.create_task(self._ping(ws))
                    try:
                        async for raw in ws:
                            self.last_msg = time.time()
                            msg = json.loads(raw)
                            ch = msg.get("channel")
                            if ch in (None, "pong", "subscriptionResponse"):
                                continue
                            res = self.handler(ch, msg.get("data"))
                            if asyncio.iscoroutine(res):
                                await res
                    finally:
                        pinger.cancel()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 - keep the feed alive no matter what
                log.warning("websocket dropped: %s", e)
            self.connected = False
            if self._stop.is_set():
                break
            self.reconnects += 1
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 30)

    async def _ping(self, ws) -> None:
        while True:
            await asyncio.sleep(20)
            await ws.send(json.dumps({"method": "ping"}))
            # watchdog: no data for 90s means a dead socket
            if self.last_msg and time.time() - self.last_msg > 90:
                log.warning("websocket silent for 90s, forcing reconnect")
                await ws.close()
                return
