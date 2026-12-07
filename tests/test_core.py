import asyncio
import time

import pytest

from liqhunter import liqmath as lm
from liqhunter.config import AppCfg, StrategyCfg, validate
from liqhunter.engine import Engine, RingHandler
from liqhunter.strategy import Strategy
from liqhunter.tracker import LiqEvent, TrackedPos, Tracker


# ---------------- the desk's published examples ----------------

def test_liq_price_examples():
    assert lm.liq_price(241.24, 20, "long") == pytest.approx(230.38, abs=0.01)
    assert lm.liq_price(39.506, 20, "short") == pytest.approx(41.284, abs=0.001)


def test_pull_example():
    # SOL at 06:37: 41.7 / (3.44 * 6.02) = 2.01
    assert lm.pull(41.7e6, 3.44, 6.02e6) == pytest.approx(2.01, abs=0.01)


def test_burn_and_gate_example():
    b = lm.burn(36.9e6, 41.7e6)
    assert b == pytest.approx(0.88, abs=0.005)
    ok, _ = lm.gate(b, rate=25, peak_rate=100)
    assert ok
    assert not lm.gate(b, rate=26, peak_rate=100)[0]       # still running hot
    assert not lm.gate(0.79, rate=1, peak_rate=100)[0]     # not burned enough


def test_size_example():
    tier = lm.size_tier(0.88, 41.7e6)
    assert tier == 1.5
    assert lm.position_size(2094.82, 2, tier) == pytest.approx(62.84, abs=0.01)
    assert lm.size_tier(0.82, 41.7e6) == 0.5
    assert lm.size_tier(0.9, 5e6) == 1.0


def test_rounding():
    assert lm.round_size(1.23456, 2) == 1.23
    assert lm.round_price(97123.456, 5) == 97123
    assert lm.round_price(1.234567, 0) == 1.2346
    assert lm.round_price(0.00123456, 0) == 0.001235


def test_densest_band():
    mark = 100.0
    liqs = [(97.0, 1e6), (97.4, 2e6), (97.8, 1e6), (92.0, 3e6), (103.0, 5e5), (101.0, 1e5)]
    b = lm.densest_band(liqs, mark, "long", band_pct=1.0, max_distance_pct=10)
    assert b.usd == 4e6 and b.lo == 97.0 and b.hi == 97.8
    s = lm.densest_band(liqs, mark, "short", band_pct=1.0, max_distance_pct=10)
    assert s.usd == 5e5


# ---------------- tracker ----------------

def test_tracker_ingest_and_liquidation():
    t = Tracker(["SOL"], min_usd=10_000, max_addrs=100, near_pct=3, near_sec=10, far_sec=100)
    state = {"assetPositions": [{"position": {"coin": "SOL", "szi": "1000", "entryPx": "240",
                                              "liquidationPx": "228", "leverage": {"value": 20}}},
                                {"position": {"coin": "BTC", "szi": "1", "entryPx": "1", "liquidationPx": "1"}}]}
    t.apply_state("0xABC", state, {"SOL": 235.0})
    assert t.n_positions == 1
    assert t.on_mark("SOL", 229.0) == []
    evs = t.on_mark("SOL", 227.9)
    assert len(evs) == 1 and evs[0].side == "long" and evs[0].usd == pytest.approx(228_000)
    assert t.n_positions == 0


# ---------------- strategy state machine ----------------

def _pos(i, liq, usd, side="long"):
    return TrackedPos(f"0x{i}", "SOL", side, usd / liq, liq, liq, usd, 20, time.time())


def test_fade_only_after_cascade_exhausts():
    cfg = StrategyCfg(min_cluster_usd=1e6, min_pull=0.1, rate_window_sec=60)
    st = Strategy(cfg, cooldown_sec=60)
    tr = Tracker(["SOL"], 0, 100, 3, 10, 100)
    for i in range(10):
        tr.insert(_pos(i, 97.0 + i * 0.05, 5e5))       # $5M long band at ~97.2
    t0 = 1_000_000.0
    assert st.tick("SOL", 100.0, 5e6, tr.liqs("SOL"), 250, t0) == []
    assert st.watch("SOL", "long").state == "armed"
    # flush: price falls through the band, liquidations fire
    sigs = []
    for k, px in enumerate([98.0, 97.4, 97.1, 96.9]):
        now = t0 + 1 + k
        for ev in tr.on_mark("SOL", px, now):
            st.on_liq(ev)
        sigs += st.tick("SOL", px, 5e6, tr.liqs("SOL"), 250, now)
    w = st.watch("SOL", "long")
    assert w.state == "cascade" and sigs == []          # never into a running cascade
    assert lm.burn(w.liquidated, w.cluster_usd) >= 0.8
    # rate cools after the 60s window rolls past the burst
    sigs = st.tick("SOL", 96.9, 5e6, tr.liqs("SOL"), 250, t0 + 70)
    assert len(sigs) == 1 and sigs[0].is_buy             # fade the long flush = buy
    assert st.outcomes["fades"] == 1
    assert "PASS" in sigs[0].trace.gate


def test_pulled_when_price_runs_away():
    cfg = StrategyCfg(min_cluster_usd=1e6, min_pull=0.1, pull_away_pct=2.0)
    st = Strategy(cfg, cooldown_sec=60)
    liqs = [(97.0 + i * 0.05, 5e5) for i in range(10)]
    st.tick("SOL", 100.0, 5e6, liqs, 250, 1.0)
    assert st.watch("SOL", "long").state == "armed"
    st.tick("SOL", 103.0, 5e6, liqs, 250, 2.0)
    assert st.outcomes["pulled"] == 1


