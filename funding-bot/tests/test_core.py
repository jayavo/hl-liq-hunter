import asyncio
import time

import pytest

from fundbot.config import AppCfg, load_config
from fundbot.demo import FakeInfo
from fundbot.engine import Engine, RingHandler
from fundbot.ledger import Ledger, Position
from fundbot.market import apr, build_pairs, round_down, spread_pct, walk
from fundbot.strategy import (Candidate, breakeven_hours, exit_reason, expected_rate, hedge_stop_px,
                              round_trip_cost_pct, screen, short_liq_px, should_rotate, slot_notional)

H = 3_600_000


def test_apr_baseline():
    # Hyperliquid's interest component 0.00125%/h is ~10.95% APR
    assert apr(0.0000125) == pytest.approx(10.95, abs=0.01)


def test_build_pairs_matches_u_tokens_and_rejects_price_mismatch():
    perp_meta = {"universe": [{"name": "BTC", "szDecimals": 5, "maxLeverage": 40},
                              {"name": "PEPE", "szDecimals": 0, "maxLeverage": 10},
                              {"name": "OLD", "szDecimals": 0, "maxLeverage": 3, "isDelisted": True}]}
    perp_ctx = [{"funding": "0.0001", "markPx": "90000", "oraclePx": "90010", "openInterest": "100", "dayNtlVlm": "1"},
                {"funding": "0.0002", "markPx": "0.00001", "oraclePx": "0.00001", "openInterest": "1", "dayNtlVlm": "1"},
                {"funding": "0.01", "markPx": "1", "oraclePx": "1", "openInterest": "1", "dayNtlVlm": "1"}]
    spot_meta = {"tokens": [{"name": "USDC", "index": 0, "szDecimals": 8}, {"name": "UBTC", "index": 1, "szDecimals": 5},
                            {"name": "PEPE", "index": 2, "szDecimals": 0}, {"name": "OLD", "index": 3, "szDecimals": 0}],
                 "universe": [{"name": "@142", "tokens": [1, 0], "index": 142},
                              {"name": "@7", "tokens": [2, 0], "index": 7},   # different PEPE, priced 100x off
                              {"name": "@8", "tokens": [3, 0], "index": 8}]}
    spot_ctx = [{"coin": "@142", "midPx": "90050", "dayNtlVlm": "5000000"}, {"coin": "@7", "midPx": "0.001", "dayNtlVlm": "1"},
                {"coin": "@8", "midPx": "1", "dayNtlVlm": "1"}]
    pairs = build_pairs(perp_meta, perp_ctx, spot_meta, spot_ctx)
    assert list(pairs) == ["BTC"]
    b = pairs["BTC"]
    assert b.spot_name == "@142" and b.spot_token == "UBTC" and b.oi_usd == pytest.approx(9_001_000)
    assert b.now_apr == pytest.approx(87.6)


def test_walk_and_spread():
    book = {"levels": [[{"px": "99", "sz": "1"}], [{"px": "101", "sz": "1"}, {"px": "102", "sz": "10"}]]}
    assert walk(book["levels"][1], 50) == 101
    assert 101 < walk(book["levels"][1], 305) < 102
    assert walk(book["levels"][1], 1e6) is None
    assert spread_pct(book) == pytest.approx(2.0)
    assert round_down(1.239, 2) == 1.23


def test_expected_rate_is_conservative():
    now = 100 * H
    hist = [(now - k * H, 0.0001) for k in range(1, 72)]
    assert expected_rate(hist, 0.0005, now) == pytest.approx(0.0001)   # spike now -> plan on the average
    assert expected_rate(hist, 0.00005, now) == pytest.approx(0.00005)  # fading now -> plan on now
    assert expected_rate(hist, -0.0001, now) <= 0


def test_costs_breakeven_and_liquidation():
    cfg = AppCfg()
    cost = round_trip_cost_pct(cfg, 0.05, 0.02)
    assert cost == pytest.approx(0.30)
    assert breakeven_hours(cost, 0.0001) == pytest.approx(30)       # 0.01%/h pays 0.30% in 30h
    liq = short_liq_px(100, 2, 10)
    assert liq == pytest.approx(145)
    assert hedge_stop_px(100, 2, 10, 0.7) == pytest.approx(131.5)
    # 3 slots of $250 at 2x: each slot $83.33 = n + n/2 -> n = 55.56
    assert slot_notional(cfg, 250) == pytest.approx(55.555, abs=0.01)


