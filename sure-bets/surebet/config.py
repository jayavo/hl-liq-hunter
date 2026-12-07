"""Config: TOML file -> dataclasses. Unknown keys are rejected so typos show up."""
from __future__ import annotations

import os
from dataclasses import dataclass, field, fields, is_dataclass
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib

DEFAULT_SPORTS = [
    "soccer_epl", "soccer_efl_champ", "soccer_uefa_champs_league", "soccer_spain_la_liga",
    "soccer_germany_bundesliga", "soccer_italy_serie_a", "basketball_nba", "icehockey_nhl",
    "americanfootball_nfl",
]

# Commission on net winnings. Betfair's UK base rate is 5% (lower with discounts), Smarkets 2%.
DEFAULT_COMMISSION = {
    "betfair_ex_uk": 0.05, "betfair_ex_eu": 0.05, "betfair_ex_au": 0.05,
    "smarkets": 0.02, "matchbook": 0.02,
}
EXCHANGES = set(DEFAULT_COMMISSION)


@dataclass
class ApiCfg:
    regions: list[str] = field(default_factory=lambda: ["uk"])
    markets: list[str] = field(default_factory=lambda: ["h2h"])
    sports: list[str] = field(default_factory=lambda: list(DEFAULT_SPORTS))
    monthly_credits: int = 500
    quota_reset_day: int = 1
    reserve_credits: int = 10
    min_interval_s: int = 60
    max_interval_s: int = 6 * 3600


@dataclass
class FilterCfg:
    my_books: list[str] = field(default_factory=list)
    exclude_books: list[str] = field(default_factory=list)
    min_profit_pct: float = 0.3
    suspicious_pct: float = 10.0
    max_quote_age_s: int = 900
    include_live: bool = False
    include_lay: bool = True
    hours_ahead: float = 72.0


@dataclass
class StakeCfg:
    total: float = 100.0
    round_to: float = 1.0


@dataclass
class AlertCfg:
    telegram: bool = True
    min_profit_pct: float = 1.0


@dataclass
class AppCfg:
    data_dir: str = "data"
    status_port: int = 8791
    api: ApiCfg = field(default_factory=ApiCfg)
    filter: FilterCfg = field(default_factory=FilterCfg)
    stake: StakeCfg = field(default_factory=StakeCfg)
    alerts: AlertCfg = field(default_factory=AlertCfg)
    commission: dict[str, float] = field(default_factory=lambda: dict(DEFAULT_COMMISSION))
    api_key: str = ""
    telegram_token: str = ""
    telegram_chat: str = ""

    def comm(self, book: str) -> float:
        return float(self.commission.get(book, 0.0))

    def is_exchange(self, book: str) -> bool:
        return book in EXCHANGES or book in self.commission

    def book_ok(self, book: str) -> bool:
        if book in self.filter.exclude_books:
            return False
        return not self.filter.my_books or book in self.filter.my_books


def _fill(obj, data: dict, where: str):
    known = {f.name: f for f in fields(obj)}
    for k, v in data.items():
        if k not in known:
            raise ValueError(f"unknown key '{k}' in [{where}]")
        cur = getattr(obj, k)
        if is_dataclass(cur):
            if not isinstance(v, dict):
                raise ValueError(f"[{where}.{k}] must be a table")
            _fill(cur, v, f"{where}.{k}" if where else k)
        elif k == "commission":
            merged = dict(DEFAULT_COMMISSION)
            merged.update({str(b): float(r) for b, r in v.items()})
            setattr(obj, k, merged)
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
    env = {**_read_env(base / ".env"), **os.environ}
    cfg.api_key = env.get("ODDS_API_KEY", "")
    cfg.telegram_token = env.get("TELEGRAM_BOT_TOKEN", "")
    cfg.telegram_chat = env.get("TELEGRAM_CHAT_ID", "")
    if not Path(cfg.data_dir).is_absolute():
        cfg.data_dir = str(base / cfg.data_dir)
    if not cfg.api.markets or not cfg.api.regions:
        raise ValueError("[api] markets and regions must not be empty")
    bad = set(cfg.api.markets) - {"h2h", "totals", "spreads"}
    if bad:
        raise ValueError(f"[api] markets supports h2h, totals, spreads (not {sorted(bad)})")
    if not 1 <= cfg.api.quota_reset_day <= 28:
        raise ValueError("[api] quota_reset_day must be 1-28")
    return cfg
