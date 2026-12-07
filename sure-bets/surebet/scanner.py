"""Turn The Odds API events into arbitrage opportunities.

Markets handled:
  h2h      2-way or 3-way (with Draw) match result
  totals   Over/Under, grouped by line
  spreads  handicap, home at +p paired with away at -p
  h2h_lay  exchange lay prices (Betfair/Smarkets/Matchbook), used for back-at-bookie / lay-at-exchange arbs
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime

from .arb import Arb, back_arb, back_lay_arb
from .config import AppCfg


def parse_ts(s: str) -> float:
    if not s:
        return 0.0
    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


@dataclass
class Quote:
    book: str
    odds: float
    ts: float


def _fresh(cfg: AppCfg, ts: float, now: float) -> bool:
    return not ts or now - ts <= cfg.filter.max_quote_age_s


def _lines(ev: dict, cfg: AppCfg, now: float) -> dict[tuple[str, str], dict[str, dict[str, Quote]]]:
    """(market, line) -> outcome -> book -> Quote, back prices only, filtered books, fresh quotes."""
    out: dict[tuple[str, str], dict[str, dict[str, Quote]]] = {}
    shapes: dict[tuple[str, str], dict[str, frozenset]] = {}
    home = ev.get("home_team", "")
    for bk in ev.get("bookmakers", []):
        book = bk.get("key", "")
        if not cfg.book_ok(book):
            continue
        for m in bk.get("markets", []):
            key = m.get("key")
            ts = parse_ts(m.get("last_update") or bk.get("last_update") or "")
            if key not in ("h2h", "totals", "spreads") or not _fresh(cfg, ts, now):
                continue
            groups: dict[str, dict[str, float]] = {}
            for o in m.get("outcomes", []):
                name, price, pt = o.get("name", ""), float(o.get("price") or 0), o.get("point")
                if key == "h2h":
                    line, label = "", name
                elif key == "totals":
                    line, label = f"{float(pt):g}", name
                else:  # spreads: key the line by the home team's handicap
                    p = float(pt)
                    hp = p if name == home else -p
                    line, label = f"{hp:+g}", f"{name} {p:+g}"
                groups.setdefault(line, {})[label] = price
            for line, prices in groups.items():
                k = (key, line)
                shapes.setdefault(k, {})[book] = frozenset(prices)
                slot = out.setdefault(k, {})
                for label, price in prices.items():
                    slot.setdefault(label, {})[book] = Quote(book, price, ts)
    # a market is only valid across books that list the same set of outcomes (no 2-way vs 3-way mixing)
    for k, by_book in shapes.items():
        common = max(set(by_book.values()), key=lambda s: (sum(v == s for v in by_book.values()), len(s)))
        for label in list(out[k]):
            if label not in common:
                del out[k][label]
            else:
                for b in list(out[k][label]):
                    if by_book.get(b) != common:
                        del out[k][label][b]
    return out


def _lays(ev: dict, cfg: AppCfg, now: float) -> dict[str, list[Quote]]:
    lays: dict[str, list[Quote]] = {}
    for bk in ev.get("bookmakers", []):
        book = bk.get("key", "")
        if not cfg.book_ok(book):
            continue
        for m in bk.get("markets", []):
            if m.get("key") != "h2h_lay":
                continue
            ts = parse_ts(m.get("last_update") or bk.get("last_update") or "")
            if not _fresh(cfg, ts, now):
                continue
            for o in m.get("outcomes", []):
                if o.get("price"):
                    lays.setdefault(o["name"], []).append(Quote(book, float(o["price"]), ts))
    return lays


def _pack(ev: dict, market: str, line: str, a: Arb, cfg: AppCfg, oldest: float, now: float) -> dict:
    books = "+".join(sorted({lg.book for lg in a.legs}))
    oid = f"{ev['id']}|{market}|{line}|{a.kind}|" + "|".join(f"{lg.outcome}@{lg.book}" for lg in a.legs)
    return dict(
        id=oid, kind=a.kind, sport=ev.get("sport_title") or ev.get("sport_key", ""), sport_key=ev.get("sport_key", ""),
        event=f"{ev.get('home_team', '')} v {ev.get('away_team', '')}", start=parse_ts(ev.get("commence_time", "")),
        market=market, line=line, pct=round(a.pct, 3), profit=round(a.profit, 2), outlay=round(a.outlay, 2),
        legs=[lg.to_dict() for lg in a.legs], books=books, age_s=int(now - oldest) if oldest else 0,
        suspicious=a.pct >= cfg.filter.suspicious_pct,
    )


def find_arbs(events: list[dict], cfg: AppCfg, now: float | None = None) -> tuple[list[dict], dict]:
    """Returns (opportunities sorted best first, stats). Includes near-misses down to min_profit_pct."""
    now = now or time.time()
    total, step = cfg.stake.total, cfg.stake.round_to
    opps: list[dict] = []
    st = dict(events=0, lines=0, books=set(), best_pct=-99.0)
    for ev in events:
        start = parse_ts(ev.get("commence_time", ""))
        if start and start <= now and not cfg.filter.include_live:
            continue
        if start and start - now > cfg.filter.hours_ahead * 3600:
            continue
        st["events"] += 1
        for bk in ev.get("bookmakers", []):
            st["books"].add(bk.get("key", ""))
        lines = _lines(ev, cfg, now)
        for (market, line), outcomes in lines.items():
            if len(outcomes) < 2 or any(not q for q in outcomes.values()):
                continue
            st["lines"] += 1
            best = {lbl: max(qs.values(), key=lambda q: (q.odds - 1) * (1 - cfg.comm(q.book))) for lbl, qs in outcomes.items()}
            a = back_arb([(lbl, q.book, q.odds, cfg.comm(q.book)) for lbl, q in best.items()], total, step)
            if a:
                st["best_pct"] = max(st["best_pct"], a.pct)
                if a.pct >= cfg.filter.min_profit_pct and len({q.book for q in best.values()}) > 1:
                    opps.append(_pack(ev, market, line, a, cfg, min((q.ts for q in best.values() if q.ts), default=0), now))
        if not cfg.filter.include_lay:
            continue
        h2h = lines.get(("h2h", ""), {})
        for name, lays in _lays(ev, cfg, now).items():
            backs = [q for q in h2h.get(name, {}).values() if not cfg.is_exchange(q.book)]
            if not backs:
                continue
            bq = max(backs, key=lambda q: q.odds)
            lq = min(lays, key=lambda q: q.odds - cfg.comm(q.book))
            a = back_lay_arb(name, bq.book, bq.odds, cfg.comm(bq.book), lq.book, lq.odds, cfg.comm(lq.book), total, step)
            if a:
                st["best_pct"] = max(st["best_pct"], a.pct)
                if a.pct >= cfg.filter.min_profit_pct:
                    opps.append(_pack(ev, "h2h", "", a, cfg, min(x for x in (bq.ts, lq.ts) if x) if bq.ts or lq.ts else 0, now))
    opps.sort(key=lambda o: (o["suspicious"], -o["pct"]))
    st["books"] = len(st["books"])
    return opps, st
