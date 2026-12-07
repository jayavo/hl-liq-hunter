import asyncio
import json
import math

import pytest

from hlgrid.config import AppCfg, load_config, validate
from hlgrid.engine import Engine, RingHandler
from hlgrid.grid import Book, Grid, backtest, round_price, round_size


def mk(center=100.0, n=3, spacing=1.0, unit=1.0):
    return Grid(center, spacing, n, unit, 1.0, sz_dec=2)


def test_levels_and_initial_orders():
    g = mk()
    assert len(g.levels) == 7 and g.levels[3] == 100.0
    assert g.levels[4] == pytest.approx(101.0) and g.levels[2] == pytest.approx(99.01, abs=0.01)
    assert g.desired() == {0: "B", 1: "B", 2: "B", 4: "S", 5: "S", 6: "S"}
    assert g.units == 0
    assert g.lower_stop == pytest.approx(100 / 1.01 ** 4)
    assert g.upper_stop == pytest.approx(100 * 1.01 ** 4)


def test_buy_fill_moves_gap_and_puts_sell_above():
    g = mk()
    fills = g.cross(98.9)                    # through the first buy at 99.01
    assert [(i, s) for i, s, _ in fills] == [(2, "B")]
    g.on_fill(2, "B")
    assert g.units == 1
    d = g.desired()
    assert d[3] == "S" and 2 not in d       # sell now rests at the old centre, one spacing up
    assert g.cross(99.5) == []
    assert [(i, s) for i, s, _ in g.cross(100.2)] == [(3, "S")]


def test_through_vs_touch():
    g = mk()
    lv = g.levels[2]
    assert g.cross(lv) == []
    assert [(i, s) for i, s, _ in g.cross(lv, touch=True)] == [(2, "B")]


def test_gap_down_fills_in_order_and_caps_inventory():
    g = mk()
    fills = g.cross(50)
    assert [i for i, _, _ in fills] == [2, 1, 0]
    for i, s, _ in fills:
        g.on_fill(i, s)
    assert g.units == 3 and g.desired() == {i: "S" for i in range(1, 7)}
    assert g.breached(50) == "below range"
    assert g.breached(100) is None


def test_out_of_order_fill_ignored_and_set_units():
    g = mk()
    assert not g.on_fill(5, "B")
    g.set_units(-2)
    assert g.gap == 5 and g.units == -2
    g.set_units(99)
    assert g.gap == 0


def test_round_trip_economics():
    g = mk(center=100, spacing=0.35, unit=0.2)
    assert g.trip_profit(0.015) == pytest.approx(0.2 * 100 * (0.35 - 0.03) / 100)
    worst = g.worst_stop_loss(0.015, 0.045, 0.1)
    assert worst > g.trip_profit(0.015) * 3          # one stop costs many trips


def test_book_avg_cost_realised_and_fees():
    b = Book()
    b.fill(True, 1, 100, 0.015)
    b.fill(True, 1, 98, 0.015)
    assert b.pos == 2 and b.avg == pytest.approx(99)
    pnl = b.fill(False, 1, 101, 0.015)
    assert pnl == pytest.approx(2) and b.pos == 1 and b.avg == pytest.approx(99)
    b.fill(False, 2, 100, 0.015)                     # flips short 1 @ 100
    assert b.pos == -1 and b.avg == 100 and b.realised == pytest.approx(3)
    assert b.fees == pytest.approx((100 + 98 + 101 + 200) * 0.015 / 100)
    assert b.upnl(99) == pytest.approx(1)


def test_rounding():
    assert round_size(0.123456, 4) == 0.1234
    assert round_price(3123.456, 4) == 3123.5
    assert round_price(0.0123456, 0) == 0.012346


