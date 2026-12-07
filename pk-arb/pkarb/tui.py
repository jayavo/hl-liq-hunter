"""Terminal dashboard (Textual). Keys: p pause/resume paper entries, r rescan catalogs, q quit."""
from __future__ import annotations

import time
from datetime import datetime
from typing import Awaitable, Callable

from rich.table import Table
from rich.text import Text
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Grid
from textual.widgets import Footer, Static

Provider = Callable[[], Awaitable[dict]]
Control = Callable[[str], Awaitable[None]]


def usd(v: float) -> str:
    return f"${v:,.2f}"


def ago(ts: float) -> str:
    if not ts:
        return "never"
    s = int(time.time() - ts)
    return f"{s}s ago" if s < 120 else f"{s // 60}m ago"


def cut(s: str, n: int) -> str:
    return s if len(s) <= n else s[: n - 1] + "…"


class Panel(Static):
    def __init__(self, title: str, **kw):
        super().__init__(**kw)
        self.border_title = title


class ArbDesk(App):
    CSS = """
    Screen { background: #0a0d12; }
    #status { dock: top; height: 1; background: #142030; color: #cfe3f5; padding: 0 1; }
    Grid#desk { grid-size: 3 3; grid-columns: 1fr 1fr 1.2fr; grid-rows: 9 1fr 1fr; grid-gutter: 0 1; }
    Panel { height: 100%; width: 100%; border: round #2c4058; border-title-color: #5ec8f2; border-title-style: bold; padding: 0 1; overflow: hidden; }
    #opps { column-span: 2; }
    #matches { row-span: 2; }
    #positions { column-span: 2; }
    Screen.narrow Grid#desk { grid-size: 1 5; grid-columns: 1fr; grid-rows: 9 9 2fr 1fr 7; }
    Screen.narrow #opps, Screen.narrow #positions { column-span: 1; }
    Screen.narrow #matches { display: none; }
    """
    BINDINGS = [Binding("p", "pause", "pause/resume"), Binding("r", "rescan", "rescan"), Binding("q", "quit", "quit")]

    def __init__(self, provider: Provider, control: Control, attached: bool = False):
        super().__init__()
        self.provider, self.ctl, self.attached = provider, control, attached
        self.narrow = None

    def compose(self) -> ComposeResult:
        yield Static("connecting…", id="status")
        with Grid(id="desk"):
            yield Panel("PAPER WALLET", id="wallet")
            yield Panel("SCANNER", id="scanner")
            yield Panel("MATCHED PAIRS", id="matches")
            yield Panel("LIVE ARBS (after fees)", id="opps")
            yield Panel("PAPER POSITIONS (locked until resolution)", id="positions")
            yield Panel("LOG", id="log")
        yield Footer()

    def on_mount(self) -> None:
        self.set_interval(1.5, self.refresh_data)
        self.call_later(self.refresh_data)

    def on_resize(self, event) -> None:
        narrow = event.size.width < 110
        if narrow != self.narrow:
            self.narrow = narrow
            self.screen.set_class(narrow, "narrow")

    async def action_pause(self):
        await self.ctl("pause")

    async def action_rescan(self):
        self.notify("re-downloading both catalogs…")
        await self.ctl("rescan")

    async def refresh_data(self) -> None:
        try:
            s = await self.provider()
        except Exception as e:  # noqa: BLE001
            self.query_one("#status", Static).update(Text(f" engine not reachable ({e}). Is the pkarb service running?", style="bold red"))
            return
        w = self.narrow
        self._status(s)
        self._wallet(s)
        self._scanner(s)
        self._opps(s, 38 if w else 44)
        self._positions(s, 40 if w else 60)
        self._matches(s, 34 if w else 40)
        log = Text("\n".join(s["log"][-40:]), style="#9fb3c8", no_wrap=True, overflow="ellipsis")
        self.query_one("#log", Panel).update(log)

    def _status(self, s):
        t = Text()
        t.append(" PK-ARB ", style="bold black on #5ec8f2")
        t.append(" PAPER ", style="bold black on #f2c45e")
        if s["demo"]:
            t.append(" DEMO DATA ", style="bold white on #8a3ea8")
        if s["paused"]:
            t.append(" ENTRIES PAUSED ", style="bold white on #a83e3e")
        t.append(f"  Polymarket × Kalshi   {datetime.now():%H:%M:%S}")
        if self.attached:
            t.append("  (attached)", style="dim")
        self.query_one("#status", Static).update(t)

    def _wallet(self, s):
        w = s["wallet"]
        eq = w["cash"] + w["locked"]
        tb = Table.grid(padding=(0, 1))
        tb.add_column(style="#8aa2b8")
        tb.add_column(justify="right")
        tb.add_row("bankroll", usd(w["bankroll"]))
        tb.add_row("free cash", usd(w["cash"]))
        tb.add_row("locked in arbs", usd(w["locked"]))
        tb.add_row("expected on settle", Text(f"{w['expected']:+,.2f}", style="green" if w["expected"] >= 0 else "red"))
        tb.add_row("realised", Text(f"{w['realised']:+,.2f}", style="bold green" if w["realised"] >= 0 else "bold red"))
        tb.add_row("open / settled", f"{w['open']} / {w['closed']}")
        tb.add_row("book value", usd(eq))
        self.query_one("#wallet", Panel).update(tb)

    def _scanner(self, s):
        c, st = s["counts"], s["stats"]
        tb = Table.grid(padding=(0, 1))
        tb.add_column(style="#8aa2b8")
        tb.add_column(justify="right")
        tb.add_row("kalshi / poly mkts", f"{c['kalshi']:,} / {c['poly']:,}")
        tb.add_row("matched (confirmed)", f"{c['matches']} ({c['confirmed']})")
        tb.add_row("catalog", ago(st["last_catalog"]))
        tb.add_row("last price scan", ago(st["last_cycle"]))
        tb.add_row("books fetched", f"{st['books']:,}")
        tb.add_row("arbs seen / taken", f"{st['opps_seen']} / {st['entries']}")
        err = Text(f"{s['feed_errors']}", style="red" if s["feed_errors"] else "green")
        tb.add_row("feed errors", err)
        self.query_one("#scanner", Panel).update(tb)

    def _opps(self, s, n):
        tb = Table(expand=True, box=None, header_style="bold #5ec8f2", pad_edge=False)
        cols = [("edge", "right"), ("+$", "right"), ("days", "right")] if self.narrow else \
            [("edge", "right"), ("APR", "right"), ("x", "right"), ("+$", "right"), ("days", "right"), ("legs", "left")]
        for col, j in cols:
            tb.add_column(col, justify=j, no_wrap=True)
        tb.add_column("market", ratio=1, no_wrap=True, overflow="ellipsis")
        rows = s["opps"]
        if not rows:
            tb.add_row(*[""] * len(cols), Text("no pairs priced yet: waiting for catalogs / books", style="dim"))
        for o in rows[:30]:
            if o["profit"] > 0:
                good = o["edge_pct"] >= s["min_edge"] and o["apr_pct"] >= s["min_apr"]
                st = "bold green" if good else "yellow"
                mk = Text(("" if o["confirmed"] else "~") + o["poly"], style="" if o["confirmed"] else "#c8c8a0")
                legs = ("P-YES " if o["direction"] == "PY_KN" else "P-NO ") + f"{o['poly_px']:.2f}+{o['kalshi_px']:.2f}"
                full = [Text(f"{o['edge_pct']:.2f}%", style=st), f"{o['apr_pct']:.0f}%", str(int(o["contracts"])),
                        f"{o['profit']:.2f}", f"{o['days']:.0f}", legs]
                cells = [full[0], full[3], full[4]] if self.narrow else full
            else:
                mk = Text(o["poly"], style="dim")
                cells = [Text(f"Σ{o['top_gross']:.2f}", style="dim"), "", f"{o['days']:.0f}"] if self.narrow else \
                    [Text("—", style="dim"), "", "", "", f"{o['days']:.0f}", Text(f"Σ {o['top_gross']:.3f}", style="dim")]
            tb.add_row(*cells, mk)
        self.query_one("#opps", Panel).update(tb)

    def _positions(self, s, n):
        tb = Table(expand=True, box=None, header_style="bold #5ec8f2", pad_edge=False)
        cols = ["+$", "settles"] if self.narrow else ["side", "x", "cost", "+$", "edge", "settles"]
        for col in cols:
            tb.add_column(col, no_wrap=True)
        tb.add_column("market", ratio=1, no_wrap=True, overflow="ellipsis")
        if not s["positions"]:
            tb.add_row(*[""] * len(cols), Text("none yet", style="dim"))
        for p in s["positions"][-20:]:
            gain = Text(f"{p['profit']:+.2f}", style="green")
            when = datetime.fromtimestamp(p["settle_ts"]).strftime("%d %b %y")
            full = ["PY+KN" if p["direction"] == "PY_KN" else "PN+KY", str(int(p["contracts"])), usd(p["cost"]),
                    gain, f"{p['edge_pct']:.1f}%", when]
            cells = [gain, when] if self.narrow else full
            tb.add_row(*cells, ("" if p["confirmed"] else "~") + p["poly"])
        self.query_one("#positions", Panel).update(tb)

    def _matches(self, s, n):
        tb = Table(expand=True, box=None, header_style="bold #5ec8f2", pad_edge=False, show_lines=False)
        tb.add_column("sim", no_wrap=True)
        tb.add_column("Σ", no_wrap=True)
        tb.add_column("Polymarket / Kalshi", no_wrap=True)
        for m in s["matches"][:30]:
            sim = Text("✔" if m["confirmed"] else f"{m['score']:.2f}", style="green" if m["confirmed"] else "#c8c8a0")
            g = f"{m['gross']:.2f}" if m["gross"] < 9 else "?"
            tb.add_row(sim, g, Text(cut(m["poly"], n) + "\n" + cut(m["kalshi"], n), style="#cfe3f5"))
        self.query_one("#matches", Panel).update(tb)
