"""Terminal dashboard (Textual). Keys: p pause/resume, f flatten (close everything), r refresh races, q quit.
Quitting the dashboard leaves the bot running."""
from __future__ import annotations

import time
from datetime import datetime
from typing import Awaitable, Callable

from rich.table import Table
from rich.text import Text
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.widgets import Footer, Static

Provider = Callable[[], Awaitable[dict]]
Control = Callable[[str], Awaitable[None]]


def mmss(s: float) -> str:
    neg = s < 0
    s = abs(int(s))
    out = f"{s // 60}:{s % 60:02d}" if s < 3600 else f"{s // 3600}h{(s % 3600) // 60:02d}"
    return ("-" if neg else "") + out


def money(x: float | None) -> Text:
    if x is None:
        return Text("-")
    return Text(f"{x:+.2f}", style="green" if x > 0.004 else ("red" if x < -0.004 else ""))


def k(x: float | None) -> str:
    if x is None:
        return "hidden"
    return f"£{x / 1000:.0f}k" if x >= 1000 else f"£{x:.0f}"


class Panel(Static):
    def __init__(self, title: str, **kw):
        super().__init__(**kw)
        self.border_title = title


class BfDesk(App):
    CSS = """
    Screen { background: #0c0d12; }
    #status { dock: top; height: 1; background: #1b2033; color: #dfe4f5; padding: 0 1; }
    #desk { height: 1fr; }
    #left { width: 2fr; }
    #right { width: 1.2fr; }
    #ladder { height: 15; }
    #pnl { height: 12; }
    Panel { height: 1fr; width: 1fr; border: round #3a4a7a; border-title-color: #ffb83f; border-title-style: bold; padding: 0 1; overflow: hidden; }
    Screen.narrow #desk { layout: vertical; }
    Screen.narrow #left { width: 100%; height: auto; }
    Screen.narrow #right { width: 100%; height: 1fr; }
    Screen.narrow #ladder { height: 13; }
    Screen.narrow #trades { height: 10; }
    Screen.narrow #pnl { height: 10; }
    Screen.narrow #races { display: none; }
    """
    BINDINGS = [Binding("p", "pause", "pause"), Binding("f", "flatten", "flatten"),
                Binding("r", "refresh", "races"), Binding("q", "quit", "quit")]

    def __init__(self, provider: Provider, control: Control, attached: bool = False):
        super().__init__()
        self.provider, self.ctl, self.attached = provider, control, attached
        self.narrow = None

    def compose(self) -> ComposeResult:
        yield Static("connecting…", id="status")
        with Horizontal(id="desk"):
            with Vertical(id="left"):
                yield Panel("NEXT RACE", id="ladder")
                yield Panel("TRADES", id="trades")
            with Vertical(id="right"):
                yield Panel("PROFIT / LOSS", id="pnl")
                yield Panel("RACES", id="races")
                yield Panel("LOG", id="log")
        yield Footer()

    def on_mount(self) -> None:
        self.set_interval(1.0, self.refresh_data)
        self.call_later(self.refresh_data)

    def on_resize(self, event) -> None:
        narrow = event.size.width < 110
        if narrow != self.narrow:
            self.narrow = narrow
            self.screen.set_class(narrow, "narrow")

    async def action_pause(self):
        await self.ctl("pause")

    async def action_flatten(self):
        await self.ctl("flatten")
        self.notify("flatten toggled: closes all trades and stops new ones (press f again to undo)")

    async def action_refresh(self):
        await self.ctl("refresh")

    async def refresh_data(self) -> None:
        try:
            s = await self.provider()
        except Exception as e:  # noqa: BLE001
            self.query_one("#status", Static).update(
                Text(f" bot not reachable ({e}). Is it running? systemctl status bfbot", style="bold red"))
            return
        self._status(s)
        self._ladder(s)
        self._trades(s)
        self._pnl(s)
        self._races(s)
        lp = self.query_one("#log", Panel)
        n = max(1, lp.size.height - 2)
        lp.update(Text("\n".join(s["log"][-n:]), style="#9aa5c4", no_wrap=True, overflow="ellipsis"))

    def _status(self, s):
        t = Text()
        t.append(" BETFAIR ", style="bold black on #ffb83f")
        if s["mode"] == "live":
            t.append(" LIVE MONEY ", style="bold white on #c0392b")
        else:
            t.append(" PAPER ", style="bold black on #7fd1ff")
        if s["demo"]:
            t.append(" DEMO DATA ", style="bold white on #8a3ea8")
        if s["delayed"]:
            t.append(" DELAYED KEY ", style="bold black on #f2c45e")
        if not s["login_ok"]:
            t.append(f" {s['login_error'] or 'logging in…'} ", style="bold white on #a83e3e")
        if s["live_block"]:
            t.append(f" LIVE BLOCKED: {s['live_block']} ", style="bold white on #a83e3e")
        if s["paused"]:
            t.append(" PAUSED ", style="bold white on #a83e3e")
        if s["flatten"]:
            t.append(" FLATTENING ", style="bold white on #a83e3e")
        if s["loss_hit"]:
            t.append(" DAILY LOSS LIMIT HIT ", style="bold white on #a83e3e")
        t.append(f"  £{s['stake']:.0f}/trade  {datetime.now():%H:%M:%S}")
        if self.attached:
            t.append("  (attached)", style="dim")
        self.query_one("#status", Static).update(t)

    def _ladder(self, s):
        p = self.query_one("#ladder", Panel)
        f = s["focus"]
        if not f:
            nxt = next((r for r in s["races"] if r["secs"] > 0), None)
            msg = "No race in the trading window."
            if nxt:
                msg += f"\nNext: {nxt['name']} in {mmss(nxt['secs'])}. The bot starts watching 10 min before the off."
            p.border_title = "NEXT RACE"
            p.update(Text(msg, style="dim"))
            return
        p.border_title = f"{f['name']}  off in {mmss(f['secs'])}  matched {k(f['matched'])}"
        tb = Table(expand=True, box=None, header_style="bold #ffb83f", pad_edge=False)
        tb.add_column("horse", ratio=1, no_wrap=True, overflow="ellipsis")
        tb.add_column("back", justify="right", style="bold #7fd1ff", no_wrap=True)
        if not self.narrow:
            tb.add_column("£", justify="right", style="#7fa0c4", no_wrap=True)
        tb.add_column("lay", justify="right", style="bold #f5a3c7", no_wrap=True)
        if not self.narrow:
            tb.add_column("£", justify="right", style="#c48aa6", no_wrap=True)
        tb.add_column("wom", justify="right", no_wrap=True)
        tb.add_column("move", justify="right", no_wrap=True)
        tb.add_column("", no_wrap=True)
        for r in f["rows"]:
            mom = r["mom"]
            mv = Text("…" if mom is None else f"{mom:+.0f}t",
                      style="dim" if mom is None else ("green" if mom < 0 else ("red" if mom > 0 else "")))
            wom = Text(f"{r['wom']:+.2f}", style="green" if r["wom"] > 0.25 else ("red" if r["wom"] < -0.25 else "dim"))
            tag = Text(r["pos"], style="bold #ffb83f") if r["pos"] else Text(r["signal"], style="#ffb83f")
            cells = [r["name"], f"{r['back']:.2f}" if r["back"] else "-"]
            if not self.narrow:
                cells.append(f"{r['back_sz']:.0f}")
            cells.append(f"{r['lay']:.2f}" if r["lay"] else "-")
            if not self.narrow:
                cells.append(f"{r['lay_sz']:.0f}")
            tb.add_row(*cells, wom, mv, tag)
        p.update(tb)

    def _trades(self, s):
        tb = Table(expand=True, box=None, header_style="bold #ffb83f", pad_edge=False)
        tb.add_column("", no_wrap=True)
        tb.add_column("horse", ratio=1, no_wrap=True, overflow="ellipsis")
        tb.add_column("in", justify="right", no_wrap=True)
        if not self.narrow:
            tb.add_column("target", justify="right", no_wrap=True)
            tb.add_column("held", justify="right", no_wrap=True)
            tb.add_column("result", no_wrap=True)
        tb.add_column("£", justify="right", no_wrap=True)
        rows = [(t, True) for t in s["open"]] + [(t, False) for t in s["recent"]]
        if not rows:
            tb.add_row("", Text("no trades yet", style="dim"), "", *([""] * 3 if not self.narrow else []), "")
        for t, is_open in rows[:20]:
            side = Text(("B " if t["side"] == "BACK" else "L ") + ("●" if is_open else " "),
                        style="bold #7fd1ff" if t["side"] == "BACK" else "bold #f5a3c7")
            cells = [side, t["runner"], f"{t['entry']:.2f}"]
            if not self.narrow:
                cells += [f"{t['target']:.2f}", mmss(t["age"]), Text(t["state"] if is_open else t["reason"],
                                                                      style="#ffb83f" if is_open else "dim")]
            tb.add_row(*cells, money(t["value"]))
        self.query_one("#trades", Panel).update(tb)

    def _pnl(self, s):
        d, tot = s["today"], s["total"]
        tb = Table.grid(padding=(0, 1))
        tb.add_column(style="#9aa5c4")
        tb.add_column(justify="right")
        tb.add_column(justify="right", style="dim")
        tb.add_row("", Text("today", style="bold"), "all time")
        tb.add_row("net (after comm.)", money(d["net"]), f"{tot['net']:+.2f}")
        tb.add_row("commission", f"{d['commission']:.2f}", f"{tot['commission']:.2f}")
        tb.add_row("trades", str(d["trades"]), str(tot["trades"]))
        tb.add_row("won / lost / flat", f"{d['wins']}/{d['losses']}/{d['scratches']}",
                   f"{tot['wins']}/{tot['losses']}/{tot['scratches']}")
        tb.add_row("waiting on result", money(s["pending"]), f"{s['pending_races']} races")
        tb.add_row("open trades", money(s["open_value"]), str(len(s["open"])))
        tb.add_row("loss limit", f"-{s['loss_limit']:.0f}", "")
        if s["balance"] is not None:
            tb.add_row("Betfair balance", f"£{s['balance']:.2f}", f"exp £{s['exposure'] or 0:.2f}")
        self.query_one("#pnl", Panel).update(tb)

    def _races(self, s):
        tb = Table(expand=True, box=None, header_style="bold #ffb83f", pad_edge=False)
        for c, j in (("off", "right"), ("race", "left"), ("in", "right"), ("matched", "right"), ("", "left")):
            tb.add_column(c, justify=j, no_wrap=True, ratio=1 if c == "race" else None, overflow="ellipsis")
        if not s["races"]:
            tb.add_row("", Text("no races found yet", style="dim"), "", "", "")
        for r in s["races"]:
            st = r["state"] + (f" {r['trades']}t" if r["trades"] else "")
            tb.add_row(time.strftime("%H:%M", time.localtime(r["start"])), r["name"][6:], mmss(r["secs"]),
                       k(r["matched"]), Text(st, style="#ffb83f" if r["state"] == "trading" else "dim"))
        self.query_one("#races", Panel).update(tb)
