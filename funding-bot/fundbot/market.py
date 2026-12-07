"""Pair every Hyperliquid perp with its spot token (if one trades against USDC) and read
order books. Pure functions over the raw /info payloads, so they are easy to test."""
from __future__ import annotations

import math
from dataclasses import dataclass

HOURS_PER_YEAR = 24 * 365


def apr(rate_hr: float) -> float:
    """hourly funding rate (fraction) -> simple APR in percent"""
    return rate_hr * HOURS_PER_YEAR * 100


@dataclass
class Pair:
    coin: str            # perp name, e.g. "BTC"
    spot_name: str       # spot pair name used for orders, e.g. "@142" or "PURR/USDC"
    spot_token: str      # e.g. "UBTC"
    spot_sz_dec: int
    perp_sz_dec: int
    max_lev: int
    funding_hr: float    # current hour's predicted funding (fraction per hour, + = shorts get paid)
    oracle_px: float
    perp_px: float       # mark
    spot_px: float       # mid
    spot_vol_usd: float
    perp_vol_usd: float
    oi_usd: float

    @property
    def sz_dec(self) -> int:
        """quantity must be valid on both legs"""
        return min(self.spot_sz_dec, self.perp_sz_dec)

    @property
    def now_apr(self) -> float:
        return apr(self.funding_hr)

    @property
    def basis_pct(self) -> float:
        return (self.perp_px / self.spot_px - 1) * 100 if self.spot_px else 0.0


def _f(x, default=0.0) -> float:
    try:
        return float(x)
    except (TypeError, ValueError):
        return default


def build_pairs(perp_meta: dict, perp_ctxs: list, spot_meta: dict, spot_ctxs: list,
                alias: dict | None = None, max_gap_pct: float = 2.0) -> dict[str, Pair]:
    alias = alias or {}
    tokens = {t["index"]: t for t in spot_meta.get("tokens", [])}
    usdc = next((i for i, t in tokens.items() if t["name"] == "USDC"), 0)
    sctx = {c.get("coin"): c for c in spot_ctxs}
    by_base: dict[str, list[tuple[dict, dict]]] = {}
    for u in spot_meta.get("universe", []):
        base, quote = u["tokens"]
        c = sctx.get(u["name"])
        if quote != usdc or base not in tokens or c is None:
            continue
        by_base.setdefault(tokens[base]["name"], []).append((u, c))

    out: dict[str, Pair] = {}
    for i, pm in enumerate(perp_meta.get("universe", [])):
        if pm.get("isDelisted") or i >= len(perp_ctxs):
            continue
        coin, ctx = pm["name"], perp_ctxs[i]
        perp_px = _f(ctx.get("markPx")) or _f(ctx.get("oraclePx"))
        if perp_px <= 0:
            continue
        names = ([alias[coin]] if coin in alias else []) + [coin, "U" + coin]
        best = None
        for nm in names:
            for u, c in by_base.get(nm, []):
                spot_px = _f(c.get("midPx")) or _f(c.get("markPx"))
                if spot_px <= 0 or abs(spot_px / perp_px - 1) * 100 > max_gap_pct:
                    continue  # same name but a different asset (or a dead pair)
                vol = _f(c.get("dayNtlVlm"))
                if best is None or vol > best[3]:
                    best = (u, nm, spot_px, vol)
        if best is None:
            continue
        u, nm, spot_px, vol = best
        oracle = _f(ctx.get("oraclePx")) or perp_px
        out[coin] = Pair(
            coin=coin, spot_name=u["name"], spot_token=nm,
            spot_sz_dec=int(tokens[u["tokens"][0]].get("szDecimals", 2)),
            perp_sz_dec=int(pm.get("szDecimals", 2)), max_lev=int(pm.get("maxLeverage", 3)),
            funding_hr=_f(ctx.get("funding")), oracle_px=oracle, perp_px=perp_px, spot_px=spot_px,
            spot_vol_usd=vol, perp_vol_usd=_f(ctx.get("dayNtlVlm")),
            oi_usd=_f(ctx.get("openInterest")) * oracle,
        )
    return out


def round_down(x: float, dec: int) -> float:
    q = 10 ** dec
    return math.floor(x * q + 1e-9) / q


def walk(levels: list, usd: float) -> float | None:
    """VWAP to fill `usd` of notional against one side of an l2Book. None if too thin."""
    left, cost, qty = usd, 0.0, 0.0
    for lv in levels:
        px, sz = float(lv["px"]), float(lv["sz"])
        take = min(sz, left / px)
        cost += take * px
        qty += take
        left -= take * px
        if left <= 1e-9:
            return cost / qty
    return None


def spread_pct(book: dict) -> float:
    bids, asks = book["levels"]
    if not bids or not asks:
        return 99.0
    b, a = float(bids[0]["px"]), float(asks[0]["px"])
    return (a - b) / ((a + b) / 2) * 100
