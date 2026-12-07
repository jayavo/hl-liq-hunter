"""Config: TOML file -> dataclasses. Unknown keys are rejected so typos show up."""
from __future__ import annotations

from dataclasses import dataclass, field, fields, is_dataclass
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib


@dataclass
class ScanCfg:
    catalog_every_s: int = 300
    quote_every_s: int = 20
    max_books_per_cycle: int = 40
    screen_gross_max: float = 1.03
    max_days_to_close: int = 400


@dataclass
class MatchCfg:
    min_score: float = 0.62
    max_close_gap_days: float = 10
    pairs_file: str = "pairs.toml"
    auto_trade_unconfirmed: bool = True


@dataclass
class FeeCfg:
    kalshi_taker_rate: float = 0.07
    poly_taker_rate: float = 0.05
    gas_and_transfer_usd: float = 0.0


@dataclass
class PaperCfg:
    bankroll_usd: float = 315.0
    max_per_arb_pct: float = 10.0
    min_edge_pct: float = 1.5
    min_apr_pct: float = 10.0
    min_contracts: int = 5


@dataclass
class AppCfg:
    data_dir: str = "data"
    status_port: int = 8790
    scan: ScanCfg = field(default_factory=ScanCfg)
    match: MatchCfg = field(default_factory=MatchCfg)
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


def load_config(path: str | None) -> AppCfg:
    cfg = AppCfg()
    if path and Path(path).exists():
        with open(path, "rb") as f:
            _fill(cfg, tomllib.load(f), "")
        cfg.base_dir = str(Path(path).resolve().parent)
    p = cfg.paper
    if not (0 < p.max_per_arb_pct <= 100):
        raise ValueError("paper.max_per_arb_pct must be in (0, 100]")
    if cfg.data_dir and not Path(cfg.data_dir).is_absolute():
        cfg.data_dir = str(Path(cfg.base_dir) / cfg.data_dir)
    return cfg


def resolve(cfg: AppCfg, rel: str) -> Path:
    p = Path(rel)
    return p if p.is_absolute() else Path(cfg.base_dir) / p


def load_pairs(cfg: AppCfg) -> tuple[list[dict], set[tuple[str, str]]]:
    """Returns (confirmed pairs, blocked (slug, ticker) set)."""
    path = resolve(cfg, cfg.match.pairs_file)
    if not path.exists():
        return [], set()
    with open(path, "rb") as f:
        d = tomllib.load(f)
    pairs = [dict(poly_slug=p["poly_slug"], kalshi_ticker=p["kalshi_ticker"], invert=bool(p.get("invert", False)))
             for p in d.get("pair", [])]
    blocked = {(b["poly_slug"], b["kalshi_ticker"]) for b in d.get("block", [])}
    return pairs, blocked
