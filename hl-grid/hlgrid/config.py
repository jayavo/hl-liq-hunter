"""Config: TOML file -> dataclasses. Unknown keys are rejected so typos show up."""
from __future__ import annotations

from dataclasses import dataclass, field, fields, is_dataclass
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib

HL_MIN_NOTIONAL = 10.0   # Hyperliquid rejects orders under $10


@dataclass
class GridCfg:
    coin: str = "ETH"
    levels_per_side: int = 6          # resting orders below and above price
    spacing_pct: float = 0.35         # distance between levels (geometric)
    order_usd: float = 20.0           # notional per level; HL minimum is $10
    stop_beyond_levels: float = 1.0   # stop-out this many spacings past the outermost level


@dataclass
class RiskCfg:
    cooldown_min: float = 30.0        # wait after a stop-out before re-arming
    trend_window_min: int = 60        # trend filter look-back
    trend_max_pct: float = 1.2        # don't (re)start the grid if price moved more than this in the window
    max_daily_loss_usd: float = 12.0  # flatten and halt until 00:00 UTC once the day is down this much
    leverage: int = 3                 # cross leverage set on the coin in live mode


@dataclass
class FeeCfg:
    maker_pct: float = 0.015          # Hyperliquid base tier
    taker_pct: float = 0.045
    stop_slippage_pct: float = 0.10   # assumed slippage on the market exit at a stop-out


@dataclass
class PaperCfg:
    start_equity: float = 250.0
    fill_rule: str = "through"        # "through": a trade must print beyond our price; "touch": at or beyond


@dataclass
class AppCfg:
    mode: str = "paper"               # "paper" or "live"
    api_url: str = "https://api.hyperliquid.xyz"
    ws_url: str = "wss://api.hyperliquid.xyz/ws"
    data_dir: str = "data"
    status_port: int = 8795
    live_poll_s: float = 3.0
    grid: GridCfg = field(default_factory=GridCfg)
    risk: RiskCfg = field(default_factory=RiskCfg)
    fees: FeeCfg = field(default_factory=FeeCfg)
    paper: PaperCfg = field(default_factory=PaperCfg)
    base_dir: str = "."


def _fill(obj, data: dict, where: str):
    known = {f.name: f for f in fields(obj)}
    for k, v in data.items():
        if k not in known:
            raise ValueError(f"unknown config key {where}{k}")
        cur = getattr(obj, k)
        if is_dataclass(cur):
            if not isinstance(v, dict):
                raise ValueError(f"{where}{k} must be a table")
            _fill(cur, v, f"{where}{k}.")
        else:
            setattr(obj, k, type(cur)(v) if not isinstance(cur, bool) else bool(v))
    return obj


def validate(cfg: AppCfg) -> AppCfg:
    g, r = cfg.grid, cfg.risk
    if cfg.mode not in ("paper", "live"):
        raise ValueError('mode must be "paper" or "live"')
    if not 1 <= g.levels_per_side <= 40:
        raise ValueError("grid.levels_per_side must be 1..40")
    if g.spacing_pct <= 2 * cfg.fees.maker_pct:
        raise ValueError(f"grid.spacing_pct {g.spacing_pct} must exceed two maker fees "
                         f"({2 * cfg.fees.maker_pct:.3f}%), or every round trip loses money")
    if g.order_usd < HL_MIN_NOTIONAL:
        raise ValueError(f"grid.order_usd must be at least ${HL_MIN_NOTIONAL:.0f} (Hyperliquid minimum)")
    if g.stop_beyond_levels <= 0:
        raise ValueError("grid.stop_beyond_levels must be > 0")
    if cfg.paper.fill_rule not in ("through", "touch"):
        raise ValueError('paper.fill_rule must be "through" or "touch"')
    if r.leverage < 1:
        raise ValueError("risk.leverage must be >= 1")
    g.coin = g.coin.strip().upper() if not g.coin.startswith("k") else g.coin.strip()
    return cfg


def load_config(path: str | None) -> AppCfg:
    cfg = AppCfg()
    if path and Path(path).exists():
        with open(path, "rb") as f:
            _fill(cfg, tomllib.load(f), "")
        cfg.base_dir = str(Path(path).resolve().parent)
    validate(cfg)
    if cfg.data_dir and not Path(cfg.data_dir).is_absolute():
        cfg.data_dir = str(Path(cfg.base_dir) / cfg.data_dir)
    return cfg
