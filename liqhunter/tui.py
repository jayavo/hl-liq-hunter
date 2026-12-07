"""The desk: a full-screen terminal dashboard (Textual).

Panels: WALLET, LIQ MATH, CASCADE METER, OUTCOMES + EQUITY TODAY, LIQUIDATION MAP,
CHART (candles, book, live liq band), CLUSTER BOARD, LEVERAGE STACK, DECISION TRACE,
POSITIONS / TRADES and LOG.

Keys: 1-8 focus coin (0 = auto: top pull), p pause/resume, f f flatten, q quit.
"""
from __future__ import annotations

import time
from datetime import datetime
from typing import Awaitable, Callable

from rich.console import Group
from rich.table import Table
from rich.text import Text
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Grid
from textual.widgets import Footer, Static

from .liqmath import leverage_stack

Provider = Callable[[], Awaitable[dict]]
Control = Callable[[str], Awaitable[None]]

HEAT = ["#14111f", "#2a1745", "#4b1d6b", "#7a1f78", "#a8326b", "#d2504f", "#ee7a2e", "#f8a91f", "#fadf4b", "#fffbd0"]
SPARK = "▁▂▃▄▅▆▇█"


def usd(v: float, dp: int = 2) -> str:
    return f"${v:,.{dp}f}"


def mm(v: float) -> str:
    return f"${v / 1e6:.1f}M"


def fpx(px: float) -> str:
    if px >= 1000:
        return f"{px:,.1f}"
    if px >= 1:
        return f"{px:.4f}"
    return f"{px:.6f}"


def pnl_text(v: float, dp: int = 2) -> Text:
    return Text(f"{v:+,.{dp}f}", style="bold green" if v >= 0 else "bold red")


