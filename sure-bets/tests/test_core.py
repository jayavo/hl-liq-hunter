import asyncio
import random
import time
from datetime import datetime, timezone

import pytest

from surebet.arb import back_arb, back_lay_arb, eff_odds, outcome_table
from surebet.config import AppCfg, load_config
from surebet.demo import make_events
from surebet.engine import Engine, RingHandler, fmt_arb
from surebet.oddsapi import next_reset, pace_interval
from surebet.scanner import find_arbs


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def ev(books, start_in=7200, home="A", away="B", eid="e1"):
    now = time.time()
    return {"id": eid, "sport_key": "soccer_epl", "sport_title": "EPL", "commence_time": iso(now + start_in),
            "home_team": home, "away_team": away,
            "bookmakers": [{"key": k, "last_update": iso(now - 30), "markets": mk} for k, mk in books.items()]}


def h2h(*pairs):
    return {"key": "h2h", "outcomes": [{"name": n, "price": p} for n, p in pairs]}


def cfg(**kw):
    c = AppCfg()
    c.stake.round_to = 0
    c.filter.min_profit_pct = 0.0
    for k, v in kw.items():
        setattr(c.filter, k, v)
    return c


# ---------------------------------------------------------------- math
def test_two_way_textbook():
    a = back_arb([("A", "x", 2.10, 0), ("B", "y", 2.10, 0)], 100)
    assert a.inverse_sum == pytest.approx(2 / 2.1)
    assert a.profit == pytest.approx(5.0, abs=0.01)
    assert [lg.stake for lg in a.legs] == pytest.approx([50, 50])


def test_three_way_equal_returns():
    a = back_arb([("H", "x", 3.0, 0), ("D", "y", 3.6, 0), ("A", "z", 4.2, 0)], 100)
    rets = [lg.returns for lg in a.legs]
    assert max(rets) - min(rets) < 0.05
    assert a.profit > 0


def test_no_arb_when_overround():
    a = back_arb([("A", "x", 1.90, 0), ("B", "y", 1.90, 0)], 100)
    assert a.profit < 0 and a.inverse_sum > 1


def test_commission_kills_thin_arb():
    assert back_arb([("A", "x", 2.02, 0), ("B", "y", 2.02, 0)], 100).profit > 0
    assert back_arb([("A", "x", 2.02, 0), ("B", "ex", 2.02, 0.05)], 100).profit < 0
    assert eff_odds(3.0, 0.05) == pytest.approx(2.9)


def test_rounding_keeps_worst_case_honest():
    a = back_arb([("A", "x", 2.15, 0), ("B", "y", 2.05, 0)], 100, step=1)
    assert all(lg.stake == int(lg.stake) for lg in a.legs)
    assert a.profit == pytest.approx(min(lg.returns for lg in a.legs) - a.outlay)


def test_back_lay_matched_both_ways():
    # back 3.2 at a bookie, lay 3.0 on Betfair at 5%
    a = back_lay_arb("A", "bk", 3.2, 0, "bf", 3.0, 0.05, 100)
    win, lose = [p for _, p in outcome_table(a)]
    assert win == pytest.approx(lose, abs=0.02)
    assert a.profit > 0
    back, lay = a.legs
    assert back.stake + lay.liability == pytest.approx(100, abs=0.05)


def test_back_lay_not_arb_when_lay_higher():
    assert back_lay_arb("A", "bk", 3.0, 0, "bf", 3.1, 0.02, 100).profit < 0


# ---------------------------------------------------------------- scanner
def test_finds_cross_book_arb_and_picks_best_prices():
    e = ev({"x": [h2h(("A", 2.15), ("B", 1.80))], "y": [h2h(("A", 1.80), ("B", 2.10))], "z": [h2h(("A", 2.0), ("B", 1.9))]})
    opps, st = find_arbs([e], cfg())
    assert len(opps) == 1
    o = opps[0]
    assert {(lg["outcome"], lg["book"]) for lg in o["legs"]} == {("A", "x"), ("B", "y")}
    assert o["pct"] > 0 and st["books"] == 3


def test_does_not_mix_two_way_and_three_way():
    e = ev({"x": [h2h(("A", 2.6), ("Draw", 3.3), ("B", 2.9))], "y": [h2h(("A", 2.6), ("Draw", 3.4), ("B", 2.8))],
            "w": [h2h(("A", 9.0), ("B", 9.0))]})  # a 2-way listing must not be used for a 3-way match
    opps, _ = find_arbs([e], cfg(min_profit_pct=-50))
    assert opps and all(lg["book"] != "w" for o in opps for lg in o["legs"])
    assert len(opps[0]["legs"]) == 3


