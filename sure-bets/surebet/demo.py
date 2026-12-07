"""Synthetic events in The Odds API's JSON shape, so the dashboard can be tried with no key or network."""
from __future__ import annotations

import random
import time
from datetime import datetime, timezone

BOOKS = ["williamhill", "skybet", "paddypower", "betfred_uk", "coral", "ladbrokes_uk", "betvictor", "boylesports",
         "unibet_uk", "sport888", "betway", "virginbet", "betfair_ex_uk", "smarkets", "matchbook"]
EXCH = {"betfair_ex_uk", "smarkets", "matchbook"}
FIXTURES = {
    "soccer_epl": ("EPL", [("Arsenal", "Chelsea"), ("Everton", "Fulham"), ("Brentford", "Wolves"), ("Leeds", "Burnley")]),
    "soccer_spain_la_liga": ("La Liga", [("Sevilla", "Valencia"), ("Getafe", "Osasuna")]),
    "basketball_nba": ("NBA", [("Boston Celtics", "Miami Heat"), ("Denver Nuggets", "Utah Jazz")]),
    "icehockey_nhl": ("NHL", [("Boston Bruins", "Ottawa Senators")]),
}


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def make_events(sport: str, rng: random.Random | None = None) -> list[dict]:
    rng = rng or random.Random()
    title, fx = FIXTURES.get(sport, FIXTURES["soccer_epl"])
    now = time.time()
    three = sport.startswith("soccer")
    events = []
    for i, (h, a) in enumerate(fx):
        if three:
            p = [rng.uniform(0.3, 0.55)]
            p.append(rng.uniform(0.22, 0.3))
            p.append(1 - sum(p))
            names = [h, "Draw", a]
        else:
            ph = rng.uniform(0.3, 0.7)
            p, names = [ph, 1 - ph], [h, a]
        books = []
        for b in BOOKS:
            margin = 1.025 if b in EXCH else rng.uniform(1.035, 1.08)
            prices = [round(max(1.01, 1 / (pi * margin) * rng.uniform(0.97, 1.03)), 2) for pi in p]
            if rng.random() < 0.04:  # a slow book: one price well out of line
                j = rng.randrange(len(prices))
                prices[j] = round(prices[j] * rng.uniform(1.06, 1.14), 2)
            ts = _iso(now - rng.uniform(5, 300))
            mk = [{"key": "h2h", "last_update": ts, "outcomes": [{"name": n, "price": x} for n, x in zip(names, prices)]}]
            if b in EXCH:
                mk.append({"key": "h2h_lay", "last_update": ts,
                           "outcomes": [{"name": n, "price": round(x + rng.choice([0.02, 0.04, 0.06]), 2)}
                                        for n, x in zip(names, prices)]})
            books.append({"key": b, "title": b, "last_update": ts, "markets": mk})
        events.append({"id": f"demo-{sport}-{i}", "sport_key": sport, "sport_title": title,
                       "commence_time": _iso(now + 3600 * (2 + 5 * i)), "home_team": h, "away_team": a,
                       "bookmakers": books})
    return events


DEMO_SPORTS = list(FIXTURES)
