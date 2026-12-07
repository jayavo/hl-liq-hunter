"""Config: TOML file -> dataclasses. Unknown keys are rejected so typos show up."""
from __future__ import annotations

import os
from dataclasses import dataclass, field, fields, is_dataclass
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib

LIVE_PHRASE = "I_UNDERSTAND"


@dataclass
class MarketsCfg:
    countries: list[str] = field(default_factory=lambda: ["GB", "IE"])
    market_types: list[str] = field(default_factory=lambda: ["WIN"])
    event_type_id: str = "7"          # 7 = horse racing, 4339 = greyhounds
    min_runners: int = 5
    max_markets: int = 3              # markets watched at once (the ones closest to the off)
    min_matched: float = 20000.0      # skip thin markets (ignored when the key hides matched volume)


@dataclass
class StrategyCfg:
    window_start_s: int = 600         # start watching 10 min before the scheduled off
    entry_stop_s: int = 90            # no new trades in the last 90 s
    exit_before_off_s: int = 45       # close everything 45 s before the off: never go in-play
    min_price: float = 2.0
    max_price: float = 8.0
    max_spread_ticks: int = 1
    lookback_s: float = 20.0
    momentum_ticks: int = 2           # price must have moved this many ticks over the lookback
    wom_min: float = 0.25             # weight of money must agree (-1..1)
    min_level_size: float = 50.0      # money needed at the best price to enter
    target_ticks: int = 2
    stop_ticks: int = 2
    max_hold_s: float = 90.0
    cooldown_s: float = 30.0
    max_trades_per_market: int = 6


@dataclass
class RiskCfg:
    stake: float = 5.0                # back stake, or lay stake, per trade (GBP)
    max_liability: float = 40.0       # biggest loss a lay entry could have if never closed
    max_open_trades: int = 3
    daily_loss_limit: float = 25.0    # stop opening trades for the day after this loss
    min_stake: float = 1.0            # Betfair's minimum; smaller green-up bets are skipped live
    exit_slippage_ticks: int = 3      # how far the bot will chase the price to get out


@dataclass
class PaperCfg:
    fill: str = "through"             # passive orders fill only once the price trades through them


@dataclass
class AppCfg:
    mode: str = "paper"               # paper | live
    data_dir: str = "data"
    status_port: int = 8797
    poll_s: float = 1.0
    commission: float = 0.05          # on net market winnings (Betfair UK base rate)
    markets: MarketsCfg = field(default_factory=MarketsCfg)
    strategy: StrategyCfg = field(default_factory=StrategyCfg)
    risk: RiskCfg = field(default_factory=RiskCfg)
    paper: PaperCfg = field(default_factory=PaperCfg)
    app_key: str = ""
    username: str = ""
    password: str = ""
    cert_file: str = ""
    key_file: str = ""
    live_ok: bool = False
    telegram_token: str = ""
    telegram_chat: str = ""

    @property
    def live(self) -> bool:
        return self.mode == "live" and self.live_ok

    @property
    def has_login(self) -> bool:
        return bool(self.app_key and self.username and self.password)


def _fill(obj, data: dict, where: str):
    known = {f.name for f in fields(obj)}
    for k, v in data.items():
        if k not in known:
            raise ValueError(f"unknown key '{k}' in [{where or 'top level'}]")
        cur = getattr(obj, k)
        if is_dataclass(cur):
            if not isinstance(v, dict):
                raise ValueError(f"[{k}] must be a table")
            _fill(cur, v, f"{where}.{k}" if where else k)
        else:
            setattr(obj, k, v)


def _read_env(path: Path) -> dict:
    out = {}
    if path.exists():
        for line in path.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def load_config(path: str | None) -> AppCfg:
    cfg = AppCfg()
    base = Path(".")
    if path and Path(path).exists():
        base = Path(path).resolve().parent
        with open(path, "rb") as f:
            _fill(cfg, tomllib.load(f), "")
    env = {**_read_env(base / ".env"), **{k: v for k, v in os.environ.items() if v}}
    cfg.app_key = env.get("BF_APP_KEY", "")
    cfg.username = env.get("BF_USERNAME", "")
    cfg.password = env.get("BF_PASSWORD", "")
    cfg.live_ok = env.get("LIVE_TRADING", "") == LIVE_PHRASE
    cfg.telegram_token = env.get("TELEGRAM_BOT_TOKEN", "")
    cfg.telegram_chat = env.get("TELEGRAM_CHAT_ID", "")
    certs = base / "certs"
    crt, key = certs / "client-2048.crt", certs / "client-2048.key"
    if crt.exists() and key.exists():
        cfg.cert_file, cfg.key_file = str(crt), str(key)
    if not Path(cfg.data_dir).is_absolute():
        cfg.data_dir = str(base / cfg.data_dir)
    _check(cfg)
    return cfg


def _check(cfg: AppCfg) -> None:
    s, r = cfg.strategy, cfg.risk
    if cfg.mode not in ("paper", "live"):
        raise ValueError('mode must be "paper" or "live"')
    if cfg.paper.fill not in ("through", "touch"):
        raise ValueError('[paper] fill must be "through" or "touch"')
    if not s.window_start_s > s.entry_stop_s > s.exit_before_off_s >= 5:
        raise ValueError("[strategy] needs window_start_s > entry_stop_s > exit_before_off_s >= 5")
    if not 1.01 <= s.min_price < s.max_price <= 1000:
        raise ValueError("[strategy] min_price/max_price out of range")
    if s.target_ticks < 1 or s.stop_ticks < 1:
        raise ValueError("[strategy] target_ticks and stop_ticks must be >= 1")
    if r.stake < r.min_stake:
        raise ValueError(f"[risk] stake must be at least the Betfair minimum ({r.min_stake})")
    if not 0 <= cfg.commission < 0.2:
        raise ValueError("commission is a fraction, e.g. 0.05 for 5%")
