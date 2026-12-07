"""Order execution. PaperExecutor simulates fills; LiveExecutor signs real orders via the
official hyperliquid-python-sdk using an API (agent) wallet, which can trade but cannot withdraw.

Every live entry is paired with exchange-side reduce-only TP and SL trigger orders, so the
position stays protected even if the bot or VPS dies.
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field

from . import liqmath as lm

log = logging.getLogger("liqhunter.exec")


@dataclass
class BotPosition:
    coin: str
    is_long: bool
    size: float
    entry: float
    tp: float
    sl: float
    opened: float
    fee_usd: float = 0.0
    trigger_oids: list[int] = field(default_factory=list)
    trace: object | None = None

    def upnl(self, px: float) -> float:
        d = (px - self.entry) if self.is_long else (self.entry - px)
        return d * self.size


class ExecError(Exception):
    pass


class PaperExecutor:
    mode = "paper"

    def __init__(self, slippage_pct: float, fee_pct: float):
        # paper fills assume a modest 0.05% of slippage, not the max allowed
        self.fill_slip = min(slippage_pct, 0.05) / 100
        self.fee = fee_pct / 100

    async def open(self, coin: str, is_buy: bool, usd: float, mark: float, sz_dec: int,
                   lev: int, tp: float, sl: float) -> BotPosition:
        px = mark * (1 + self.fill_slip if is_buy else 1 - self.fill_slip)
        sz = lm.round_size(usd / px, sz_dec)
        if sz <= 0:
            raise ExecError("size rounds to zero")
        return BotPosition(coin, is_buy, sz, px, tp, sl, time.time(), fee_usd=sz * px * self.fee)

    async def close(self, pos: BotPosition, mark: float) -> tuple[float, float]:
        """returns (exit_px, fee_usd)"""
        px = mark * (1 - self.fill_slip if pos.is_long else 1 + self.fill_slip)
        return px, pos.size * px * self.fee

    async def account_value(self) -> float | None:
        return None

    async def positions(self) -> dict | None:
        return None


class LiveExecutor:
    mode = "live"

    def __init__(self, api_url: str, secret_key: str, account_address: str, slippage_pct: float, fee_pct: float):
        from eth_account import Account
        from hyperliquid.exchange import Exchange
        from hyperliquid.info import Info

        self.wallet = Account.from_key(secret_key)
        self.account = account_address
        self.info = Info(api_url, skip_ws=True)
        self.ex = Exchange(self.wallet, api_url, account_address=account_address)
        self.slippage = slippage_pct / 100
        self.fee = fee_pct / 100
        self._lev_set: set[str] = set()
        log.info("live executor ready: agent %s trading for %s", self.wallet.address, account_address)

    @staticmethod
    def _status(res: dict) -> dict:
        if res.get("status") != "ok":
            raise ExecError(f"exchange rejected: {res}")
        st = res["response"]["data"]["statuses"][0]
        if "error" in st:
            raise ExecError(st["error"])
        return st

    async def open(self, coin: str, is_buy: bool, usd: float, mark: float, sz_dec: int,
                   lev: int, tp: float, sl: float) -> BotPosition:
        if coin not in self._lev_set:
            await asyncio.to_thread(self.ex.update_leverage, lev, coin, False)   # isolated
            self._lev_set.add(coin)
        sz = lm.round_size(usd / mark, sz_dec)
        if sz <= 0:
            raise ExecError("size rounds to zero")
        res = await asyncio.to_thread(self.ex.market_open, coin, is_buy, sz, None, self.slippage)
        st = self._status(res)
        filled = st.get("filled")
        if not filled:
            raise ExecError(f"IOC did not fill: {st}")
        sz = float(filled["totalSz"])
        px = float(filled["avgPx"])
        pos = BotPosition(coin, is_buy, sz, px, tp, sl, time.time(), fee_usd=sz * px * self.fee)
        # exchange-side protection
        for kind, trig in (("tp", tp), ("sl", sl)):
            trig = lm.round_price(trig, sz_dec)
            limit = lm.round_price(trig * (1 - self.slippage if is_buy else 1 + self.slippage), sz_dec)
            try:
                r = await asyncio.to_thread(self.ex.order, coin, not is_buy, sz, limit,
                                            {"trigger": {"triggerPx": trig, "isMarket": True, "tpsl": kind}}, True)
                s = self._status(r)
                oid = (s.get("resting") or {}).get("oid")
                if oid:
                    pos.trigger_oids.append(oid)
            except Exception as e:  # noqa: BLE001
                log.error("failed to place %s trigger for %s: %s (closing position for safety)", kind, coin, e)
                await self.close(pos, mark)
                raise ExecError(f"{kind} trigger failed, position closed") from e
        return pos

    async def close(self, pos: BotPosition, mark: float) -> tuple[float, float]:
        for oid in pos.trigger_oids:
            try:
                await asyncio.to_thread(self.ex.cancel, pos.coin, oid)
            except Exception:  # noqa: BLE001 - trigger may have already fired
                pass
        res = await asyncio.to_thread(self.ex.market_close, pos.coin, pos.size, None, self.slippage)
        px = mark
        try:
            st = self._status(res)
            if st.get("filled"):
                px = float(st["filled"]["avgPx"])
        except ExecError as e:
            log.warning("close %s: %s", pos.coin, e)
        return px, pos.size * px * self.fee

    async def account_value(self) -> float | None:
        st = await asyncio.to_thread(self.info.user_state, self.account)
        return float(st["marginSummary"]["accountValue"])

    async def positions(self) -> dict | None:
        """coin -> signed size, straight from the exchange (for reconciliation)."""
        st = await asyncio.to_thread(self.info.user_state, self.account)
        return {ap["position"]["coin"]: float(ap["position"]["szi"]) for ap in st.get("assetPositions", [])}
