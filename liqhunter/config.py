"""Configuration: config.toml for settings, environment for secrets.

Secrets (never put these in config.toml or git):
  HL_SECRET_KEY        private key of the API (agent) wallet that signs orders
  HL_ACCOUNT_ADDRESS   address of the main account the agent trades for
"""
from __future__ import annotations

import os
try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10 (Ubuntu 22.04)
    import tomli as tomllib
from dataclasses import dataclass, field, fields, is_dataclass
from pathlib import Path

MAINNET_API = "https://api.hyperliquid.xyz"
TESTNET_API = "https://api.hyperliquid-testnet.xyz"


@dataclass
class NetworkCfg:
    testnet: bool = False
    api_url: str = ""          # override; empty = pick from testnet flag
    ws_url: str = ""
    # Hyperliquid REST budget is about 1200 weight/min per IP. Stay well under it.
    weight_budget_per_min: int = 800

    def resolved_api(self) -> str:
        return self.api_url or (TESTNET_API if self.testnet else MAINNET_API)

    def resolved_ws(self) -> str:
        if self.ws_url:
            return self.ws_url
        return self.resolved_api().replace("https://", "wss://") + "/ws"


@dataclass
class ScannerCfg:
    coins: list[str] = field(default_factory=lambda: ["BTC", "ETH", "SOL", "HYPE", "XRP", "DOGE", "SUI", "FARTCOIN"])
    max_tracked_addresses: int = 4000
    min_position_usd: float = 50_000      # ignore small positions
    refresh_near_sec: float = 20          # positions within near_pct of liq
    refresh_far_sec: float = 300
    near_pct: float = 3.0
    seed_from_leaderboard: bool = True
    leaderboard_url: str = "https://stats-data.hyperliquid.xyz/Mainnet/leaderboard"
    leaderboard_top_n: int = 1500


@dataclass
class StrategyCfg:
    """Fade-the-exhausted-cascade strategy (the 'liquidation desk' spec).

    Never enter into a running cascade: wait until the cluster has burned
    (burn >= min_burn) AND the liquidation rate has cooled (rate <= rate_cool_ratio * peak),
    then fade the move.
    """
    mmr: float = 0.005                    # maintenance margin rate used in LIQ MATH / leverage stack
    band_pct: float = 1.0                 # width of a liquidation band (cluster) in % of price
    max_distance_pct: float = 6.0         # only look for clusters within this distance of mark
    depth_range_pct: float = 2.0          # book depth = $ resting within +-this % of mid
    min_cluster_usd: float = 2_000_000
    min_pull: float = 0.5                 # arm a cluster once pull reaches this
    min_burn: float = 0.80
    rate_cool_ratio: float = 0.25         # rate must fall to <= 25% of the cascade's peak
    rate_window_sec: int = 60             # liquidations-per-minute window
    cascade_idle_sec: int = 180           # no liqs for this long ends the cascade (skip)
    pull_away_pct: float = 2.0            # price moving this far away from an armed cluster = pulled
    # sizing: size = equity * risk_pct * tier
    risk_pct: float = 2.0
    tier_low: float = 0.5                 # burn < tier_burn_split
    tier_mid: float = 1.0
    tier_high: float = 1.5                # cluster >= tier_high_cluster_usd
    tier_burn_split: float = 0.85
    tier_high_cluster_usd: float = 20_000_000
    # True: size is margin, so notional = size x leverage. On a $250 account 2% is $5, which is
    # under Hyperliquid's $10 minimum order unless it is treated as margin.
    size_is_margin: bool = True
    # exits
    take_profit_pct: float = 1.2
    stop_loss_pct: float = 0.6
    max_hold_sec: int = 900


@dataclass
class RiskCfg:
    max_notional_per_trade_usd: float = 250   # hard cap regardless of sizing formula
    min_notional_usd: float = 11              # Hyperliquid minimum order value is $10
    max_open_positions: int = 2
    leverage: int = 5
    max_daily_loss_usd: float = 50
    coin_cooldown_sec: int = 300
    kill_switch_file: str = "data/KILL"        # touch this file to flatten and halt


@dataclass
class ScalpCfg:
    """Micro-scalper (paper only). See liqhunter/scalper.py."""
    enabled: bool = True
    coins: list[str] = field(default_factory=lambda: ["BTC", "ETH", "SOL", "HYPE"])
    paper_balance_usd: float = 250
    notional_usd: float = 1000            # $100 margin at 10x
    target_net_usd: float = 1.30          # ~GBP 1 after fees
    stop_net_usd: float = 1.60            # stop distance in $ of price move (~0.16% on $1000)
    breakeven_frac: float = 0.6           # move stop to breakeven at 60% of the way to target
    max_spread_pct: float = 0.03          # skip when the spread is wide (fees + slippage eat it)
    max_hold_sec: int = 120
    entry_timeout_sec: int = 8
    cooldown_sec: int = 15
    max_open: int = 2
    book_levels: int = 5
    min_imbalance: float = 0.30
    flow_window_sec: int = 10
    min_flow_usd: float = 25_000
    min_flow_ratio: float = 0.50
    ema_sec: float = 30
    maker_fee_pct: float = 0.015
    taker_fee_pct: float = 0.045
    max_daily_loss_usd: float = 40
    min_equity_usd: float = 150


