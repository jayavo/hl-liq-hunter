"""Pair Polymarket markets with Kalshi markets that ask the same question.

Automatic matching is a title-similarity guess: IDF-weighted token overlap, numbers
(thresholds, years, dates) must agree, and the close dates must be near each other.
A match is a lead, not proof. Confirm in pairs.toml after reading both rulebooks.
"""
from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from dataclasses import dataclass

STOP = set("""a an the of in on at to by for and or is be will was are with from as than
this that it its who what which when whether before after during end any into over under
does do did win wins winner market price yes no question 2026 2027 2028""".split()) - {"2026", "2027", "2028"}
STOP |= {"will", "be"}
SYN = {
    "usa": "us", "u.s.": "us", "united": "us", "states": "", "america": "us",
    "president": "presidential", "election": "elect", "elected": "elect", "elections": "elect",
    "republicans": "republican", "gop": "republican", "democrats": "democrat", "democratic": "democrat",
    "federal": "fed", "reserve": "", "fomc": "fed", "rates": "rate", "cuts": "cut",
    "bitcoin": "btc", "ethereum": "eth", "solana": "sol",
    "december": "dec", "november": "nov", "january": "jan", "february": "feb", "march": "mar",
    "april": "apr", "june": "jun", "july": "jul", "august": "aug", "september": "sep",
    "october": "oct", "championship": "champion", "champions": "champion",
}
NUM = re.compile(r"\d+(?:[.,]\d+)?")


def tokens(text: str) -> list[str]:
    t = text.lower().replace("$", " ").replace("%", " pct ").replace("’", "'")
    out = []
    for w in re.findall(r"[a-z0-9][a-z0-9.']*", t):
        w = w.strip(".'").replace("'s", "")
        w = SYN.get(w, w)
        if not w or w in STOP:
            continue
        if len(w) > 4 and w.endswith("s") and not w.endswith("ss"):
            w = w[:-1]
        out.append(w)
    return out


def numbers(text: str) -> set[str]:
    return {n.replace(",", "").rstrip("0").rstrip(".") if "." in n else n.replace(",", "")
            for n in NUM.findall(text.replace(",000", "000"))}


@dataclass
class Mkt:
    venue: str            # "poly" | "kalshi"
    key: str              # poly slug / kalshi ticker
    text: str             # question used for matching
    close_ts: float       # unix
    url: str = ""
    category: str = ""
    # listing quotes ($); 0 = unknown
    yes_ask: float = 0.0
    no_ask: float = 0.0
    yes_bid: float = 0.0
    liquidity: float = 0.0
    yes_token: str = ""   # poly only
    no_token: str = ""
    rules: str = ""


@dataclass
class Match:
    poly: Mkt
    kalshi: Mkt
    score: float
    confirmed: bool = False
    invert: bool = False

    @property
    def id(self) -> str:
        return f"{self.poly.key}|{self.kalshi.key}"


def _idf(docs: list[set[str]]) -> dict[str, float]:
    df = Counter(t for d in docs for t in d)
    n = max(len(docs), 1)
    return {t: math.log(1 + n / c) for t, c in df.items()}


def score(a: set[str], b: set[str], idf: dict[str, float], na: set[str], nb: set[str]) -> float:
    if not a or not b:
        return 0.0
    w = lambda s: sum(idf.get(t, 3.0) for t in s)
    inter, union = w(a & b), w(a | b)
    s = inter / union if union else 0.0
    if na or nb:                       # thresholds/dates must agree
        if na != nb:
            s *= 0.5 if (na & nb) else 0.3
    return s


def match_markets(poly: list[Mkt], kalshi: list[Mkt], min_score: float, max_gap_days: float,
                  confirmed: list[dict] | None = None, blocked: set | None = None) -> list[Match]:
    confirmed = confirmed or []
    blocked = blocked or set()
    pk = {m.key: m for m in poly}
    kk = {m.key: m for m in kalshi}
    out: list[Match] = []
    used_p, used_k = set(), set()
    for c in confirmed:
        p, k = pk.get(c["poly_slug"]), kk.get(c["kalshi_ticker"])
        if p and k:
            out.append(Match(p, k, 1.0, confirmed=True, invert=c.get("invert", False)))
            used_p.add(p.key)
            used_k.add(k.key)

    ktok = {m.key: set(tokens(m.text)) for m in kalshi}
    ptok = {m.key: set(tokens(m.text)) for m in poly}
    idf = _idf(list(ktok.values()) + list(ptok.values()))
    kn = {m.key: numbers(m.text) for m in kalshi}
    index: dict[str, list[str]] = defaultdict(list)
    for key, toks in ktok.items():
        for t in toks:
            index[t].append(key)

    cands = []
    gap = max_gap_days * 86400
    for p in poly:
        if p.key in used_p:
            continue
        pt = ptok[p.key]
        if not pt:
            continue
        rare = sorted(pt, key=lambda t: -idf.get(t, 0))[:4]   # look up via the most specific words
        seen = set()
        for t in rare:
            for kkey in index.get(t, ()):
                if kkey in seen or kkey in used_k:
                    continue
                seen.add(kkey)
                k = kk[kkey]
                if p.close_ts and k.close_ts and abs(p.close_ts - k.close_ts) > gap:
                    continue
                s = score(pt, ktok[kkey], idf, numbers(p.text), kn[kkey])
                if s >= min_score and (p.key, kkey) not in blocked:
                    cands.append((s, p.key, kkey))
    for s, pkey, kkey in sorted(cands, reverse=True):   # greedy one-to-one, best first
        if pkey in used_p or kkey in used_k:
            continue
        used_p.add(pkey)
        used_k.add(kkey)
        out.append(Match(pk[pkey], kk[kkey], round(s, 3)))
    return out