def test_exit_rules():
    cfg = AppCfg()
    assert exit_reason(cfg, 1, 0.0, 100, 145, 131) is None                  # too early for a funding exit
    assert exit_reason(cfg, 60, 0.0, 100, 145, 131).startswith("funding faded")
    assert exit_reason(cfg, 60, 0.0001, 100, 145, 131) is None
    assert exit_reason(cfg, 1, 0.0001, 132, 145, 131) == "hedge stop"
    assert exit_reason(cfg, 1, 0.0001, 100, 105, 200) == "near liquidation"


def test_rotation_needs_big_gap():
    cfg = AppCfg()
    from fundbot.demo import COINS  # noqa: F401
    p = type("P", (), {})()
    best = Candidate(p, exp_rate=0.0001 + 50 / 100 / 8760, a24=None, a72=None, cost_pct=0.3)
    assert should_rotate(cfg, 0.0001, 60, best)
    assert not should_rotate(cfg, 0.0001, 2, best)                       # min hold
    best.exp_rate = 0.0001 + 15 / 100 / 8760
    assert not should_rotate(cfg, 0.0001, 60, best)


def test_ledger_round_trip(tmp_path):
    L = Ledger(start=1000, cash=1000)
    pos = Position(coin="X", spot_name="@1", qty=10, spot_entry=10, perp_entry=10.01, margin=50.05, lev=2,
                   liq_px=14, stop_px=13, opened=time.time(), fees=0.1, exp_apr=20)
    L.open(pos, str(tmp_path))
    assert L.cash == pytest.approx(1000 - 100 - 50.05 - 0.1)
    L.add_funding("X", 1, 0.0001, 0.01, str(tmp_path))
    # price rallies 20%: spot +20, short -20 -> hedged
    rec = L.close("X", 12, 12.01, 0.12, "test", str(tmp_path))
    assert rec["pnl"] == pytest.approx(0.01 - 0.1 - 0.12, abs=1e-9)
    assert L.cash == pytest.approx(1000 + rec["pnl"])
    L.save(str(tmp_path))
    assert Ledger.load(str(tmp_path), 5).cash == pytest.approx(L.cash)


def test_config_rejects_typos(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text('[entry]\nmin_aprr = 5\n')
    with pytest.raises(ValueError):
        load_config(str(p))
    p.write_text('mode = "live"\n[capital]\nleverage = 3\n')
    c = load_config(str(p))
    assert c.mode == "live" and c.capital.leverage == 3


def test_live_mode_without_confirm_stays_paper(monkeypatch, tmp_path):
    from fundbot.engine import make_executor
    cfg = AppCfg(mode="live", data_dir=str(tmp_path))
    monkeypatch.delenv("FUNDBOT_CONFIRM_LIVE", raising=False)
    ex, warn = make_executor(cfg)
    assert ex.mode == "paper" and "CONFIRM" in warn


async def test_engine_end_to_end_with_demo_data(tmp_path):
    cfg = AppCfg(data_dir=str(tmp_path))
    cfg.capital.start_usd = 3000
    eng = Engine(cfg, RingHandler(), demo=True, info=FakeInfo())
    await eng.cycle()
    snap = eng.snapshot()
    assert snap["pairs"] == 7                       # XRP/DOGE have no spot market; FARTCOIN via alias
    opened = snap["positions"]
    assert 1 <= len(opened) <= 3
    assert all(c["coin"] not in ("XRP", "DOGE") for c in snap["cands"])
    eq0 = eng.equity()
    assert eq0 == pytest.approx(3000, rel=0.01)     # only fees + spreads lost on entry
    # pretend each pair was opened 3 hours ago: the next cycle must collect 2-3 funding payments each
    for p in eng.ledger.positions.values():
        p.opened -= 3 * 3600
        p.last_funding_ms -= 3 * H
    await eng.cycle()
    assert all(p.payments >= 2 for p in eng.ledger.positions.values())
    assert eng.ledger.funding_total > 0
    await eng.control("closeall")
    assert not eng.ledger.positions and eng.paused
    assert eng.ledger.cash == pytest.approx(eng.equity())
