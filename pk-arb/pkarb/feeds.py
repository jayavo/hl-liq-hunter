"""Public, read-only market data from Kalshi and Polymarket. No keys, no orders."""
from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import datetime

import aiohttp

from .arb import Level, complement
from .matcher import Mkt

log = logging.getLogger("pkarb.feeds")

KALSHI = "https://api.elections.kalshi.com/trade-api/v2"
GAMMA = "https://gamma-api.polymarket.com"
CLOB = "https://clob.polymarket.com"
UA = {"User-Agent": "pkarb/0.1 (paper scanner)"}


def _ts(s) -> float:
    if not s:
        return 0.0
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def _f(v, default=0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _dollars(m: dict, name: str) -> float:
    """Kalshi prices: new `<name>_dollars` strings, else legacy integer cents."""
    if m.get(f"{name}_dollars") not in (None, ""):
        return _f(m[f"{name}_dollars"])
    v = m.get(name)
    return _f(v) / 100 if v not in (None, "") else 0.0


def _jlist(v) -> list:
    if isinstance(v, list):
        return v
    try:
        return json.loads(v or "[]")
    except (TypeError, ValueError):
        return []


class Feeds:
    def __init__(self, session: aiohttp.ClientSession, max_days: int = 400):
        self.s = session
        self.max_days = max_days
        self.sem = asyncio.Semaphore(6)
        self.errors = 0
        self.last_error = ""
        self.poly_raw = 0

    async def _get(self, url: str, params: dict | None = None, tries: int = 3):
        for n in range(tries):
            try:
                async with self.sem, self.s.get(url, params=params, headers=UA,
                                                timeout=aiohttp.ClientTimeout(total=20)) as r:
                    if r.status == 429:
                        await asyncio.sleep(2 + 3 * n)
                        continue
                    r.raise_for_status()
                    return await r.json(content_type=None)
            except Exception as e:  # noqa: BLE001
                self.errors += 1
                self.last_error = f"{url.split('/')[2]}: {type(e).__name__} {e}"[:160]
                if n == tries - 1:
                    raise
                await asyncio.sleep(1 + 2 * n)

    # ------------------------------------------------------------------ catalogs
    async def kalshi_markets(self, max_pages: int = 60) -> list[Mkt]:
        out: list[Mkt] = []
        cursor = ""
        horizon = time.time() + self.max_days * 86400
        for _ in range(max_pages):
            params = {"status": "open", "with_nested_markets": "true", "limit": 200}
            if cursor:
                params["cursor"] = cursor
            d = await self._get(f"{KALSHI}/events", params)
            for ev in d.get("events", []):
                etitle = ev.get("title", "")
                cat = ev.get("category", "")
                for m in ev.get("markets", []) or []:
                    if m.get("status") not in (None, "open", "active"):
                        continue
                    close = _ts(m.get("close_time") or m.get("expiration_time"))
                    if close and close > horizon:
                        continue
                    sub = m.get("yes_sub_title") or m.get("subtitle") or ""
                    text = f"{etitle} {sub}".strip() if sub and sub.lower() not in etitle.lower() else (m.get("title") or etitle)
                    out.append(Mkt(
                        venue="kalshi", key=m["ticker"], text=text, close_ts=close, category=cat,
                        url=f"https://kalshi.com/markets/{(ev.get('series_ticker') or ev.get('event_ticker', '')).lower()}",
                        yes_ask=_dollars(m, "yes_ask"), no_ask=_dollars(m, "no_ask"), yes_bid=_dollars(m, "yes_bid"),
                        liquidity=_dollars(m, "liquidity"),
                    ))
            cursor = d.get("cursor") or ""
            if not cursor:
                break
        return out

    async def _poly_pages(self, max_pages: int):
        """Yield pages of open Polymarket markets.
        1) /markets/keyset (cursor, 100/page), tried with and without an order param.
        2) fallback: /markets offset paging (the server caps the offset near 2,000), most traded first.
        Whatever was fetched before an error is kept."""
        for order in ({"order": "volume_num", "ascending": "false"}, {}):
            cursor, got = "", 0
            try:
                for _ in range(max_pages):
                    params = {"closed": "false", "limit": 100, **order}
                    if cursor:
                        params["after_cursor"] = cursor
                    d = await self._get(f"{GAMMA}/markets/keyset", params, tries=2 if not got else 3)
                    rows = d.get("markets", []) if isinstance(d, dict) else d
                    if rows:
                        got += len(rows)
                        yield rows
                    cursor = d.get("next_cursor") if isinstance(d, dict) else None
                    if not rows or not cursor:
                        return
                return
            except Exception as e:  # noqa: BLE001
                if got:
                    log.warning("polymarket keyset paging stopped after %d markets: %s", got, e)
                    return
                log.warning("polymarket /markets/keyset %s failed: %s", order or "(no order)", e)
        log.warning("falling back to /markets offset paging")
        for order in ({"order": "volume24hr", "ascending": "false"}, {}):
            got = 0
            try:
                for page in range(max_pages):
                    d = await self._get(f"{GAMMA}/markets", {"active": "true", "closed": "false", "limit": 100,
                                                             "offset": page * 100, **order}, tries=2)
                    rows = d if isinstance(d, list) else d.get("data", d.get("markets", []))
                    if not rows:
                        return
                    got += len(rows)
                    yield rows
                return
            except Exception as e:  # noqa: BLE001
                if got:
                    log.info("polymarket offset paging stopped at %d markets (%s); using those", got, e)
                    return
                log.warning("polymarket /markets %s failed: %s", order or "(no order)", e)

    async def poly_markets(self, max_pages: int = 250) -> list[Mkt]:
        out: list[Mkt] = []
        horizon = time.time() + self.max_days * 86400
        now = time.time()
        self.poly_raw = 0
        async for rows in self._poly_pages(max_pages):
            self.poly_raw += len(rows)
            for m in rows:
                if m.get("closed") or m.get("active") is False or m.get("archived"):
                    continue
                if m.get("enableOrderBook") is False or m.get("acceptingOrders") is False:
                    continue
                outcomes = [str(o).strip().lower() for o in _jlist(m.get("outcomes"))]
                toks = _jlist(m.get("clobTokenIds"))
                if outcomes != ["yes", "no"] or len(toks) != 2:
                    continue          # only plain binary YES/NO markets
                close = _ts(m.get("endDate") or m.get("endDateIso"))
                if close and (close > horizon or close < now - 86400):
                    continue
                bid, ask = _f(m.get("bestBid")), _f(m.get("bestAsk"))
                q = m.get("question") or ""
                evs = m.get("events")
                ev = evs[0] if isinstance(evs, list) and evs else {}
                out.append(Mkt(
                    venue="poly", key=m.get("slug") or str(m.get("id")), text=q, close_ts=close,
                    url=f"https://polymarket.com/event/{ev.get('slug') or m.get('slug', '')}",
                    category=m.get("category") or "", yes_ask=ask, no_ask=round(1 - bid, 4) if bid else 0.0,
                    yes_bid=bid, liquidity=_f(m.get("liquidityNum") or m.get("liquidity")),
                    yes_token=str(toks[0]), no_token=str(toks[1]),
                ))
        return out

    # ------------------------------------------------------------------ books
    async def kalshi_book(self, ticker: str) -> tuple[list[Level], list[Level]]:
        """Returns (yes_asks, no_asks), cheapest first."""
        d = await self._get(f"{KALSHI}/markets/{ticker}/orderbook", {"depth": 20})
        ob = d.get("orderbook_fp")
        if ob:
            yb = [(_f(p), _f(s)) for p, s in ob.get("yes_dollars") or []]
            nb = [(_f(p), _f(s)) for p, s in ob.get("no_dollars") or []]
        else:
            ob = d.get("orderbook") or {}
            yb = [(_f(p) / 100, _f(s)) for p, s in ob.get("yes") or []]
            nb = [(_f(p) / 100, _f(s)) for p, s in ob.get("no") or []]
        return complement(nb), complement(yb)

    async def poly_book(self, yes_token: str) -> tuple[list[Level], list[Level]]:
        """Returns (yes_asks, no_asks) from the YES token's book (NO asks = 1 - YES bids)."""
        d = await self._get(f"{CLOB}/book", {"token_id": yes_token})
        asks = sorted(((_f(a["price"]), _f(a["size"])) for a in d.get("asks") or []), key=lambda x: x[0])
        bids = [(_f(b["price"]), _f(b["size"])) for b in d.get("bids") or []]
        return [a for a in asks if 0 < a[0] < 1 and a[1] > 0], complement(bids)
