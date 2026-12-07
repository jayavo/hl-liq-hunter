"""Pure grid logic and position accounting, no I/O. Shared by the paper simulator, the live
trader and the backtest, so all three agree on what the grid does.

The grid is a classic neutral perp grid. Levels sit at center * (1 + step)^k for k = -n..n.
One level, the "gap", is empty. Every level below the gap rests a buy and every level above it
rests a sell. When a buy fills the gap moves down one level, so a sell now rests one spacing above
the buy; when a sell fills the gap moves up. The position is therefore always (n - gap) units:
flat at the centre, long when price has fallen, short when it has risen. Inventory is capped at
n units each way by construction.

Each buy-then-sell (or sell-then-buy) round trip earns one spacing minus two maker fees.
If price leaves the range the bot is holding the most inventory at the worst prices, and the
stop-out realises that loss. In a trending market that loss is larger than many round trips.
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field


def round_size(sz: float, sz_decimals: int) -> float:
    q = 10 ** sz_decimals
    return math.floor(abs(sz) * q + 1e-9) / q


def round_price(px: float, sz_decimals: int) -> float:
    """Hyperliquid perps: at most 5 significant figures and (6 - szDecimals) decimals."""
    if px <= 0:
        return 0.0
    if px >= 100_000:
        return float(round(px))
    return round(float(f"{px:.5g}"), max(0, 6 - sz_decimals))


@dataclass
class Grid:
    center: float
    spacing_pct: float
    n: int
    unit: float                      # coin size per level
    stop_beyond: float = 1.0
    sz_dec: int = 4
    gap: int = -1                    # index of the empty level; -1 means "start at the centre"
    levels: list[float] = field(default_factory=list)
    lower_stop: float = 0.0
    upper_stop: float = 0.0
    started: float = 0.0

    def __post_init__(self):
        step = 1 + self.spacing_pct / 100
        if not self.levels:
            self.levels = [round_price(self.center * step ** (i - self.n), self.sz_dec) for i in range(2 * self.n + 1)]
        if self.gap < 0:
            self.gap = self.n
        if not self.lower_stop:
            self.lower_stop = self.center * step ** -(self.n + self.stop_beyond)
            self.upper_stop = self.center * step ** (self.n + self.stop_beyond)

    # --------------------------------------------------------------- state
    @property
    def units(self) -> int:
        """Signed number of filled units: + long, - short."""
        return self.n - self.gap

    @property
    def position(self) -> float:
        return self.units * self.unit

    def desired(self) -> dict[int, str]:
        """level index -> "B" or "S" for every order that should be resting now."""
        d = {i: "B" for i in range(self.gap)}
        d.update({i: "S" for i in range(self.gap + 1, 2 * self.n + 1)})
        return d

    def on_fill(self, idx: int, side: str) -> bool:
        """Apply one filled level. Returns False if the fill does not fit the grid (ignored)."""
        if side == "B" and idx < self.gap:
            self.gap = idx
            return True
        if side == "S" and idx > self.gap:
            self.gap = idx
            return True
        return False

    def set_units(self, units: int) -> None:
        """Re-derive the gap from a known position (used to reconcile with the exchange)."""
        self.gap = max(0, min(2 * self.n, self.n - units))

    def cross(self, px: float, touch: bool = False) -> list[tuple[int, str, float]]:
        """Orders a trade at px would fill, in the order price reaches them.
        "through" (default) needs the trade strictly beyond our price, which assumes we are
        last in the queue. Only one side can be crossed by a single price."""
        out = []
        for i in range(self.gap - 1, -1, -1):                  # buys, highest first
            lv = self.levels[i]
            if px < lv or (touch and px <= lv):
                out.append((i, "B", lv))
            else:
                break
        if out:
            return out
        for i in range(self.gap + 1, 2 * self.n + 1):           # sells, lowest first
            lv = self.levels[i]
            if px > lv or (touch and px >= lv):
                out.append((i, "S", lv))
            else:
                break
        return out

    def breached(self, px: float) -> str | None:
        if px <= self.lower_stop:
            return "below range"
        if px >= self.upper_stop:
            return "above range"
        return None

    # --------------------------------------------------------------- economics
    def trip_profit(self, maker_pct: float) -> float:
        """Net $ from one completed buy-then-sell pair at the centre."""
        return self.unit * self.center * (self.spacing_pct - 2 * maker_pct) / 100

    def worst_stop_loss(self, maker_pct: float, taker_pct: float, slip_pct: float) -> float:
        """$ lost if price walks through every level on one side and then hits the stop.
        Inventory of n units bought at levels 1..n spacings away, sold at the stop."""
        side = []
        for k in range(1, self.n + 1):
            side.append(self.levels[self.n - k])
        exit_px = self.lower_stop * (1 - slip_pct / 100)
        loss = sum((lv - exit_px) * self.unit for lv in side)
        fees = sum(lv * self.unit for lv in side) * maker_pct / 100 + exit_px * self.unit * self.n * taker_pct / 100
        return loss + fees

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "Grid":
        return cls(**d)


@dataclass
class Book:
    """Average-cost position accounting for one coin."""
    pos: float = 0.0          # signed coin units
    avg: float = 0.0
    realised: float = 0.0     # price PnL only
    fees: float = 0.0
    funding: float = 0.0      # + received, - paid

    def fill(self, is_buy: bool, sz: float, px: float, fee_pct: float) -> float:
        """Apply a fill; returns the realised price PnL of the reducing part."""
        signed = sz if is_buy else -sz
        self.fees += sz * px * fee_pct / 100
        pnl = 0.0
        if self.pos == 0 or (self.pos > 0) == (signed > 0):
            new = self.pos + signed
            self.avg = (self.avg * abs(self.pos) + px * sz) / abs(new)
            self.pos = new
        else:
            closing = min(sz, abs(self.pos))
            pnl = (px - self.avg) * closing * (1 if self.pos > 0 else -1)
            self.realised += pnl
            rest = sz - closing
            self.pos += signed
            if abs(self.pos) < 1e-12:
                self.pos, self.avg = 0.0, 0.0
            elif rest > 1e-12:
                self.avg = px                              # flipped through zero
        return pnl

    def upnl(self, mark: float) -> float:
        return (mark - self.avg) * self.pos if self.pos else 0.0

    def net(self, mark: float) -> float:
        return self.realised - self.fees + self.funding + self.upnl(mark)


# ------------------------------------------------------------------- backtest

@dataclass
class BtResult:
    coin: str
    days: float
    trips: int = 0
    stops: int = 0
    fills: int = 0
    net: float = 0.0
    fees: float = 0.0
    max_dd: float = 0.0
    hours_running: float = 0.0
    final_pos: float = 0.0
    events: list[str] = field(default_factory=list)


def backtest(candles: list[dict], coin: str, sz_dec: int, grid_cfg, risk_cfg, fee_cfg,
             touch: bool = False) -> BtResult:
    """Replay the grid over 1-minute candles (dicts with t,o,h,l,c in ms/float).
    Path inside a candle is assumed O->L->H->C for green candles and O->H->L->C for red ones.
    Funding is ignored. This is a rough guide, not a promise."""
    if not candles:
        return BtResult(coin, 0)
    t0, t1 = candles[0]["t"], candles[-1]["t"]
    res = BtResult(coin, (t1 - t0) / 86_400_000 + 1 / 1440)
    book = Book()
    grid: Grid | None = None
    cooldown_until = 0
    closes: list[float] = []
    peak = 0.0
    run_start = None
    win = max(1, int(risk_cfg.trend_window_min))

    def flatten(px: float, ts: int, why: str):
        nonlocal grid, cooldown_until, run_start
        if book.pos:
            slip = fee_cfg.stop_slippage_pct / 100
            exit_px = px * (1 - slip) if book.pos > 0 else px * (1 + slip)
            book.fill(book.pos < 0, abs(book.pos), exit_px, fee_cfg.taker_pct)
        res.stops += 1
        res.events.append(f"{ts} stop {why} at {px:.6g}")
        grid = None
        cooldown_until = ts + int(risk_cfg.cooldown_min * 60_000)
        if run_start is not None:
            res.hours_running += (ts - run_start) / 3_600_000
            run_start = None

    for c in candles:
        o, h, l, cl, ts = float(c["o"]), float(c["h"]), float(c["l"]), float(c["c"]), int(c["t"])
        if grid is None and ts >= cooldown_until and len(closes) >= win:
            move = abs(o / closes[-win] - 1) * 100
            if move <= risk_cfg.trend_max_pct:
                unit = round_size(grid_cfg.order_usd / o, sz_dec)
                if unit * o >= 10:
                    grid = Grid(o, grid_cfg.spacing_pct, grid_cfg.levels_per_side, unit,
                                grid_cfg.stop_beyond_levels, sz_dec)
                    run_start = ts
        if grid is not None:
            path = (o, l, h, cl) if cl >= o else (o, h, l, cl)
            for px in path[1:]:
                for idx, side, lv in grid.cross(px, touch):
                    before = book.pos
                    book.fill(side == "B", grid.unit, lv, fee_cfg.maker_pct)
                    grid.on_fill(idx, side)
                    res.fills += 1
                    if abs(book.pos) < abs(before):
                        res.trips += 1
                why = grid.breached(px)
                if why:
                    flatten(grid.lower_stop if px <= grid.lower_stop else grid.upper_stop, ts, why)
                    break
        closes.append(cl)
        eq = book.net(cl)
        peak = max(peak, eq)
        res.max_dd = max(res.max_dd, peak - eq)
    if run_start is not None:
        res.hours_running += (candles[-1]["t"] - run_start) / 3_600_000
    last = float(candles[-1]["c"])
    res.net = book.net(last)
    res.fees = book.fees
    res.final_pos = book.pos
    return res
