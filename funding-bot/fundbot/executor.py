"""Order execution for a long-spot / short-perp pair.

PaperExecutor fills against the real order books (VWAP for our size) and charges tier-0 taker
fees. LiveExecutor uses the official hyperliquid-python-sdk with an API (agent) wallet, which
can trade but cannot withdraw. Agent wallets also cannot move USDC between the spot and perp
balances, so in live mode you keep both funded yourself (see README)."""
from __future__ import annotations

import asyncio
import logging
import time

from .config import AppCfg
from .ledger import Position
from .market import Pair, round_down, walk
from .strategy import hedge_stop_px, short_liq_px

log = logging.getLogger("fundbot.exec")


class ExecError(Exception):
    pass


def round_px(px: float, sz_dec: int, spot: bool) -> float:
    """Hyperliquid tick rules: 5 significant figures and at most (6 or 8) - szDecimals decimals"""
    px = float(f"{px:.5g}")
    return round(px, (8 if spot else 6) - sz_dec)


class PaperExecutor:
    mode = "paper"

    def __init__(self, cfg: AppCfg):
        self.cfg = cfg

    def _lev(self, pair: Pair) -> int:
        return max(1, min(self.cfg.capital.leverage, pair.max_lev))

    async def open(self, pair: Pair, notional: float, spot_book: dict, perp_book: dict, exp_apr: float) -> Position:
        sp = walk(spot_book["levels"][1], notional)
        pp = walk(perp_book["levels"][0], notional)
        if sp is None or pp is None:
            raise ExecError("book too thin for size")
        qty = round_down(notional / sp, pair.sz_dec)
        if qty <= 0 or qty * sp < 10:
            raise ExecError("size below Hyperliquid's $10 minimum")
        return self._position(pair, qty, sp, pp, exp_apr)

    def _position(self, pair: Pair, qty: float, sp: float, pp: float, exp_apr: float, oid=None) -> Position:
        f, lev = self.cfg.fees, self._lev(pair)
        fees = qty * sp * f.spot_taker_pct / 100 + qty * pp * f.perp_taker_pct / 100
        return Position(coin=pair.coin, spot_name=pair.spot_name, qty=qty, spot_entry=sp, perp_entry=pp,
                        margin=qty * pp / lev, lev=lev, liq_px=short_liq_px(pp, lev, pair.max_lev),
                        stop_px=hedge_stop_px(pp, lev, pair.max_lev, self.cfg.exit.hedge_stop_frac),
                        opened=time.time(), fees=fees, exp_apr=exp_apr,
                        last_funding_ms=int(time.time() * 1000), stop_oid=oid)

    async def close(self, pos: Position, spot_book: dict | None, perp_book: dict | None,
                    spot_mid: float, perp_mark: float) -> tuple[float, float, float]:
        n = pos.qty * spot_mid
        sp = (walk(spot_book["levels"][0], n) if spot_book else None) or spot_mid * 0.999
        pp = (walk(perp_book["levels"][1], n) if perp_book else None) or perp_mark * 1.001
        f = self.cfg.fees
        return sp, pp, pos.qty * sp * f.spot_taker_pct / 100 + pos.qty * pp * f.perp_taker_pct / 100

    async def perp_sizes(self) -> dict | None:
        return None

    async def balances(self) -> dict | None:
        return None


