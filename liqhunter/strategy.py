"""Cascade state machine per (coin, side): IDLE -> ARMED -> CASCADE -> FADE | SKIP, or ARMED -> PULLED.

side='long'  : a band of LONG liquidations below price. A flush pushes price down; the fade is a BUY.
side='short' : a band of SHORT liquidations above price. A squeeze pushes price up; the fade is a SELL.

Rule from the spec: never place an order into a running cascade. Enter only when
burn >= 0.80 and the liquidation rate has cooled to <= 25% of the cascade's peak.
"""
from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass, field

from . import liqmath as lm
from .config import StrategyCfg
from .tracker import LiqEvent

IDLE, ARMED, CASCADE = "idle", "armed", "cascade"


@dataclass
class Trace:
    """One row of the DECISION TRACE: map, pull, burn, gate, size, order, close."""
    ts: float
    coin: str
    side: str
    map: str = ""
    pull: float = 0.0
    burn: float = 0.0
    gate: str = ""
    size: str = ""
    order: str = ""
    close: str = ""
    outcome: str = ""      # fade / skip / pulled
    cluster_usd: float = 0.0


@dataclass
class Signal:
    coin: str
    is_buy: bool
    tier: float
    burn: float
    cluster_usd: float
    trace: Trace


@dataclass
class Watch:
    coin: str
    side: str
    state: str = IDLE
    band: lm.Band | None = None
    armed_at: float = 0.0
    armed_mark: float = 0.0
    armed_dist: float = 0.0
    pull: float = 0.0
    cluster_usd: float = 0.0
    liquidated: float = 0.0
    window: deque = field(default_factory=deque)   # (ts, usd) inside rate window
    peak_rate: float = 0.0
    last_liq: float = 0.0
    cooldown_until: float = 0.0
    trace: Trace | None = None

    def rate(self, now: float, window_sec: int) -> float:
        while self.window and self.window[0][0] < now - window_sec:
            self.window.popleft()
        return sum(u for _, u in self.window) * 60.0 / window_sec    # $/min

    def reset(self, now: float, cooldown: float) -> None:
        self.state = IDLE
        self.band = None
        self.liquidated = 0.0
        self.window.clear()
        self.peak_rate = 0.0
        self.trace = None
        self.cooldown_until = now + cooldown


