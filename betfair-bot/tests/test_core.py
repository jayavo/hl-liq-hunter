import time

import pytest

from bfbot import ticks
from bfbot.broker import Order, PaperBroker
from bfbot.config import AppCfg, load_config
from bfbot.ledger import Ledger
from bfbot.market import Market, Runner, apply_book
from bfbot.trader import Trader, green_order, green_value, position


def test_ladder():
    assert len(ticks.PRICES) == 350
    assert ticks.add(2.0, -1) == 1.99 and ticks.add(2.0, 1) == 2.02
    assert ticks.add(3.95, 2) == 4.1
    assert ticks.between(4.0, 4.5) == 5
    assert ticks.valid(3.35) and not ticks.valid(3.33)
    assert ticks.add(1.01, -5) == 1.01 and ticks.add(1000, 3) == 1000


def test_green_up_math():
    back = Order("m", 1, "BACK", 5.0, 10)
    back.add_fill(10, 5.0)
    w, lo = position([back])
    assert (w, lo) == (40.0, -10.0)
    side, px, st = green_order(w, lo, 4.6, 4.7)
    assert side == "LAY" and px == 4.7
    lay = Order("m", 1, "LAY", 4.7, st)
    lay.add_fill(round(st, 2), 4.7)
    w2, lo2 = position([back, lay])
    assert abs(w2 - lo2) < 0.05 and w2 > 0          # locked in a profit whatever happens
    assert abs(green_value(w, lo, 4.6, 4.7) - lo2) < 0.05


def _market(back=5.0, lay=5.1, bsz=100, lsz=100, start_in=300):
    r = Runner(1, "Horse A", back=[(back, bsz), (ticks.add(back, -1), 200)], lay=[(lay, lsz), (ticks.add(lay, 1), 200)])
    return Market("1.1", "12:00 Test", "Test", time.time() + start_in, {1: r})


async def test_paper_fok_and_passive_fill():
    b = PaperBroker("through")
    m = _market(bsz=3)
    o = Order("1.1", 1, "BACK", 5.0, 5, fok=True)
    await b.place(o, m)
    assert o.matched == 0 and o.status == "done"          # not enough at 5.0: killed
    o = Order("1.1", 1, "BACK", 4.9, 5, fok=True)
    await b.place(o, m)
    assert o.matched == 5 and 4.9 <= o.avg <= 5.0         # walked into the next level
    lay = Order("1.1", 1, "LAY", 4.8, 5)
    await b.place(lay, m)
    assert lay.status == "open" and lay.matched == 0
    m.runners[1].back = [(4.8, 50)]
    m.runners[1].lay = [(4.9, 50)]
    await b.sync({"1.1": m})
    assert lay.matched == 0                                # only touched: "through" needs it to pass
    m.runners[1].back = [(4.7, 50)]
    m.runners[1].lay = [(4.8, 50)]
    await b.sync({"1.1": m})
    assert lay.status == "done" and lay.matched == 5 and lay.avg == 4.8


async def test_orders_lapse_at_off():
    b = PaperBroker()
    m = _market()
    lay = Order("1.1", 1, "LAY", 4.8, 5)
    await b.place(lay, m)
    m.inplay = True
    await b.sync({"1.1": m})
    assert lay.status == "cancelled"


def _cfg(tmp_path):
    c = AppCfg()
    c.data_dir = str(tmp_path)
    c.strategy.lookback_s = 10
    c.strategy.min_level_size = 10
    return c


def _shorten(m, now, steps=4):
    r = m.runners[1]
    for i in range(steps):           # price shortening, backers' money dominant
        bb = ticks.add(5.0, -i)
        r.back, r.lay = [(bb, 40)], [(ticks.add(bb, 1), 200)]
        r.hist.append((now - 12 + i * 4, r.mid))


async def test_trader_back_then_target(tmp_path):
    cfg = _cfg(tmp_path)
    tr = Trader(cfg, PaperBroker())
    now = time.time()
    m = _market()
    _shorten(m, now)
    await tr.step(m, now, True)
    assert len(tr.open) == 1
    t = next(iter(tr.open.values()))
    assert t.side == "BACK" and t.entry == m.runners[1].best_back and t.target == ticks.add(t.entry, -2)
    r = m.runners[1]
    r.back, r.lay = [(ticks.add(t.target, -1), 50)], [(t.target, 50)]
    await tr.broker.sync({m.id: m})
    await tr.step(m, now + 1, False)
    assert not tr.open and tr.closed[0].reason == "target"
    w, lo = tr.closed[0].pnl()
    assert w > 0 and lo > 0