class LiveExecutor(PaperExecutor):
    mode = "live"

    def __init__(self, cfg: AppCfg, secret_key: str, account: str):
        super().__init__(cfg)
        from eth_account import Account
        from hyperliquid.exchange import Exchange
        from hyperliquid.info import Info

        self.wallet = Account.from_key(secret_key)
        self.account = account
        self.info = Info(cfg.api_url, skip_ws=True)
        self.ex = Exchange(self.wallet, cfg.api_url, account_address=account)
        self.slip = cfg.fees.slippage_pct / 100
        self.pair_lookup: dict = {}   # the engine keeps this current
        log.info("LIVE executor: agent %s trading for %s", self.wallet.address, account)

    @staticmethod
    def _st(res: dict) -> dict:
        if not isinstance(res, dict) or res.get("status") != "ok":
            raise ExecError(f"exchange rejected: {res}")
        st = res["response"]["data"]["statuses"][0]
        if "error" in st:
            raise ExecError(st["error"])
        return st

    async def _call(self, fn, *a):
        return await asyncio.to_thread(fn, *a)

    async def balances(self) -> dict:
        """{'USDC': free spot USDC, '<TOKEN>': free spot token, 'perp_free': withdrawable perp USDC}"""
        spot = await self._call(self.info.spot_user_state, self.account)
        out = {b["coin"]: float(b["total"]) - float(b.get("hold", 0)) for b in spot.get("balances", [])}
        perp = await self._call(self.info.user_state, self.account)
        out["perp_free"] = float(perp.get("withdrawable", 0))
        out["perp_value"] = float(perp["marginSummary"]["accountValue"])
        return out

    async def perp_sizes(self) -> dict:
        st = await self._call(self.info.user_state, self.account)
        return {a["position"]["coin"]: float(a["position"]["szi"]) for a in st.get("assetPositions", [])}

    async def open(self, pair: Pair, notional: float, spot_book: dict, perp_book: dict, exp_apr: float) -> Position:
        lev = self._lev(pair)
        bal = await self.balances()
        if bal.get("USDC", 0) < notional * 1.01:
            raise ExecError(f"spot USDC {bal.get('USDC', 0):.2f} < {notional * 1.01:.2f} needed: move USDC to spot")
        if bal["perp_free"] < notional / lev * 1.05:
            raise ExecError(f"perp free {bal['perp_free']:.2f} < {notional / lev * 1.05:.2f} needed: move USDC to perps")
        qty = round_down(notional / pair.spot_px, pair.sz_dec)
        if qty * pair.spot_px < 10:
            raise ExecError("size below Hyperliquid's $10 minimum")
        await self._call(self.ex.update_leverage, lev, pair.coin, False)          # isolated
        before = bal.get(pair.spot_token, 0.0)
        st = self._st(await self._call(self.ex.market_open, pair.spot_name, True, qty, pair.spot_px, self.slip))
        if not st.get("filled"):
            raise ExecError(f"spot buy did not fill: {st}")
        sp = float(st["filled"]["avgPx"])
        got = (await self.balances()).get(pair.spot_token, 0.0) - before        # net of the fee taken in tokens
        hedge = round_down(min(float(st["filled"]["totalSz"]), got if got > 0 else qty), pair.perp_sz_dec)
        try:
            st2 = self._st(await self._call(self.ex.market_open, pair.coin, False, hedge, pair.perp_px, self.slip))
            if not st2.get("filled"):
                raise ExecError(f"perp short did not fill: {st2}")
            pp = float(st2["filled"]["avgPx"])
            hedge = float(st2["filled"]["totalSz"])
        except Exception as e:
            log.error("short leg failed for %s (%s): selling the spot back", pair.coin, e)
            await self._sell_spot(pair.spot_name, pair.spot_token, pair.spot_sz_dec, got or qty, pair.spot_px)
            raise ExecError(f"short leg failed, spot unwound: {e}") from e
        pos = self._position(pair, hedge, sp, pp, exp_apr)
        trig = round_px(pos.stop_px, pair.perp_sz_dec, False)
        limit = round_px(trig * (1 + self.slip), pair.perp_sz_dec, False)
        try:
            r = self._st(await self._call(self.ex.order, pair.coin, True, hedge, limit,
                                          {"trigger": {"triggerPx": trig, "isMarket": True, "tpsl": "sl"}}, True))
            pos.stop_oid = (r.get("resting") or {}).get("oid")
        except Exception as e:  # noqa: BLE001
            log.error("could not place hedge stop on %s: %s (bot still watches it every cycle)", pair.coin, e)
        return pos

    async def _sell_spot(self, name: str, token: str, sz_dec: int, qty: float, px: float) -> float | None:
        have = (await self.balances()).get(token, 0.0)
        sz = round_down(min(qty, have), sz_dec)
        if sz * px < 10:
            log.warning("spot %s left over is below the $10 minimum (%.6f), leaving it", token, sz)
            return None
        st = self._st(await self._call(self.ex.market_open, name, False, sz, px, self.slip))
        return float(st["filled"]["avgPx"]) if st.get("filled") else None

    async def close(self, pos: Position, spot_book, perp_book, spot_mid: float, perp_mark: float):
        if pos.stop_oid:
            try:
                await self._call(self.ex.cancel, pos.coin, pos.stop_oid)
            except Exception:  # noqa: BLE001 - it may have fired already
                pass
        pp = perp_mark
        sizes = await self.perp_sizes()
        if sizes.get(pos.coin, 0) < 0:
            st = self._st(await self._call(self.ex.market_close, pos.coin, abs(sizes[pos.coin]), perp_mark, self.slip))
            if st.get("filled"):
                pp = float(st["filled"]["avgPx"])
        token = self._token(pos)
        sp = await self._sell_spot(pos.spot_name, token, self._spot_dec(pos), pos.qty * 1.0, spot_mid) or spot_mid
        f = self.cfg.fees
        return sp, pp, pos.qty * sp * f.spot_taker_pct / 100 + pos.qty * pp * f.perp_taker_pct / 100

    def _token(self, pos: Position) -> str:
        p = self.pair_lookup.get(pos.coin)
        return p.spot_token if p else pos.coin

    def _spot_dec(self, pos: Position) -> int:
        p = self.pair_lookup.get(pos.coin)
        return p.spot_sz_dec if p else 2