class Strategy:
    def __init__(self, cfg: StrategyCfg, cooldown_sec: float):
        self.cfg = cfg
        self.cooldown = cooldown_sec
        self.watches: dict[tuple[str, str], Watch] = {}
        self.traces: deque[Trace] = deque(maxlen=200)
        self.outcomes = {"fades": 0, "skips": 0, "pulled": 0}
        self.liq_rate_hist: dict[str, deque] = {}       # coin -> (ts, $/min) for cascade meter

    def watch(self, coin: str, side: str) -> Watch:
        k = (coin, side)
        if k not in self.watches:
            self.watches[k] = Watch(coin, side)
        return self.watches[k]

    # ---- inputs ----
    def on_liq(self, ev: LiqEvent) -> None:
        w = self.watch(ev.coin, ev.side)
        if w.state not in (ARMED, CASCADE) or not w.band:
            return
        tol = w.band.mid * self.cfg.band_pct / 200
        if not (w.band.lo - tol <= ev.px <= w.band.hi + tol):
            return
        if w.state == ARMED:
            w.state = CASCADE
        w.liquidated += ev.usd
        w.window.append((ev.ts, ev.usd))
        w.last_liq = ev.ts

    def board(self, coin: str, mark: float, depth: float, liqs: list[tuple[float, float]]) -> list[dict]:
        """Best band on each side with its pull, for the CLUSTER BOARD and LIQ MATH."""
        out = []
        for side in ("long", "short"):
            b = lm.densest_band(liqs, mark, side, self.cfg.band_pct, self.cfg.max_distance_pct)
            if b:
                d = b.distance_pct(mark)
                out.append({"side": side, "band": b, "dist": d, "pull": lm.pull(b.usd, d, depth)})
        return out

    def _finish(self, w: Watch, outcome: str, note: str, now: float) -> None:
        if w.trace:
            w.trace.outcome = outcome
            if note:
                w.trace.order = w.trace.order or note
            self.traces.appendleft(w.trace)
        self.outcomes[{"fade": "fades", "skip": "skips", "pulled": "pulled"}[outcome]] += 1
        w.reset(now, self.cooldown if outcome == "fade" else 30)

    def tick(self, coin: str, mark: float, depth: float, liqs: list[tuple[float, float]],
             equity: float, now: float | None = None) -> list[Signal]:
        now = now or time.time()
        c = self.cfg
        signals: list[Signal] = []
        boards = {b["side"]: b for b in self.board(coin, mark, depth, liqs)}
        for side in ("long", "short"):
            w = self.watch(coin, side)
            if now < w.cooldown_until:
                continue
            bd = boards.get(side)
            if w.state == IDLE:
                if bd and bd["band"].usd >= c.min_cluster_usd and bd["pull"] >= c.min_pull:
                    b = bd["band"]
                    w.state, w.band, w.armed_at, w.armed_mark = ARMED, b, now, mark
                    w.armed_dist, w.pull, w.cluster_usd = bd["dist"], bd["pull"], b.usd
                    w.trace = Trace(now, coin, side,
                                    map=f"{'L' if side == 'long' else 'S'} {fmt_px(b.lo)}-{fmt_px(b.hi)} ${b.usd/1e6:.1f}M@{bd['dist']:.1f}%",
                                    pull=bd["pull"], cluster_usd=b.usd)
                continue

            if w.state == ARMED:
                # update the frozen cluster only while nothing has been liquidated yet
                if bd and bd["band"].usd > w.cluster_usd and abs(bd["band"].mid - w.band.mid) / mark * 100 < c.band_pct:
                    w.band, w.cluster_usd, w.pull = bd["band"], bd["band"].usd, bd["pull"]
                dist_now = w.band.distance_pct(mark)
                moved_away = dist_now > w.armed_dist + c.pull_away_pct
                dissolved = (bd is None) or (abs(bd["band"].mid - w.band.mid) / mark * 100 >= c.band_pct
                                             and bd["band"].usd < w.cluster_usd * 0.5)
                if moved_away or dissolved:
                    self._finish(w, "pulled", "price moved away" if moved_away else "cluster dissolved", now)
                continue

            # CASCADE
            rate = w.rate(now, c.rate_window_sec)
            w.peak_rate = max(w.peak_rate, rate)
            b_v = lm.burn(w.liquidated, w.cluster_usd)
            ok, why = lm.gate(b_v, rate, w.peak_rate, c.min_burn, c.rate_cool_ratio)
            if w.trace:
                w.trace.burn, w.trace.gate = b_v, ("PASS " if ok else "wait ") + why
            if ok:
                tier = lm.size_tier(b_v, w.cluster_usd, c.tier_burn_split, c.tier_high_cluster_usd,
                                    c.tier_low, c.tier_mid, c.tier_high)
                usd = lm.position_size(equity, c.risk_pct, tier)
                w.trace.size = f"{equity:,.0f}x{c.risk_pct:g}%x{tier:g}=${usd:,.2f}"
                signals.append(Signal(coin, side == "long", tier, b_v, w.cluster_usd, w.trace))
                self._finish(w, "fade", "", now)
            elif now - w.last_liq > c.cascade_idle_sec:
                self._finish(w, "skip", f"cascade stalled at burn {b_v:.2f}", now)
        return signals

    def meter(self, coin: str, now: float | None = None) -> tuple[float, float, float]:
        """(liq $/min now, peak $/min, burn) across both sides for the CASCADE METER."""
        now = now or time.time()
        best = (0.0, 0.0, 0.0)
        for side in ("long", "short"):
            w = self.watches.get((coin, side))
            if not w or w.state != CASCADE:
                continue
            r = w.rate(now, self.cfg.rate_window_sec)
            cand = (r, w.peak_rate, lm.burn(w.liquidated, w.cluster_usd))
            if cand[1] > best[1]:
                best = cand
        return best


def fmt_px(px: float) -> str:
    if px >= 1000:
        return f"{px:,.0f}"
    if px >= 1:
        return f"{px:.3f}"
    return f"{px:.5f}"
