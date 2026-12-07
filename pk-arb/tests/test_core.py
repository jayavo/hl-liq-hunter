import asyncio
import time

from pkarb.arb import complement, kalshi_fee, poly_fee, walk
from pkarb.config import AppCfg
from pkarb.engine import Engine, RingHandler
from pkarb.ledger import Ledger, Position
from pkarb.matcher import Mkt, match_markets, numbers, tokens


def test_kalshi_fee_rounds_up_to_cent():
    assert kalshi_fee(10, 0.5) == 0.18          # 0.175 -> 0.18
    assert kalshi_fee(1, 0.5) == 0.02           # 0.0175 -> 0.02
    assert kalshi_fee(100, 0.5) == 1.75


def test_poly_fee():
    assert poly_fee(100, 0.5, 0.05) == 1.25


def test_complement():
    assert complement([(0.42, 13), (0.40, 5)]) == [(0.58, 13), (0.6, 5)]


def test_walk_finds_arb_and_stops_when_edge_gone():
    poly_yes = [(0.40, 50), (0.45, 100)]
    kalshi_no = [(0.50, 30), (0.56, 100)]
    f = walk("PY_KN", poly_yes, kalshi_no, budget=1000, k_rate=0.07, p_rate=0.05, min_edge_pct=0.0)
    # 0.40+0.50 pays; 0.40+0.56 still < 1 after fees; 0.45+0.56 > 1 -> stop
    assert 30 <= f.contracts <= 50
    assert f.profit > 0
    assert abs(f.cost - (f.poly_cost + f.kalshi_cost + f.poly_fee + f.kalshi_fee)) < 1e-9


def test_walk_respects_budget_and_no_arb():
    f = walk("PY_KN", [(0.40, 1000)], [(0.50, 1000)], budget=20, k_rate=0.07, p_rate=0.05, min_edge_pct=0)
    assert f.cost <= 20.05 and f.contracts == 21
    g = walk("PY_KN", [(0.52, 100)], [(0.49, 100)], budget=100, k_rate=0.07, p_rate=0.05, min_edge_pct=0)
    assert g.contracts == 0


def test_tokens_and_numbers():
    assert "btc" in tokens("Will Bitcoin hit $100k?")
    assert numbers("above $150,000 on Dec 31, 2026") == {"150000", "31", "2026"}


def _m(venue, key, text, days=30):
    return Mkt(venue, key, text, time.time() + days * 86400, yes_token="t" if venue == "poly" else "")


def test_matcher_pairs_same_question_and_rejects_different_threshold():
    poly = [_m("poly", "p1", "Will Bitcoin be above $150,000 on December 31, 2026?"),
            _m("poly", "p2", "Will the Chiefs win Super Bowl LXI?")]
    kal = [_m("kalshi", "K1", "Bitcoin price on Dec 31, 2026 above $150,000"),
           _m("kalshi", "K2", "Bitcoin price on Dec 31, 2026 above $120,000"),
           _m("kalshi", "K3", "Super Bowl LXI champion Kansas City Chiefs")]
    ms = {m.poly.key: m for m in match_markets(poly, kal, 0.4, 10)}
    assert ms["p1"].kalshi.key == "K1"
    assert ms["p2"].kalshi.key == "K3"


def test_matcher_respects_close_gap_and_confirmed():
    poly = [_m("poly", "p1", "Will the Fed cut rates in December 2026?", 10)]
    kal = [_m("kalshi", "K1", "Fed cut rates December 2026", 60)]
    assert match_markets(poly, kal, 0.3, 10) == []
    ms = match_markets(poly, kal, 0.3, 10, confirmed=[dict(poly_slug="p1", kalshi_ticker="K1", invert=True)])
    assert ms[0].confirmed and ms[0].invert


def test_ledger_settles(tmp_path):
    L = Ledger.load(tmp_path / "l.json", 100)
    L.add(Position("1", "m", "p", "k", "PY_KN", 10, 9.5, 0.2, 5.2, 50, time.time(), time.time() - 1, True))
    assert L.cash == 90.5 and L.locked == 9.5
    done = L.settle_due()
    assert len(done) == 1 and abs(L.cash - 100.5) < 1e-9 and abs(L.realised - 0.5) < 1e-9
    assert Ledger.load(tmp_path / "l.json", 100).cash == L.cash


async def test_demo_engine_cycle(tmp_path):
    from pkarb.demo import FakeFeeds
    cfg = AppCfg(data_dir=str(tmp_path))
    cfg.match.min_score = 0.3
    eng = Engine(cfg, RingHandler())
    eng.feeds = FakeFeeds()
    await eng.refresh_catalog()
    assert len(eng.matches) >= 8
    for _ in range(20):
        await eng.cycle()
    snap = eng.snapshot()
    assert snap["counts"]["matches"] == len(eng.matches)
    assert snap["opps"]
    assert eng.ledger.cash + eng.ledger.locked <= cfg.paper.bankroll_usd + 1e-6


def _gm(i, outcomes='["Yes", "No"]'):
    import json as _j
    from datetime import datetime, timedelta, timezone
    end = (datetime.now(timezone.utc) + timedelta(days=30)).isoformat()
    return {"slug": f"m{i}", "question": f"Q {i}?", "outcomes": outcomes,
            "clobTokenIds": _j.dumps([f"y{i}", f"n{i}"]), "endDate": end, "bestBid": "0.4", "bestAsk": "0.42",
            "enableOrderBook": True, "acceptingOrders": True, "active": True, "closed": False}


async def test_poly_keyset_paging():
    from pkarb.feeds import Feeds
    f = Feeds(None)
    calls = []

    async def fake_get(url, params=None, tries=3):
        calls.append((url, dict(params or {})))
        page = int(params.get("after_cursor") or 0)
        rows = [_gm(page * 100 + i) for i in range(100 if page < 2 else 37)]
        rows[0]["outcomes"] = '["Up", "Down"]'
        d = {"markets": rows}
        if page < 2:
            d["next_cursor"] = str(page + 1)
        return d

    f._get = fake_get
    ms = await f.poly_markets()
    assert f.poly_raw == 237 and len(ms) == 234
    assert all(c[0].endswith("/markets/keyset") for c in calls) and len(calls) == 3


async def test_poly_falls_back_to_offset():
    from pkarb.feeds import Feeds
    f = Feeds(None)

    async def fake_get(url, params=None, tries=3):
        if url.endswith("/keyset"):
            raise RuntimeError("404")
        off = params["offset"]
        return [_gm(off + i) for i in range(100)] if off < 300 else []

    f._get = fake_get
    ms = await f.poly_markets()
    assert len(ms) == 300


async def test_poly_keyset_422_on_order_then_offset_cap_keeps_rows():
    from pkarb.feeds import Feeds
    f = Feeds(None)

    async def fake_get(url, params=None, tries=3):
        if url.endswith("/keyset"):
            raise RuntimeError("422")
        if params.get("order"):
            raise RuntimeError("422 order")
        if params["offset"] > 2000:
            raise RuntimeError("422 offset cap")
        return [_gm(params["offset"] + i) for i in range(100)]

    f._get = fake_get
    ms = await f.poly_markets()
    assert len(ms) == 2100


async def test_poly_keyset_without_order():
    from pkarb.feeds import Feeds
    f = Feeds(None)

    async def fake_get(url, params=None, tries=3):
        if params.get("order"):
            raise RuntimeError("422")
        return {"markets": [_gm(i) for i in range(50)]}

    f._get = fake_get
    assert len(await f.poly_markets()) == 50