def test_skips_started_stale_far_and_excluded():
    good = {"x": [h2h(("A", 2.2), ("B", 1.8))], "y": [h2h(("A", 1.8), ("B", 2.2))]}
    assert not find_arbs([ev(good, start_in=-60)], cfg())[0]
    assert not find_arbs([ev(good, start_in=200 * 3600)], cfg())[0]
    e = ev(good)
    for b in e["bookmakers"]:
        b["last_update"] = iso(time.time() - 5000)
    assert not find_arbs([e], cfg())[0]
    assert not find_arbs([ev(good)], cfg(exclude_books=["y"]))[0]
    assert find_arbs([ev(good)], cfg(my_books=["x", "y"]))[0]


def test_totals_grouped_by_line():
    t = lambda pts: {"key": "totals", "outcomes": [{"name": "Over", "price": pts[0], "point": 2.5}, {"name": "Under", "price": pts[1], "point": 2.5},
                                                  {"name": "Over", "price": 1.5, "point": 3.5}, {"name": "Under", "price": 2.4, "point": 3.5}]}
    e = ev({"x": [t((2.15, 1.7))], "y": [t((1.7, 2.1))]})
    opps, _ = find_arbs([e], cfg())
    assert len(opps) == 1 and opps[0]["market"] == "totals" and opps[0]["line"] == "2.5"


def test_spreads_pair_home_and_away_lines():
    s = lambda hp, h, a: {"key": "spreads", "outcomes": [{"name": "A", "price": h, "point": hp}, {"name": "B", "price": a, "point": -hp}]}
    e = ev({"x": [s(-1.5, 2.2, 1.7)], "y": [s(-1.5, 1.7, 2.15)], "z": [s(-2.5, 9, 9)]})
    opps, _ = find_arbs([e], cfg())
    assert len(opps) == 1 and opps[0]["line"] == "-1.5"


def test_back_lay_from_exchange():
    lay = {"key": "h2h_lay", "outcomes": [{"name": "A", "price": 2.9}, {"name": "B", "price": 1.6}]}
    e = ev({"bk": [h2h(("A", 3.2), ("B", 1.4))], "betfair_ex_uk": [h2h(("A", 2.86), ("B", 1.58)), lay]})
    opps, _ = find_arbs([e], cfg())
    lays = [o for o in opps if o["kind"] == "lay"]
    assert lays and lays[0]["legs"][0]["book"] == "bk" and lays[0]["legs"][1]["kind"] == "lay"
    assert "LAY" in fmt_arb(lays[0])


def test_suspicious_flag_sorts_last():
    e1 = ev({"x": [h2h(("A", 4.0), ("B", 1.8))], "y": [h2h(("A", 1.8), ("B", 2.2))]}, eid="big")
    e2 = ev({"x": [h2h(("A", 2.1), ("B", 1.8))], "y": [h2h(("A", 1.8), ("B", 2.1))]}, eid="small")
    opps, _ = find_arbs([e1, e2], cfg())
    assert opps[-1]["suspicious"] and not opps[0]["suspicious"]


# ---------------------------------------------------------------- budget
def test_pacing_spreads_credits_to_reset():
    now = datetime(2026, 12, 7, tzinfo=timezone.utc).timestamp()
    reset = next_reset(now, 1)
    assert datetime.fromtimestamp(reset, timezone.utc).month == 1
    iv = pace_interval(250, 1, now, 1, 10, 60, 10**9)
    assert iv == pytest.approx((reset - now) / 240)
    assert pace_interval(5, 1, now, 1, 10, 60, 10**9) >= reset - now   # out of credits: wait for reset
    assert pace_interval(None, 1, now, 1, 10, 60, 999) == 60


def test_config_example_loads(tmp_path):
    import shutil
    from pathlib import Path
    src = Path(__file__).parent.parent / "config.example.toml"
    shutil.copy(src, tmp_path / "config.toml")
    (tmp_path / ".env").write_text("ODDS_API_KEY=abc\n")
    c = load_config(str(tmp_path / "config.toml"))
    assert c.api_key == "abc" and c.comm("smarkets") == 0.02 and c.comm("williamhill") == 0
    (tmp_path / "bad.toml").write_text("[api]\nregion = ['uk']\n")
    with pytest.raises(ValueError):
        load_config(str(tmp_path / "bad.toml"))


# ---------------------------------------------------------------- engine (demo, no network)
async def test_demo_engine_scans_and_snapshots(tmp_path):
    c = AppCfg()
    c.data_dir = str(tmp_path)
    c.filter.min_profit_pct = -5
    eng = Engine(c, RingHandler(), demo=True)
    for _ in range(4):
        await eng.scan_one()
    snap = eng.snapshot()
    assert snap["stats"]["calls"] == 4 and snap["opps"]
    assert (tmp_path / "arbs.csv").exists()


def test_demo_events_shape():
    evs = make_events("soccer_epl", random.Random(1))
    assert evs and all(len(b["markets"][0]["outcomes"]) == 3 for b in evs[0]["bookmakers"])
