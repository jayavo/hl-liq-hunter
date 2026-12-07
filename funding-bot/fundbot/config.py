"""Config: TOML file -> dataclasses. Unknown keys are rejected so typos show up."""
from __future__ import annotations

import os
from dataclasses import dataclass, field, fields, is_dataclass
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib


@dataclass
class CapitalCfg:
    start_usd: float = 250.0         # paper bankroll (live: read from the account)
    max_positions: int = 3           # capital is split evenly into this many slots
    leverage: int = 2                # short-perp leverage; 2x = half the notional sits as perp margin
    min_leg_usd: float = 12.0        # Hyperliquid's minimum order is $10 per leg
    max_pct_spot_volume: float = 0.5  # never be more than this % of the spot pair's 24h volume


@dataclass
class EntryCfg:
    min_apr: float = 10.0            # expected funding APR (blend of 24h and 3d average) needed to enter
    min_now_apr: float = 5.0         # and the current hour must still pay at least this
    max_breakeven_h: float = 240.0   # round-trip fees + spread must be earned back within this many hours
    min_spot_volume_usd: float = 300_000
    min_open_interest_usd: float = 1_000_000
    max_price_gap_pct: float = 2.0   # spot vs perp price sanity check when pairing tokens
    max_spread_pct: float = 0.30     # skip if either book's spread is wider than this


@dataclass
class ExitCfg:
    min_hold_h: float = 48.0         # don't churn: hold at least this long (except safety exits)
    exit_apr: float = 3.0            # leave when the recent average funding falls below this APR
    window_h: int = 8                # ... measured over this many hours
    rotate_margin_apr: float = 20.0  # swap a position for a better coin only if it pays this much more
    hedge_stop_frac: float = 0.7     # exchange stop on the short at this fraction of the way to liquidation
    min_liq_dist_pct: float = 10.0   # close both legs if the short gets this close to liquidation


@dataclass
class FeeCfg:
    spot_taker_pct: float = 0.070    # Hyperliquid tier 0
    perp_taker_pct: float = 0.045
    slippage_pct: float = 0.5        # max slippage allowed on live IOC orders


@dataclass
class ScanCfg:
    cycle_s: int = 60
    history_every_s: int = 600
    history_top_n: int = 12          # fetch funding history for this many top-paying coins
    coins: list = field(default_factory=list)      # empty = every coin that has both spot and perp
    exclude: list = field(default_factory=list)
    spot_alias: dict = field(default_factory=lambda: {"FARTCOIN": "UFART"})  # perp coin -> spot token name


@dataclass
class AppCfg:
    mode: str = "paper"
    data_dir: str = "data"
    status_port: int = 8793
    api_url: str = "https://api.hyperliquid.xyz"
    capital: CapitalCfg = field(default_factory=CapitalCfg)
    entry: EntryCfg = field(default_factory=EntryCfg)
    exit: ExitCfg = field(default_factory=ExitCfg)
    fees: FeeCfg = field(default_factory=FeeCfg)
    scan: ScanCfg = field(default_factory=ScanCfg)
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
            setattr(obj, k, bool(v) if isinstance(cur, bool) else type(cur)(v))
    return obj


def load_config(path: str | None) -> AppCfg:
    cfg = AppCfg()
    if path and Path(path).exists():
        with open(path, "rb") as f:
            _fill(cfg, tomllib.load(f), "")
        cfg.base_dir = str(Path(path).resolve().parent)
    if os.environ.get("FUNDBOT_MODE"):
        cfg.mode = os.environ["FUNDBOT_MODE"]
    cfg.mode = cfg.mode.lower().strip()
    if cfg.mode not in ("paper", "live"):
        raise ValueError("mode must be 'paper' or 'live'")
    c = cfg.capital
    if c.max_positions < 1 or not (1 <= c.leverage <= 10):
        raise ValueError("capital.max_positions must be >= 1 and capital.leverage 1..10")
    if not (0 < cfg.exit.hedge_stop_frac < 1):
        raise ValueError("exit.hedge_stop_frac must be between 0 and 1")
    if cfg.data_dir and not Path(cfg.data_dir).is_absolute():
        cfg.data_dir = str(Path(cfg.base_dir) / cfg.data_dir)
    return cfg