def hms(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%H:%M:%S")


class Panel(Static):
    def __init__(self, title: str, **kw):
        super().__init__(**kw)
        self.border_title = title


class Desk(App):
    CSS = """
    Screen { background: #0b0a10; }
    Grid#desk {
        grid-size: 4 5;
        grid-columns: 1fr 1fr 1.3fr 1.1fr;
        grid-rows: 11 1fr 1fr 12 8;
        grid-gutter: 0 1;
    }
    Panel { height: 100%; width: 100%; border: round #3d3557; border-title-color: #f8a91f; border-title-style: bold; padding: 0 1; overflow: hidden; }
    #map { column-span: 2; }
    #chart { column-span: 1; row-span: 2; }
    #trace { column-span: 2; }
    #trades { column-span: 2; }
    #log { column-span: 2; }
    #scalp { column-span: 4; }
    #status { dock: top; height: 1; background: #1b1728; color: #d8d3ea; padding: 0 1; }
    /* phone / short terminals: give the map, chart and board the room, squeeze the log */
    Screen.short Grid#desk { grid-size: 4 4; grid-rows: 9 2fr 1fr 8; }
    Screen.short #log { display: none; }
    Screen.short #scalp { column-span: 2; }
    """
    BINDINGS = [
        Binding("q", "quit", "quit"),
        Binding("p", "pause", "pause/resume"),
        Binding("f", "flatten", "flatten (press twice)"),
        Binding("0", "focus_coin(0)", "auto focus"),
    ] + [Binding(str(i), f"focus_coin({i})", show=False) for i in range(1, 9)]

    def __init__(self, provider: Provider, control: Control, title: str = "LIQUIDATION DESK"):
        super().__init__()
        self.provider = provider
        self.control = control
        self.title_txt = title
        self.focus_idx = 0
        self.flatten_armed = 0.0
        self.snap: dict | None = None

    def compose(self) -> ComposeResult:
        yield Static(id="status")
        with Grid(id="desk"):
            yield Panel("WALLET", id="wallet")
            yield Panel("LIQ MATH", id="math")
            yield Panel("CASCADE METER", id="meter")
            yield Panel("OUTCOMES · EQUITY TODAY", id="outcomes")
            yield Panel("THE LIQUIDATION MAP", id="map")
            yield Panel("CHART", id="chart")
            yield Panel("CLUSTER BOARD", id="board")
            yield Panel("DECISION TRACE", id="trace")
            yield Panel("LEVERAGE STACK", id="stack")
            yield Panel("POSITIONS · TRADES", id="trades")
            yield Panel("LOG", id="log")
            yield Panel("MICRO-SCALPER · PAPER", id="scalp")
        yield Footer()

    def _fit(self) -> None:
        self.screen.set_class(self.size.height < 45, "short")

    def on_resize(self, event) -> None:
        self._fit()

    def on_mount(self) -> None:
        self._fit()
        self.set_interval(1.0, self.refresh_desk)
        self.call_later(self.refresh_desk)

    # ------------------------------------------------------------------ actions
    async def action_pause(self) -> None:
        if self.snap:
            await self.control("resume" if self.snap["paused"] else "pause")

    async def action_flatten(self) -> None:
        now = time.time()
        if now - self.flatten_armed < 3:
            await self.control("flatten")
            self.flatten_armed = 0
            self.notify("flatten sent", severity="warning")
        else:
            self.flatten_armed = now
            self.notify("press f again within 3s to close all bot positions", severity="warning")

    def action_focus_coin(self, i: int) -> None:
        self.focus_idx = i

    # ------------------------------------------------------------------ refresh
    async def refresh_desk(self) -> None:
        try:
            s = await self.provider()
        except Exception as e:  # noqa: BLE001
            self.query_one("#status", Static).update(Text(f" engine unreachable: {e}", style="bold red"))
            return
        self.snap = s
        coins = s["coins"]
        focus = None
        if coins:
            if self.focus_idx and self.focus_idx <= len(coins):
                names = sorted(c["coin"] for c in coins)
                name = names[self.focus_idx - 1]
                focus = next(c for c in coins if c["coin"] == name)
            else:
                focus = coins[0]
        q = self.query_one
        q("#status", Static).update(self.r_status(s, focus))
        q("#wallet", Panel).update(self.r_wallet(s))
        q("#math", Panel).update(self.r_math(s, focus))
        q("#meter", Panel).update(self.r_meter(s, focus))
        q("#outcomes", Panel).update(self.r_outcomes(s))
        mp = q("#map", Panel)
        mp.border_title = f"THE LIQUIDATION MAP · {focus['coin'] if focus else ''}"
        mp.update(self.r_map(focus, mp.size.width - 4, mp.size.height - 2))
        ch = q("#chart", Panel)
        ch.border_title = f"CHART · {focus['coin'] if focus else ''} 1m"
        ch.update(self.r_chart(focus, ch.size.width - 4, ch.size.height - 2))
        q("#board", Panel).update(self.r_board(s, focus))
        q("#stack", Panel).update(self.r_stack(s, focus))
        q("#trades", Panel).update(self.r_trades(s))
        q("#trace", Panel).update(self.r_trace(s, q("#trace", Panel).size.height - 3))
        sp = q("#scalp", Panel)
        sp.update(self.r_scalp(s.get("scalp"), sp.size.width - 4))
        lg = q("#log", Panel)
        lg.update(Text("\n".join(s["logs"][-max(1, lg.size.height - 2):]), style="#9b95b3", overflow="ellipsis",
                       no_wrap=True))

    # ------------------------------------------------------------------ renderers
    def r_scalp(self, sc, width: int) -> Text:
        if not sc:
            return Text("scalper off ([scalper] enabled = false)", style="dim")
        t = Text(overflow="ellipsis", no_wrap=True)
        g = lambda v: "#9be38a" if v >= 0 else "#ff5c7a"   # noqa: E731
        n = sc["wins"] + sc["losses"]
        t.append(f"eq ${sc['equity']:,.2f} ")
        t.append(f"today {sc['pnl_today']:+.2f}", style=g(sc["pnl_today"]))
        t.append(f"  {sc['trades_today']} trades  W/L {sc['wins']}/{sc['losses']}"
                 f" ({(sc['wins'] / n * 100 if n else 0):.0f}%)  fees {sc['fees_today']:.2f}")
        if sc["halted"]:
            t.append(f"  HALTED: {sc['halted']}", style="bold #ff5c7a")
        for c in sc["coins"]:
            t.append(f"\n{c['coin']:<5}", style="bold")
            t.append(f"imb{c['imb']:+.2f} flow{c['flow']:+.2f} ", style="#9b95b3")
            if c["pos"]:
                p = c["pos"]
                t.append(f"{p['side'].upper()} ", style="bold #f8a91f")
                t.append(f"{p['upnl']:+.2f}", style=g(p["upnl"]))
                t.append(f" {p['age']:.0f}s", style="dim")
            elif c["order"]:
                t.append(f"bid/ask posted ({c['sig'] or '-'})", style="#7ad1a8")
            elif c["sig"]:
                t.append(f"signal {c['sig']}", style="#7ad1a8")
            else:
                t.append("watching", style="dim")
        if sc["fills"]:
            t.append("\nlast: ", style="dim")
            for ts, coin, side, pnl, why in sc["fills"][:4]:
                t.append(f"{coin} {pnl:+.2f} {why}  ", style=g(pnl))
        return t

    def r_status(self, s, focus) -> Text:
        t = Text()
        t.append(f" {self.title_txt} ", style="bold #0b0a10 on #f8a91f")
        mode = s["mode"].upper() + (" DEMO" if s["demo"] else "")
        t.append(f" {mode} ", style="bold white on red" if s["mode"] == "live" else "bold black on #7ad1a8")
        if s.get("cfg", {}).get("profile") == "aggressive":
            t.append(" AGGRESSIVE ", style="bold white on #c2185b")
        if s["halted"]:
            t.append(f" HALTED: {s['halted']} ", style="bold white on red")
        elif s["paused"]:
            t.append(" PAUSED ", style="bold black on yellow")
        else:
            t.append(" HUNTING ", style="bold black on #9be38a")
        up = int(s["uptime"])
        t.append(f"  feed {'●' if s['ws'] else '○'}  up {up // 3600}h{up % 3600 // 60:02d}m"
                 f"  wallets {s['addrs']:,}  positions {s['tracked']:,}  refreshes {s['refreshes']:,}"
                 f"  focus {focus['coin'] if focus else '-'}{' (auto)' if not self.focus_idx else ''}"
                 f"  {datetime.now().strftime('%H:%M:%S')}")
        return t

    def r_wallet(self, s) -> Table:
        w = s["wallet"]
        t = Table.grid(padding=(0, 1))
        t.add_column(style="#9b95b3")
        t.add_column(justify="right")
        t.add_row("equity", Text(usd(w["equity"]), style="bold white"))
        t.add_row("all-time PnL", pnl_text(w["pnl_all"]))
        t.add_row("today", pnl_text(w["pnl_today"]))
        t.add_row("open uPnL", pnl_text(w["upnl"]))
        t.add_row("trades", f"{w['trades']} ({w['trades_today']} today)")
        wr = w["wins"] / w["trades"] * 100 if w["trades"] else 0
        t.add_row("W / L", f"{w['wins']} / {w['losses']}  ({wr:.0f}%)")
        t.add_row("long / short", f"{w['longs']} / {w['shorts']}")
        t.add_row("best coin", w["best_coin"])
        return t

    def r_math(self, s, f) -> Group | Text:
        if not f:
            return Text("waiting for data…", style="dim")
        side = None
        for sd in ("long", "short"):
            if f.get(sd) and (side is None or f[sd]["pull"] > f[side]["pull"]):
                side = sd
        lines = [Text(f"{f['coin']} mark {fpx(f['mark'])}", style="bold")]
        mmr = s["mmr"]
        lines.append(Text(f"20x long  {fpx(f['mark'])}×(1−0.05+{mmr:g}) = {fpx(f['mark'] * (1 - 0.05 + mmr))}",
                          style="#c7c1dc"))
        if side:
            b = f[side]
            lines.append(Text.assemble(("Pull ", "#f8a91f"),
                                       f"= {b['usd'] / 1e6:.1f} ÷ ({b['dist']:.2f} × {f['depth'] / 1e6:.2f}) = ",
                                       (f"{b['pull']:.2f}", "bold")))
            lines.append(Text(f"  {side} band {fpx(b['lo'])}–{fpx(b['hi'])}  {b['n']} positions", style="dim"))
        else:
            lines.append(Text("Pull = no band in range", style="dim"))
        lines.append(Text.assemble(("Burn ", "#f8a91f"), f"= liquidated ÷ cluster = ",
                                   (f"{f['burn']:.2f}", "bold"),
                                   f"  (enter ≥ {s['cfg']['min_burn']:.2f})"))
        rr = f["rate"] / f["peak"] if f["peak"] else 0
        lines.append(Text.assemble(("Gate ", "#f8a91f"),
                                   f"rate {rr:.0%} of peak (≤ {s['cfg']['cool']:.0%})"))
        eq = s["wallet"]["equity"]
        cf = s["cfg"]
        tier = 0.5 if f["burn"] < 0.85 else (1.5 if side and f[side]["usd"] >= 20e6 else 1.0)
        size = eq * cf["risk_pct"] / 100 * tier
        lev_txt = f" margin × {cf['lev']}x = {usd(size * cf['lev'])} notional" if cf["margin"] else ""
        lines.append(Text.assemble(("Size ", "#f8a91f"),
                                   f"= {usd(eq)} × {cf['risk_pct']:g}% × {tier:g} = {usd(size)}{lev_txt}"))
        return Group(*lines)

    def r_meter(self, s, f) -> Group | Text:
        if not f:
            return Text("")
        width = 26
        out = []
        rate, peak, b = f["rate"], f["peak"], f["burn"]
        burn_w = int(min(b, 1.0) * width)
        out.append(Text.assemble(("burn ", "#9b95b3"), ("█" * burn_w, "#ee7a2e"), ("░" * (width - burn_w), "#2a2540"),
                                 f" {b:.2f}"))
        rw = int((rate / peak) * width) if peak else 0
        out.append(Text.assemble(("rate ", "#9b95b3"), ("█" * rw, "#a8326b"), ("░" * (width - rw), "#2a2540"),
                                 f" {mm(rate)}/min"))
        out.append(Text(f"peak {mm(peak)}/min   {f['coin']} long:{f['state']['long']} short:{f['state']['short']}",
                        style="dim"))
        out.append(Text(""))
        for c in s["coins"][:5]:
            r = c["rate"] / c["peak"] if c["peak"] else 0
            n = int(r * 12)
            st = "CASCADE" if "cascade" in c["state"].values() else ("armed" if "armed" in c["state"].values() else "")
            out.append(Text.assemble(f"{c['coin']:<8}", ("▮" * n, "#a8326b"), ("▯" * (12 - n), "#2a2540"),
                                     f" {st}"))
        return Group(*out)

    def r_outcomes(self, s) -> Group:
        o = s["outcomes"]
        t = Text.assemble(("fades ", "#9b95b3"), (str(o["fades"]), "bold green"), ("   skips ", "#9b95b3"),
                          (str(o["skips"]), "bold yellow"), ("   pulled ", "#9b95b3"), (str(o["pulled"]), "bold cyan"))
        w = s["wallet"]
        start, eq = w["equity_start"], w["equity"]
        curve = [v for _, v in s["equity_curve"]][-40:]
        lo, hi = (min(curve), max(curve)) if curve else (0, 0)
        spark = "".join(SPARK[int((v - lo) / (hi - lo) * 7)] if hi > lo else SPARK[3] for v in curve)
        chg = eq - start
        return Group(t, Text(""),
                     Text.assemble(("equity today ", "#9b95b3"), f"from {usd(start)} → ", (usd(eq), "bold"),
                                   "  ", pnl_text(chg), f" ({chg / start * 100 if start else 0:+.1f}%)"),
                     Text(spark, style="green" if chg >= 0 else "red"))

    def r_map(self, f, width: int, height: int) -> Text:
        """time × price heatmap of liquidation $ bands, re-gridded on today's price axis."""
        if not f or not f["heat"] or width < 10 or height < 4:
            return Text("building map… (a snapshot every 30s)", style="dim")
        mark = f["mark"]
        rng = 0.06
        rows = height
        axis_w = 11
        cols = max(1, width - axis_w)
        heat = f["heat"][-cols:]
        lo, hi = mark * (1 - rng), mark * (1 + rng)
        grid = [[0.0] * len(heat) for _ in range(rows)]
        for ci, (_, mk, buckets) in enumerate(heat):
            n = len(buckets)
            b_lo, b_hi = mk * (1 - rng), mk * (1 + rng)
            for bi, v in enumerate(buckets):
                if v <= 0:
                    continue
                p = b_lo + (bi + 0.5) * (b_hi - b_lo) / n
                ri = int((hi - p) / (hi - lo) * rows)
                if 0 <= ri < rows:
                    grid[ri][ci] += v
        vmax = max((max(r) for r in grid), default=0) or 1
        mark_row = int((hi - mark) / (hi - lo) * rows)
        t = Text(no_wrap=True)
        for ri in range(rows):
            p = hi - (ri + 0.5) * (hi - lo) / rows
            label = f"{fpx(p):>10} "
            t.append(label, style="bold white" if ri == mark_row else "#6f6890")
            for ci in range(len(heat)):
                v = grid[ri][ci]
                lvl = min(9, int((v / vmax) ** 0.5 * 9.99)) if v > 0 else 0
                if ri == mark_row and ci == len(heat) - 1:
                    t.append("◆", style="bold white on " + HEAT[lvl])
                elif ri == mark_row:
                    t.append("─", style="#e8e3ff on " + HEAT[lvl])
                else:
                    t.append(" ", style="on " + HEAT[lvl])
            t.append("\n")
        return t

    def r_chart(self, f, width: int, height: int) -> Text:
        if not f or not f["candles"] or width < 10 or height < 4:
            return Text("waiting for candles…", style="dim")
        book_w = 12
        axis_w = 11
        n = max(1, width - axis_w - book_w - 1)
        cs = f["candles"][-n:]
        rows = height - 1
        lo = min(c[3] for c in cs)
        hi = max(c[2] for c in cs)
        bands = [(f[sd]["lo"], f[sd]["hi"], sd) for sd in ("long", "short") if f.get(sd)]
        for blo, bhi, _ in bands:      # keep the nearest band visible
            lo, hi = min(lo, blo), max(hi, bhi)
        pad = (hi - lo) * 0.03 or hi * 0.001
        lo, hi = lo - pad, hi + pad

        def row_of(p):
            return min(rows - 1, max(0, int((hi - p) / (hi - lo) * rows)))

        band_rows = {}
        for blo, bhi, sd in bands:
            for r in range(row_of(bhi), row_of(blo) + 1):
                band_rows[r] = "#3b1020" if sd == "long" else "#0f2b1d"
        # book: depth per chart row
        book = [0.0] * rows
        for px, sz in f["bids"] + f["asks"]:
            if lo <= px <= hi:
                book[row_of(px)] += px * sz
        bmax = max(book) or 1
        mark_r = row_of(f["mark"])
        t = Text(no_wrap=True)
        for r in range(rows):
            p = hi - (r + 0.5) * (hi - lo) / rows
            t.append(f"{fpx(p):>10} ", style="bold white" if r == mark_r else "#6f6890")
            bg = band_rows.get(r)
            for c in cs:
                _, o, h, l, cl = c
                top, bot = row_of(max(o, cl)), row_of(min(o, cl))
                up = cl >= o
                col = "#4fd18b" if up else "#f0506e"
                ch = " "
                if top <= r <= bot:
                    ch = "┃"
                elif row_of(h) <= r <= row_of(l):
                    ch = "│"
                style = (col if ch != " " else "") + (f" on {bg}" if bg else "")
                t.append(ch, style=style.strip() or None)
            t.append(" ")
            bw = int(book[r] / bmax * (book_w - 1))
            side_col = "#4fd18b" if p < f["mark"] else "#f0506e"
            t.append("▇" * bw, style=side_col)
            t.append("\n")
        t.append(f"{'':>11}", style="dim")
        legend = Text.assemble((" ■ long liq band ", "on #3b1020"), " ", (" ■ short liq band ", "on #0f2b1d"),
                               f"  mark {fpx(f['mark'])}")
        t.append_text(legend)
        return t

    def r_board(self, s, focus) -> Table:
        t = Table(box=None, padding=(0, 1), header_style="#9b95b3", expand=True)
        for col, j in (("#", "right"), ("coin", "left"), ("", "left"), ("band", "right"), ("dist", "right"),
                       ("pull", "right"), ("state", "left")):
            t.add_column(col, justify=j, no_wrap=True)
        for i, c in enumerate(s["coins"][:8], 1):
            sd = None
            for x in ("long", "short"):
                if c.get(x) and (sd is None or c[x]["pull"] > c[sd]["pull"]):
                    sd = x
            b = c.get(sd) if sd else None
            st = c["state"].get(sd, "") if sd else ""
            stc = {"cascade": "bold red", "armed": "bold yellow"}.get(st, "dim")
            row_style = "on #221d33" if focus and c["coin"] == focus["coin"] else None
            t.add_row(str(i), Text(c["coin"][:8], style="bold"),
                      Text(("▼L" if sd == "long" else "▲S") if b else "-", style="red" if sd == "long" else "green"),
                      mm(b["usd"]) if b else "-", f"{b['dist']:.2f}%" if b else "-",
                      Text(f"{c['pull']:.2f}", style="bold #f8a91f" if c["pull"] >= 1 else ""),
                      Text(st, style=stc), style=row_style)
        return t

    def r_stack(self, s, f) -> Table | Text:
        if not f:
            return Text("")
        t = Table(box=None, padding=(0, 1), header_style="#9b95b3", expand=True)
        t.add_column("lev", justify="right")
        t.add_column("long liq", justify="right", style="#f0506e")
        t.add_column("short liq", justify="right", style="#4fd18b")
        t.add_column("move", justify="right", style="dim")
        for lev, l, sh in leverage_stack(f["mark"], s["mmr"]):
            t.add_row(f"{lev}x", fpx(l), fpx(sh), f"±{(1 / lev - s['mmr']) * 100:.1f}%")
        t.caption = f"entry {fpx(f['mark'])}, isolated, mmr {s['mmr'] * 100:.2f}%"
        t.caption_style = "dim"
        return t

    def r_trades(self, s) -> Group:
        t = Table(box=None, padding=(0, 1), header_style="#9b95b3", expand=True, title_style="bold",
                  title="open", title_justify="left")
        for col in ("coin", "side", "entry", "tp/sl", "uPnL", "age"):
            t.add_column(col, no_wrap=True)
        for p in s["positions"]:
            t.add_row(p["coin"], Text(p["side"], style="green" if p["side"] == "long" else "red"), fpx(p["entry"]),
                      f"{fpx(p['tp'])}/{fpx(p['sl'])}", pnl_text(p["upnl"]), f"{int(p['age'])}s")
        if not s["positions"]:
            t.add_row(Text("flat", style="dim"), "", "", "", "", "")
        r = Table(box=None, padding=(0, 1), header_style="#9b95b3", expand=True, title="closed",
                  title_style="bold", title_justify="left")
        for col in ("time", "coin", "side", "pnl", "why"):
            r.add_column(col, no_wrap=True)
        for closed, coin, side, entry, ex, pnl, why in s["recent"][:10]:
            r.add_row(hms(closed), coin, side, pnl_text(pnl), why)
        return Group(t, r)

    def r_trace(self, s, rows: int) -> Table:
        t = Table(box=None, padding=(0, 1), header_style="#9b95b3", expand=True)
        for col, ratio in (("time", 0), ("coin", 0), ("map", 3), ("pull", 0), ("burn", 0), ("gate", 2),
                           ("size", 2), ("order", 3), ("close", 2), ("out", 0)):
            t.add_column(col, no_wrap=True, overflow="ellipsis", ratio=ratio or None)
        traces = sorted(s["traces"], key=lambda x: x["ts"], reverse=True)[:max(1, rows)]
        for tr in traces:
            out = tr["outcome"]
            oc = {"fade": "bold green", "skip": "yellow", "pulled": "cyan", "cascade": "bold red",
                  "armed": "#f8a91f"}.get(out, "")
            t.add_row(hms(tr["ts"]), tr["coin"], tr["map"], f"{tr['pull']:.2f}", f"{tr['burn']:.2f}",
                      Text(tr["gate"], style="green" if tr["gate"].startswith("PASS") else "dim"),
                      tr["size"], tr["order"], tr["close"], Text(out, style=oc))
        return t