def test_skip_when_cascade_stalls():
    cfg = StrategyCfg(min_cluster_usd=1e6, min_pull=0.1, cascade_idle_sec=100)
    st = Strategy(cfg, cooldown_sec=60)
    liqs = [(97.0 + i * 0.05, 5e5) for i in range(10)]
    st.tick("SOL", 100.0, 5e6, liqs, 250, 1.0)
    st.on_liq(LiqEvent(2.0, "SOL", "long", 97.4, 1e6, "0x1"))   # only 20% burned
    st.tick("SOL", 97.5, 5e6, liqs[2:], 250, 3.0)
    st.tick("SOL", 97.5, 5e6, liqs[2:], 250, 200.0)
    assert st.outcomes["skips"] == 1


# ---------------- config safety ----------------

def test_live_requires_secrets_and_latch(monkeypatch):
    cfg = AppCfg()
    cfg.execution.mode = "live"
    with pytest.raises(ValueError):
        validate(cfg)
    cfg.secret_key, cfg.account_address = "0x" + "1" * 64, "0x" + "2" * 40
    monkeypatch.delenv("LIQHUNTER_CONFIRM_LIVE", raising=False)
    with pytest.raises(ValueError, match="LATCH|latch"):
        validate(cfg)


# ---------------- end-to-end in demo mode ----------------

async def test_engine_paper_round_trip(tmp_path):
    cfg = AppCfg()
    cfg.data_dir = str(tmp_path)
    cfg.scanner.coins = ["SOL"]
    cfg.strategy.min_cluster_usd = 1e6
    cfg.strategy.min_pull = 0.1
    cfg.status_port = 0
    eng = Engine(cfg, RingHandler(), demo=True)
    m = eng.markets["SOL"]
    m.sz_decimals = 2
    m.set_book([(99.9, 2e4)], [(100.1, 2e4)], 2.0)
    for i in range(10):
        eng.tracker.insert(_pos(i, 97.0 + i * 0.05, 5e5))
    t0 = time.time()
    eng.on_mark("SOL", 100.0, t0)
    await eng.tick(t0)
    for k, px in enumerate([98.0, 97.4, 97.1, 96.9]):
        eng.on_mark("SOL", px, t0 + 1 + k)
        await eng.tick(t0 + 1 + k)
    assert not eng.positions
    eng.on_mark("SOL", 96.9, t0 + 70)
    await eng.tick(t0 + 70)
    assert "SOL" in eng.positions and eng.positions["SOL"].is_long
    pos = eng.positions["SOL"]
    # size = $250 * 2% * tier 1.0 = $5 margin x 5x leverage = ~$25 notional
    assert pos.size * pos.entry == pytest.approx(25, rel=0.05)
    eng.on_mark("SOL", pos.tp * 1.001, t0 + 80)
    await eng.tick(t0 + 80)
    assert not eng.positions
    st = eng.ledger.stats("paper")
    assert st["trades"] == 1 and st["pnl_all"] > 0
    snap = eng.snapshot()
    assert snap["outcomes"]["fades"] == 1 and snap["wallet"]["trades"] == 1


def test_aggressive_profile(tmp_path, monkeypatch):
    from liqhunter.config import load_config
    p = tmp_path / "c.toml"
    p.write_text('profile = "aggressive"\n')
    cfg = load_config(p)
    assert cfg.risk.leverage == 20 and cfg.strategy.risk_pct == 20 and cfg.strategy.stop_loss_pct > 0
    assert cfg.execution.mode == "paper"
    monkeypatch.setenv("HL_SECRET_KEY", "x"); monkeypatch.setenv("HL_ACCOUNT_ADDRESS", "0xabc")
    monkeypatch.setenv("LIQHUNTER_MODE", "live"); monkeypatch.setenv("LIQHUNTER_CONFIRM_LIVE", "yes")
    import pytest
    with pytest.raises(ValueError):
        load_config(p)


def test_scalper_round_trip(tmp_path):
    from liqhunter.config import ScalpCfg
    from liqhunter.ledger import Ledger
    from liqhunter.market import Markets
    from liqhunter.scalper import Scalper
    cfg = ScalpCfg(coins=["BTC"], min_flow_usd=1000)
    mk = Markets(); m = mk.get_or_add("BTC"); m.sz_decimals = 5
    m.set_book([(100_000.0, 5.0)] * 5, [(100_010.0, 1.0)] * 5, 2.0)
    led = Ledger(tmp_path / "t.db")
    s = Scalper(cfg, mk, led)
    now = 1_000_000.0
    s.tick(now)                       # seeds the EMA
    m.set_book([(100_050.0, 5.0)] * 5, [(100_060.0, 1.0)] * 5, 2.0)
    for i in range(5):
        s.on_trade("BTC", True, 100_060.0, 0.1, now + 1)
    s.tick(now + 1)
    assert s.orders["BTC"].kind == "entry" and s.orders["BTC"].is_long
    s.on_trade("BTC", False, 100_049.0, 0.01, now + 2)   # prints through our bid -> filled
    assert "BTC" in s.pos
    tp = s.orders["BTC"].px
    s.on_trade("BTC", True, tp + 1, 0.01, now + 3)        # prints through our TP -> closed
    st = led.stats("scalp")
    assert st["trades"] == 1 and abs(st["pnl_all"] - cfg.target_net_usd) < 0.05