async def test_trader_stop_and_off_exit(tmp_path):
    cfg = _cfg(tmp_path)
    tr = Trader(cfg, PaperBroker())
    now = time.time()
    m = _market()
    _shorten(m, now)
    await tr.step(m, now, True)
    t = next(iter(tr.open.values()))
    r = m.runners[1]
    r.back, r.lay = [(ticks.add(t.entry, 1), 100)], [(ticks.add(t.entry, 2), 100)]   # drifted 2 ticks
    await tr.step(m, now + 1, True)
    assert not tr.open and tr.closed[0].reason == "stop"
    w, lo = tr.closed[0].pnl()
    assert w < 0 and lo < 0 and abs(w - lo) < 0.05

    tr2 = Trader(cfg, PaperBroker())
    m2 = _market()
    _shorten(m2, now)
    await tr2.step(m2, now, True)
    m2.start = now + 30                                   # inside exit_before_off_s
    await tr2.step(m2, now + 1, True)
    assert not tr2.open and tr2.closed[0].reason == "off soon"


async def test_no_entries_late_or_wide(tmp_path):
    cfg = _cfg(tmp_path)
    tr = Trader(cfg, PaperBroker())
    now = time.time()
    m = _market(start_in=60)                              # inside entry_stop_s
    _shorten(m, now)
    await tr.step(m, now, True)
    assert not tr.open
    m = _market(start_in=300)
    _shorten(m, now)
    m.runners[1].lay = [(ticks.add(m.runners[1].best_back, 3), 100)]   # 3-tick spread
    await tr.step(m, now, True)
    assert not tr.open


def test_ledger_commission(tmp_path):
    led = Ledger(str(tmp_path), 0.05)

    class T:
        market_id, market, sel, runner, side, stake, entry, target, reason = "1.1", "x", 1, "A", "BACK", 5, 5, 4.8, "target"
        opened, closed, orders = 0, 1, []

        def __init__(self, w, lo, sel=1):
            self.w, self.lo, self.sel = w, lo, sel

        def pnl(self):
            return self.w, self.lo

    led.add_trade(T(1.0, 1.0), "paper")
    led.add_trade(T(-0.4, -0.4, sel=2), "paper")
    res = led.settle("1.1", winner=1)
    assert res["gross"] == pytest.approx(0.6) and res["commission"] == 0.03 and res["net"] == pytest.approx(0.57)
    assert led.today["trades"] == 2 and led.today["wins"] == 1 and led.today["losses"] == 1
    led2 = Ledger(str(tmp_path), 0.05)                    # totals survive a restart
    assert led2.total["net"] == pytest.approx(0.57)


def test_apply_book_delayed():
    m = Market("1.1", "x", "x", time.time() + 100, {})
    apply_book(m, {"status": "OPEN", "inplay": False, "isMarketDataDelayed": True, "totalMatched": 0,
                   "runners": [{"selectionId": 5, "status": "ACTIVE",
                                "ex": {"availableToBack": [{"price": 3.0, "size": 10}],
                                       "availableToLay": [{"price": 3.05, "size": 20}]}}]})
    r = m.runners[5]
    assert m.delayed and m.total_matched is None and r.spread == 1 and r.wom == pytest.approx(1 / 3)


def test_config_and_live_latch(tmp_path, monkeypatch):
    for k in ("LIVE_TRADING", "BF_APP_KEY", "BF_USERNAME", "BF_PASSWORD"):
        monkeypatch.delenv(k, raising=False)
    p = tmp_path / "config.toml"
    p.write_text('mode = "live"\n[risk]\nstake = 2.0\n')
    (tmp_path / ".env").write_text("BF_APP_KEY=abc\nBF_USERNAME=u\nBF_PASSWORD=p\n")
    c = load_config(str(p))
    assert c.mode == "live" and not c.live and c.has_login and c.risk.stake == 2.0
    (tmp_path / ".env").write_text("BF_APP_KEY=abc\nLIVE_TRADING=I_UNDERSTAND\n")
    assert load_config(str(p)).live
    p.write_text("[risk]\nstak = 2\n")
    with pytest.raises(ValueError):
        load_config(str(p))
    p.write_text("[risk]\nstake = 0.5\n")
    with pytest.raises(ValueError):
        load_config(str(p))


async def test_wider_spread_alone_is_not_a_stop(tmp_path):
    cfg = _cfg(tmp_path)
    tr = Trader(cfg, PaperBroker())
    now = time.time()
    m = _market()
    _shorten(m, now)
    await tr.step(m, now, True)
    t = next(iter(tr.open.values()))
    r = m.runners[1]
    r.back, r.lay = [(t.entry, 100)], [(ticks.add(t.entry, 2), 100)]
    await tr.step(m, now + 1, True)
    assert t.id in tr.open and t.state == "open"