@dataclass
class ExecCfg:
    mode: str = "paper"                   # "paper" or "live"
    slippage_pct: float = 0.5             # max slippage for IOC market orders
    taker_fee_pct: float = 0.045
    paper_balance_usd: float = 250


@dataclass
class AppCfg:
    network: NetworkCfg = field(default_factory=NetworkCfg)
    scanner: ScannerCfg = field(default_factory=ScannerCfg)
    strategy: StrategyCfg = field(default_factory=StrategyCfg)
    risk: RiskCfg = field(default_factory=RiskCfg)
    execution: ExecCfg = field(default_factory=ExecCfg)
    scalper: ScalpCfg = field(default_factory=ScalpCfg)
    data_dir: str = "data"
    # "normal" = the post's careful rules. "aggressive" = big size, high leverage, looser entry.
    # Aggressive can lose most of the account quickly; test it in paper mode first.
    profile: str = "normal"
    status_port: int = 8787               # local-only status API used by `liqhunter tui --attach`

    # secrets, loaded from env only
    secret_key: str = field(default="", repr=False)
    account_address: str = ""

    @property
    def live(self) -> bool:
        return self.execution.mode == "live"


def _merge(obj, data: dict):
    for f in fields(obj):
        if f.name not in data:
            continue
        cur = getattr(obj, f.name)
        if is_dataclass(cur):
            _merge(cur, data[f.name])
        else:
            setattr(obj, f.name, data[f.name])
    unknown = set(data) - {f.name for f in fields(obj)}
    if unknown:
        raise ValueError(f"unknown config keys in [{type(obj).__name__}]: {sorted(unknown)}")


AGGRESSIVE = {
    "strategy": {"risk_pct": 20.0, "min_burn": 0.70, "rate_cool_ratio": 0.35, "min_pull": 0.3,
                 "min_cluster_usd": 1_000_000, "take_profit_pct": 3.0, "stop_loss_pct": 1.2,
                 "max_hold_sec": 1800, "size_is_margin": True},
    "risk": {"leverage": 20, "max_open_positions": 3, "max_notional_per_trade_usd": 20_000,
             "coin_cooldown_sec": 120},
}


def apply_profile(cfg: AppCfg) -> None:
    if cfg.profile == "aggressive":
        for section, vals in AGGRESSIVE.items():
            for k, v in vals.items():
                setattr(getattr(cfg, section), k, v)
        # daily loss limit: 60% of the starting paper balance
        cfg.risk.max_daily_loss_usd = max(cfg.risk.max_daily_loss_usd, 0.6 * cfg.execution.paper_balance_usd)


def load_config(path: str | os.PathLike | None = None) -> AppCfg:
    cfg = AppCfg()
    if path and Path(path).exists():
        with open(path, "rb") as fh:
            _merge(cfg, tomllib.load(fh))
    cfg.secret_key = os.environ.get("HL_SECRET_KEY", "")
    cfg.account_address = os.environ.get("HL_ACCOUNT_ADDRESS", "")
    if os.environ.get("LIQHUNTER_MODE"):
        cfg.execution.mode = os.environ["LIQHUNTER_MODE"]
    if os.environ.get("LIQHUNTER_PROFILE"):
        cfg.profile = os.environ["LIQHUNTER_PROFILE"]
    apply_profile(cfg)
    validate(cfg)
    return cfg


def validate(cfg: AppCfg) -> None:
    if cfg.execution.mode not in ("paper", "live"):
        raise ValueError("execution.mode must be 'paper' or 'live'")
    if cfg.live:
        if not cfg.secret_key or not cfg.account_address:
            raise ValueError("live mode needs HL_SECRET_KEY and HL_ACCOUNT_ADDRESS in the environment")
        if os.environ.get("LIQHUNTER_CONFIRM_LIVE") != "yes":
            raise ValueError("live mode also needs LIQHUNTER_CONFIRM_LIVE=yes (safety latch)")
    if cfg.profile not in ("normal", "aggressive"):
        raise ValueError("profile must be 'normal' or 'aggressive'")
    if cfg.live and cfg.profile == "aggressive" and os.environ.get("LIQHUNTER_CONFIRM_AGGRESSIVE") != "yes":
        raise ValueError("aggressive profile in live mode also needs LIQHUNTER_CONFIRM_AGGRESSIVE=yes")
    r = cfg.risk
    if r.max_notional_per_trade_usd <= 0 or r.max_open_positions < 1 or r.leverage < 1:
        raise ValueError("risk limits must be positive")
    if cfg.strategy.stop_loss_pct <= 0:
        raise ValueError("stop_loss_pct must be > 0 (every trade needs a stop)")
