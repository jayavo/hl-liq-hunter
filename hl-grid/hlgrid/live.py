"""Live order handling through the official hyperliquid-python-sdk, using an API (agent) wallet,
which can trade but cannot withdraw.

Grid orders are post-only (ALO), so they always pay the maker fee and never take liquidity.
At grid start two reduce-only stop-market triggers are placed on the exchange at the range
edges, sized for the full inventory the grid can hold. If the bot or the VPS dies, those stops
still close the position when price leaves the range.

This path has not been run against the real exchange from this repo's CI. Paper-test first and
start live with the minimum order size.
"""
from __future__ import annotations

import asyncio
import logging

from .grid import Grid, round_price

log = logging.getLogger("hlgrid.live")


class LiveError(Exception):
    pass


class LiveTrader:
    def __init__(self, api_url: str, secret_key: str, account: str, coin: str, leverage: int):
        from eth_account import Account
        from hyperliquid.exchange import Exchange
        from hyperliquid.info import Info

        self.wallet = Account.from_key(secret_key)
        self.account = account
        self.coin = coin
        self.leverage = leverage
        self.info = Info(api_url, skip_ws=True)
        self.ex = Exchange(self.wallet, api_url, account_address=account)
        self.orders: dict[int, tuple[int, str, float, float]] = {}   # oid -> (level, side, px, size)
        self.stop_oids: list[int] = []
        log.info("live trader ready: agent %s trading %s for %s", self.wallet.address, coin, account)

    @staticmethod
    def _statuses(res: dict) -> list[dict]:
        if not isinstance(res, dict) or res.get("status") != "ok":
            raise LiveError(f"exchange rejected: {res}")
        return res["response"]["data"]["statuses"]

    async def _t(self, fn, *a, **kw):
        return await asyncio.to_thread(fn, *a, **kw)

    # ------------------------------------------------------------- account
    async def position(self) -> float:
        st = await self._t(self.info.user_state, self.account)
        for ap in st.get("assetPositions", []):
            if ap["position"]["coin"] == self.coin:
                return float(ap["position"]["szi"])
        return 0.0

    async def account_value(self) -> float:
        st = await self._t(self.info.user_state, self.account)
        return float(st["marginSummary"]["accountValue"])

    async def open_oids(self) -> set[int]:
        oo = await self._t(self.info.open_orders, self.account)
        return {int(o["oid"]) for o in oo if o.get("coin") == self.coin}

    async def status(self, oid: int) -> tuple[str, float]:
        """(status, filled size) for one order: status is filled / open / canceled / ..."""
        r = await self._t(self.info.query_order_by_oid, self.account, oid)
        if r.get("status") != "order":
            return "unknown", 0.0
        o = r["order"]
        orig = float(o["order"].get("origSz", o["order"].get("sz", 0)))
        left = float(o["order"].get("sz", 0))
        return o.get("status", "unknown"), orig - left if o.get("status") != "filled" else orig

    # ------------------------------------------------------------- setup / teardown
    async def prepare(self) -> None:
        r = await self._t(self.ex.update_leverage, self.leverage, self.coin, True)
        if isinstance(r, dict) and r.get("status") != "ok":
            log.warning("set leverage: %s", r)
        await self.cancel_all()

    async def cancel_all(self) -> None:
        oo = await self._t(self.info.open_orders, self.account)
        reqs = [{"coin": self.coin, "oid": int(o["oid"])} for o in oo if o.get("coin") == self.coin]
        if reqs:
            await self._t(self.ex.bulk_cancel, reqs)
        # trigger orders live in frontendOpenOrders; open_orders includes them on HL, but be safe
        for oid in self.stop_oids:
            try:
                await self._t(self.ex.cancel, self.coin, oid)
            except Exception:  # noqa: BLE001
                pass
        self.orders.clear()
        self.stop_oids.clear()

    async def flatten(self, slippage: float = 0.01) -> tuple[float, float] | None:
        """Market-close the whole position. Returns (avg px, size) or None if flat."""
        pos = await self.position()
        if abs(pos) < 1e-12:
            return None
        res = await self._t(self.ex.market_close, self.coin, None, None, slippage)
        st = self._statuses(res)[0]
        if "filled" in st:
            return float(st["filled"]["avgPx"]), float(st["filled"]["totalSz"])
        raise LiveError(f"flatten did not fill: {st}")

    # ------------------------------------------------------------- orders
    async def place(self, grid: Grid, items: list[tuple[int, str]]) -> int:
        """Post-only orders for (level, side). Returns how many now rest."""
        if not items:
            return 0
        reqs = [{"coin": self.coin, "is_buy": side == "B", "sz": grid.unit, "limit_px": grid.levels[i],
                 "order_type": {"limit": {"tif": "Alo"}}, "reduce_only": False} for i, side in items]
        res = await self._t(self.ex.bulk_orders, reqs)
        ok = 0
        for (i, side), st in zip(items, self._statuses(res)):
            if "resting" in st:
                self.orders[int(st["resting"]["oid"])] = (i, side, grid.levels[i], grid.unit)
                ok += 1
            elif "filled" in st:   # should not happen with ALO, but account for it
                log.warning("post-only order at level %d filled on placement: %s", i, st)
            else:
                log.info("order at level %d not placed: %s", i, st.get("error", st))
        return ok

    async def cancel(self, oids: list[int]) -> None:
        if not oids:
            return
        await self._t(self.ex.bulk_cancel, [{"coin": self.coin, "oid": o} for o in oids])
        for o in oids:
            self.orders.pop(o, None)

    async def place_stops(self, grid: Grid, sz_dec: int) -> bool:
        """Reduce-only stop-market triggers at both range edges, sized for max inventory."""
        size = round(grid.unit * grid.n, sz_dec)
        ok = True
        for is_buy, trig in ((False, grid.lower_stop), (True, grid.upper_stop)):
            trig = round_price(trig, sz_dec)
            limit = round_price(trig * (1.1 if is_buy else 0.9), sz_dec)
            try:
                res = await self._t(self.ex.order, self.coin, is_buy, size, limit,
                                    {"trigger": {"triggerPx": trig, "isMarket": True, "tpsl": "sl"}}, True)
                st = self._statuses(res)[0]
                oid = (st.get("resting") or {}).get("oid")
                if oid:
                    self.stop_oids.append(int(oid))
                else:
                    ok = False
                    log.error("protective stop at %s not accepted: %s", trig, st)
            except Exception as e:  # noqa: BLE001
                ok = False
                log.error("protective stop at %s failed: %s", trig, e)
        return ok
