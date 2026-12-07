"""Terminal dashboard (Textual). Keys: p pause/resume new entries, x close every pair, q quit
(the bot keeps running when attached)."""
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


def usd(v: float, sign: bool = False) -> str:
    return f"{'+' if sign and v >= 0 else ''}{'-' if v < 0 else ''}${abs(v):,.2f}"


def col(v: float) -> str:
    return "#5ef2a0" if v > 0 else "#f25e5e" if v < 0 else "#9fb3c8"


def ago(ts: float) -> str:
    if not ts:
        return "never"
    s = int(time.time() - ts)
    return f"{s}s ago" if s < 120 else f"{s // 60}m ago"


class Panel(Static):
    def __init__(self, title: str, **kw):
        super().__init__(**kw)
        self.border_title = title


class FundDesk(App):
    CSS = """
    Screen { background: #0a0d12; }
    #status { dock: top; height: 1; background: #142030; color: #cfe3f5; padding: 0 1; }
    Grid#desk { grid-size: 2 3; grid-columns: 1fr 1fr; grid-rows: 11 1fr 1fr; grid-gutter: 0 1; }
    Panel { height: 100%; width: 100%; border: round #2c4058; border-title-color: #5ec8f2; border-title-style: bold; padding: 0 1; overflow: hidden; }
    #cands { row-span: 2; }
    Screen.narrow Grid#desk { grid-size: 1 5; grid-columns: 1fr; grid-rows: 10 1fr 2fr 1fr 8; }
    Screen.narrow #cands { row-span: 1; }
    """
    BINDINGS = [Binding("p", "pause", "pause/resume entries"), Binding("x", "closeall", "close all"),
                Binding("q", "quit", "quit")]

    def __init__(self, provider: Provider, control: Control, attached: bool = False):
        super().__init__()
        self.provider, self.ctl, self.attached = provider, control, attached
        self.narrow = None
        self._confirm_close = 0.0

    def compose(self) -> ComposeResult:
        yield Static("connecting…", id="status")
        with Grid(id="desk"):
            yield Panel("WALLET", id="wallet")
            yield Panel("OPEN PAIRS  (long spot + short perp)", id="positions")
            yield Panel("FUNDING BOARD  (APR paid to shorts)", id="cands")
            yield Panel("CLOSED", id="closed")
            yield Panel("LOG", id="log")
        yield Footer()

    def on_mount(self) -> None:
        self.set_interval(2, self.refresh_data)
        self.call_later(self.refresh_data)

    def on_resize(self, event) -> None:
        narrow = event.size.width < 100
        if narrow != self.narrow:
            self.narrow = narrow
            self.screen.set_class(narrow, "narrow")

    async def action_pause(self):
        await self.ctl("pause")

    async def action_closeall(self):
        if time.time() - self._confirm_close > 5:
            self._confirm_close = time.time()
            self.notify("press x again within 5s to close EVERY pair and pause", severity="warning")
            return
        self.notify("closing all pairs…")
        await self.ctl("closeall")

    async def refresh_data(self) -> None:
        try:
            s = await self.provider()
        except Exception as e:  # noqa: BLE001
            self.query_one("#status", Static).update(
                Text(f" engine not reachable ({e}). Is the fundbot service running?", style="bold red"))
            return
        self.draw_status(s)
        self.draw_wallet(s)
        self.draw_positions(s)
        self.draw_cands(s)
        self.draw_closed(s)
        self.query_one("#log", Panel).update(
            Text("\n".join(s["log"][-40:]), style="#9fb3c8", no_wrap=True, overflow="ellipsis"))

    def draw_status(self, s):
        t = Text()
        t.append(" FUNDBOT ", style="bold black on #5ec8f2")
        live = s["mode"] == "live"
        t.append(" LIVE " if live else " PAPER ", style="bold white on #c23b3b" if live else "bold black on #f2c45e")
        if s["demo"]:
            t.append(" DEMO DATA ", style="bold white on #8a3ea8")
        if s["paused"]:
            t.append(" ENTRIES PAUSED ", style="bold white on #a83e3e")
        t.append(f"  {datetime.now():%H:%M:%S}  scan {ago(s['last_cycle'])}  {s['pairs']} coins")
        if s["api_errors"]:
            t.append(f"  api errors {s['api_errors']}", style="#f2c45e")
        if s.get("warning"):
            t.append(f"  {s['warning']}", style="bold #f25e5e")
        self.query_one("#status", Static).update(t)

    def draw_wallet(self, s):
        w = s["wallet"]
        days = max((time.time() - w["since"]) / 86400, 1 / 24)
        tb = Table.grid(padding=(0, 1))
        tb.add_column(style="#7f93a8")
        tb.add_column(justify="right")
        tb.add_row("equity", Text(usd(w["equity"]), style="bold"))
        tb.add_row("P&L", Text(f"{usd(w['pnl'], True)}  ({w['pnl'] / w['start'] * 100:+.2f}%)" if w["start"] else "-",
                               style=col(w["pnl"])))
        tb.add_row("funding in", Text(usd(w["funding"], True), style=col(w["funding"])))
        tb.add_row("fees paid", Text(usd(-w["fees"]), style="#f2a65e"))
        tb.add_row("pace", Text(f"{w['pnl'] / w['start'] / days * 365 * 100:+.1f}% / yr" if w["start"] else "-",
                                style=col(w["pnl"])))
        tb.add_row("pairs", f"{w['open']}/{w['slots']}  short {w['lev']}x")
        tb.add_row("running", f"{days:.1f} days")
        b = w.get("balances")
        if b:
            tb.add_row("exchange", f"spot ${b.get('USDC', 0):,.0f} perp ${b.get('perp_value', 0):,.0f}")
        self.query_one("#wallet", Panel).update(tb)

    def draw_positions(self, s):
        if not s["positions"]:
            self.query_one("#positions", Panel).update(
                Text("no pairs open yet: waiting for a coin whose funding clears the entry rules", style="#7f93a8"))
            return
        tb = Table(box=None, padding=(0, 1), header_style="#7f93a8", expand=True)
        wide = self.query_one("#positions", Panel).size.width >= 72
        cols = ["coin", "size", "held", "funding", "price", "now", "avg", "liq"]
        if wide:
            cols[5:5] = ["plan"]
        for c in cols:
            tb.add_column(c, justify="left" if c == "coin" else "right", no_wrap=True)
        for p in s["positions"]:
            row = [Text(p["coin"], style="bold"), usd(p["notional"]), f"{p['held_h']:.0f}h",
                   Text(usd(p["funding"], True), style=col(p["funding"])),
                   Text(usd(p["price_pnl"], True), style=col(p["price_pnl"])),
                   f"{p['now_apr']:.0f}%" if p["now_apr"] is not None else "-", f"{p['avg_apr']:.0f}%",
                   Text(f"+{p['liq_dist']:.0f}%", style="#f25e5e" if p["liq_dist"] < 20 else "#9fb3c8")]
            if wide:
                row[5:5] = [f"{p['exp_apr']:.0f}%"]
            tb.add_row(*row)
        self.query_one("#positions", Panel).update(tb)

    def draw_cands(self, s):
        tb = Table(box=None, padding=(0, 1), header_style="#7f93a8", expand=True)
        cols = ["coin", "now", "24h", "3d", "plan", "b/even", "status"]
        for c in cols:
            tb.add_column(c, justify="left" if c in ("coin", "status") else "right", no_wrap=c != "status")
        f = lambda v: "-" if v is None else f"{v:.0f}%"
        for c in s["cands"][: 14 if self.narrow else 22]:
            status = Text("ready", style="#5ef2a0") if c["ok"] else Text(c["why"], style="#7f93a8")
            tb.add_row(Text(c["coin"], style="bold" if c["ok"] else ""), Text(f(c["now_apr"]), style=col(c["now_apr"])),
                       f(c["a24"]), f(c["a72"]), Text(f(c["exp_apr"]), style=col(c["exp_apr"])),
                       "-" if c["breakeven_h"] is None else f"{c['breakeven_h']:.0f}h", status)
        self.query_one("#cands", Panel).update(tb)

    def draw_closed(self, s):
        if not s["closed"]:
            self.query_one("#closed", Panel).update(Text("nothing closed yet", style="#7f93a8"))
            return
        tb = Table(box=None, padding=(0, 1), header_style="#7f93a8", expand=True)
        for c in ("coin", "held", "funding", "fees", "net", "why"):
            tb.add_column(c, justify="left" if c in ("coin", "why") else "right", no_wrap=True)
        for r in reversed(s["closed"]):
            tb.add_row(r["coin"], f"{r['held_h']:.0f}h", usd(r["funding"], True), usd(-r["fees"]),
                       Text(usd(r["pnl"], True), style=col(r["pnl"])), r["reason"])
        self.query_one("#closed", Panel).update(tb)