def test_config_validation(tmp_path):
    cfg = AppCfg()
    cfg.grid.spacing_pct = 0.02
    with pytest.raises(ValueError):
        validate(cfg)
    p = tmp_path / "c.toml"
    p.write_text('[grid]\ncoin = "sol"\norder_usd = 9\n')
    with pytest.raises(ValueError):
        load_config(str(p))
    p.write_text('[grid]\ncoin = "sol"\n[risk]\nbogus = 1\n')
    with pytest.raises(ValueError):
        load_config(str(p))
    p.write_text('[grid]\ncoin = "sol"\n')
    assert load_config(str(p)).grid.coin == "SOL"


def candles(prices, t0=0):
    out = []
    for i, (o, h, l, c) in enumerate(prices):
        out.append(dict(t=t0 + i * 60_000, o=str(o), h=str(h), l=str(l), c=str(c)))
    return out


def test_backtest_chop_makes_money_trend_loses():
    cfg = AppCfg()
    cfg.risk.trend_window_min = 5
    flat = [(100, 100, 100, 100)] * 10
    chop = [(100, 100.5, 99.3, 100), (100, 100.8, 99.5, 100.1)] * 50
    r = backtest(candles(flat + chop), "X", 2, cfg.grid, cfg.risk, cfg.fees)
    assert r.trips > 20 and r.stops == 0 and r.net > 0
    trend = [(100 - i * 0.3, 100 - i * 0.3, 100 - (i + 1) * 0.3, 100 - (i + 1) * 0.3) for i in range(40)]
    r2 = backtest(candles(flat + trend), "X", 2, cfg.grid, cfg.risk, cfg.fees)
    assert r2.stops >= 1 and r2.net < 0 and r2.final_pos == 0


async def test_engine_paper_cycle(tmp_path):
    cfg = AppCfg()
    cfg.data_dir = str(tmp_path)
    cfg.risk.trend_window_min = 3
    cfg.grid.levels_per_side = 3
    eng = Engine(cfg, RingHandler(), demo=True)
    eng.sz_dec = 4
    for i in range(5):
        eng.add_close(i * 60_000, 2000.0)
    eng.on_book({"levels": [[{"px": "1999.9"}], [{"px": "2000.1"}]]})
    eng.last_data = 1e18
    await eng._tick()
    assert eng.phase == "running" and eng.grid is not None
    g = eng.grid
    await eng.on_trades([{"px": str(g.levels[2] - 0.5)}])
    assert eng.book.pos == pytest.approx(g.unit) and eng.stats["fills"] == 1
    await eng.on_trades([{"px": str(g.levels[3] + 0.5)}])
    assert eng.book.pos == 0 and eng.stats["trips"] == 1 and eng.stats["grid_profit"] > 0
    # crash through the bottom: three buys then a stop-out that flattens
    await eng.on_trades([{"px": str(g.lower_stop - 1)}])
    assert eng.grid is None and eng.phase == "cooldown" and eng.book.pos == 0 and eng.stats["stops"] == 1
    assert eng.fills[-1]["kind"] == "stop"
    # state survives a restart
    eng.save()
    eng2 = Engine(cfg, RingHandler(), demo=True)
    assert eng2.stats["trips"] == 1 and eng2.book.realised == pytest.approx(eng.book.realised)
    snap = eng.snapshot()
    json.dumps(snap)


async def test_trend_filter_blocks_start(tmp_path):
    cfg = AppCfg()
    cfg.data_dir = str(tmp_path)
    cfg.risk.trend_window_min = 3
    eng = Engine(cfg, RingHandler(), demo=True)
    for i in range(5):
        eng.add_close(i * 60_000, 2000.0)
    eng.on_book({"levels": [[{"px": "2059.9"}], [{"px": "2060.1"}]]})   # +3% move
    await eng._tick()
    assert eng.grid is None and "trending" in eng.reason


async def test_daily_loss_halts(tmp_path):
    cfg = AppCfg()
    cfg.data_dir = str(tmp_path)
    eng = Engine(cfg, RingHandler(), demo=True)
    eng.on_book({"levels": [[{"px": "100"}], [{"px": "100"}]]})
    eng.book.realised = -50
    await eng._tick()
    assert eng.phase == "halted"
