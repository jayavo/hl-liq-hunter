"""Terminal dashboard (Textual). Keys: p pause/resume (pausing flattens), c re-centre the grid,
a re-arm now (skip cooldown / daily halt), q quit (the engine keeps running when attached)."""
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
BLOCKS = "▁▂▃▄▅▆▇█"
PHASE_STYLE = {"running": "bold black on #4fd18b", "waiting": "bold black on #f2c45e",
               "cooldown": "bold white on #c2672f", "halted": "bold white on #a83e3e",
               "starting": "bold black on #9fb3c8"}


def usd(v: float, sign: bool = False) -> str:
    return f"{'+' if sign and v >= 0 else ''}{'-' if v < 0 else ''}${abs(v):,.2f}"


def pnl(v: float, bold: bool = False) -> Text:
    return Text(usd(v, True), style=("bold " if bold else "") + ("#4fd18b" if v >= 0 else "#ff6b6b"))


def dur(s: float) -> str:
    s = int(s)
    if s < 3600:
        return f"{s // 60}m"
    if s < 86400:
        return f"{s // 3600}h{(s % 3600) // 60:02d}m"
    return f"{s // 86400}d{(s % 86400) // 3600}h"


def px(v: float) -> str:
    return f"{v:,.2f}" if v >= 100 else f"{v:.5g}"


def spark(vals: list[float], width: int) -> str:
    if len(vals) < 2:
        return ""
    if len(vals) > width:
        step = len(vals) / width
        vals = [vals[int(i * step)] for i in range(width)]
    lo, hi = min(vals), max(vals)
    rng = hi - lo or 1
    return "".join(BLOCKS[int((v - lo) / rng * (len(BLOCKS) - 1))] for v in vals)


class Panel(Static):
    def __init__(self, title: str, **kw):
        super().__init__(**kw)
        self.border_title = title


class GridDesk(App):
    CSS = """
    Screen { background: #0a0d12; }
    #status { dock: top; height: 1; background: #142030; color: #cfe3f5; padding: 0 1; }
    Grid#desk { grid-size: 3 3; grid-columns: 1fr 1fr 1fr; grid-rows: 12 11 1fr; grid-gutter: 0 1; }
    Panel { height: 100%; width: 100%; border: round #2c4058; border-title-color: #5ec8f2; border-title-style: bold; padding: 0 1; overflow: hidden; }
    #ladder { row-span: 3; }
    Screen.narrow Grid#desk { grid-size: 1 5; grid-columns: 1fr; grid-rows: 9 11 1fr 8 6; }
    Screen.narrow #ladder { row-span: 1; }
    Screen.narrow #stats, Screen.narrow #chart { display: none; }
    """
    BINDINGS = [Binding("p", "pause", "pause/resume"), Binding("c", "recenter", "re-centre"),
                Binding("a", "rearm", "re-arm now"), Binding("q", "quit", "quit")]

    def __init__(self, provider: Provider, control: Control, attached: bool = False):
        super().__init__()
        self.provider, self.ctl, self.attached = provider, control, attached
        self.narrow = None

    def compose(self) -> ComposeResult:
        yield Static("connecting…", id="status")
        with Grid(id="desk"):
            yield Panel("WALLET", id="wallet")
            yield Panel("RISK", id="risk")
            yield Panel("GRID LADDER", id="ladder")
            yield Panel("STATS", id="stats")
            yield Panel("PRICE 4h · EQUITY", id="chart")
            yield Panel("FILLS", id="fills")
            yield Panel("LOG", id="log")
        yield Footer()

    def on_mount(self) -> None:
        self.set_interval(1.0, self.refresh_data)
        self.call_later(self.refresh_data)

    def on_resize(self, event) -> None:
        narrow = event.size.width < 110 or event.size.height < 40
        if narrow != self.narrow:
            self.narrow = narrow
            self.screen.set_class(narrow, "narrow")

    async def action_pause(self):
        await self.ctl("pause")

    async def action_recenter(self):
        self.notify("closing the grid; it re-centres on the current price if the trend filter allows")
        await self.ctl("recenter")

    async def action_rearm(self):
        self.notify("skipping cooldown / daily halt")
        await self.ctl("rearm")

    async def refresh_data(self) -> None:
        try:
            s = await self.provider()
        except Exception as e:  # noqa: BLE001
            self.query_one("#status", Static).update(
                Text(f" engine not reachable ({e}). Is the hlgrid service running?", style="bold red"))
            return
        self._status(s)
        self._wallet(s)
        self._risk(s)
        self._ladder(s)
        self._stats(s)
        self._chart(s)
        self._fills(s)
        lines = s["log"][-40:][::-1]          # newest first so it is always visible
        self.query_one("#log", Panel).update(Text("\n".join(lines), style="#9fb3c8", no_wrap=True, overflow="ellipsis"))

    # ------------------------------------------------------------------ panels
    def _status(self, s):
        t = Text()
        t.append(" HL-GRID ", style="bold black on #5ec8f2")
        t.append(f" {s['mode'].upper()} ", style="bold black on #f2c45e" if s["mode"] == "paper" else "bold white on #d0342c")
        if s["demo"]:
            t.append(" DEMO DATA ", style="bold white on #8a3ea8")
        t.append(f" {s['phase'].upper()} ", style=PHASE_STYLE.get(s["phase"], ""))
        if s["mode"] == "live" and s["grid"] and not s["protected"]:
            t.append(" NO EXCHANGE STOP ", style="bold white on #d0342c")
        t.append(f"  {s['coin']} {px(s['mid'])}" if s["mid"] else f"  {s['coin']} …")
        if s["reason"]:
            t.append(f"  {s['reason']}", style="#f2c45e")
        t.append(f"  {datetime.now():%H:%M:%S}", style="dim")
        if self.attached:
            t.append(" (attached)", style="dim")
        self.query_one("#status", Static).update(t)

    def _kv(self) -> Table:
        tb = Table.grid(padding=(0, 1), expand=True)
        tb.add_column(style="#8aa2b8", no_wrap=True)
        tb.add_column(justify="right", no_wrap=True)
        return tb

    def _wallet(self, s):
        b = s["book"]
        tb = self._kv()
        tb.add_row("equity", Text(usd(s["equity"]), style="bold"))
        tb.add_row("total P&L", pnl(s["equity"] - s["start_equity"], True))
        tb.add_row("today (UTC)", pnl(s["equity"] - s["day_start"]))
        tb.add_row("realised / fees", Text.assemble(pnl(b["realised"]), " / ", Text(usd(b["fees"]), style="#ff9f6b")))
        tb.add_row("funding", pnl(b["funding"]))
        tb.add_row("position", f"{b['pos']:+.5g} {s['coin']}" + (f" @ {px(b['avg'])}" if b["pos"] else ""))
        tb.add_row("unrealised", pnl(b["upnl"]))
        self.query_one("#wallet", Panel).update(tb)

    def _risk(self, s):
        g, c = s["grid"], s["cfg"]
        tb = self._kv()
        if g:
            mid = s["mid"]
            tb.add_row("range", f"{px(g['levels'][0])} – {px(g['levels'][-1])}")
            tb.add_row("stop-outs at", Text(f"{px(g['lower_stop'])} / {px(g['upper_stop'])}", style="#ff9f6b"))
            dn, up = (mid / g["lower_stop"] - 1) * 100, (g["upper_stop"] / mid - 1) * 100
            tb.add_row("room to stop", Text(f"-{dn:.2f}% / +{up:.2f}%", style="#ff6b6b" if min(dn, up) < c["spacing"] else ""))
            units = g["n"] - g["gap"]
            tb.add_row("inventory", f"{units:+d} of ±{g['n']} levels")
            tb.add_row("per round trip", Text(usd(g["trip"], True), style="#4fd18b"))
            ratio = g["worst"] / g["trip"] if g["trip"] > 0 else 0
            tb.add_row("worst stop-out", Text(f"-{usd(g['worst'])} = {ratio:.0f} trips", style="#ff6b6b"))
        else:
            tb.add_row("grid", Text("off", style="dim"))
            tb.add_row("plan", f"{c['levels']}×2 levels, {c['spacing']}% apart")
            tb.add_row("size", f"${c['order_usd']:.0f} per level")
        tr = s["trend"]
        tb.add_row(f"trend {s['trend_window']}m", Text("…" if tr is None else f"{tr:+.2f}% (max ±{s['trend_max']}%)",
                                                     style="#ff6b6b" if tr is not None and abs(tr) > s["trend_max"] else ""))
        day = s["equity"] - s["day_start"]
        tb.add_row("daily loss used", f"{max(0.0, -day) / s['daily_limit'] * 100:.0f}% of ${s['daily_limit']:.0f}")
        self.query_one("#risk", Panel).update(tb)

    def _ladder(self, s):
        g, mid = s["grid"], s["mid"]
        out = Text(no_wrap=True)
        if not g:
            out.append("no grid resting\n\n", style="dim")
            out.append(f"{s['phase']}: {s['reason'] or '…'}", style="#f2c45e")
            self.query_one("#ladder", Panel).update(out)
            return
        des = {int(k): v for k, v in g["desired"].items()}
        rows = []
        rows.append((g["upper_stop"], Text(f"  ✖ STOP  {px(g['upper_stop']):>12}", style="#ff6b6b")))
        for i in range(len(g["levels"]) - 1, -1, -1):
            lv = g["levels"][i]
            side = des.get(i)
            if side == "S":
                t = Text(f"  ▼ sell  {px(lv):>12}", style="#ff8f8f")
            elif side == "B":
                t = Text(f"  ▲ buy   {px(lv):>12}", style="#7fe0a8")
            else:
                t = Text(f"  · gap   {px(lv):>12}", style="dim")
            if i == g["n"]:
                t.append("  centre", style="dim")
            rows.append((lv, t))
        rows.append((g["lower_stop"], Text(f"  ✖ STOP  {px(g['lower_stop']):>12}", style="#ff6b6b")))
        lines: list[Text] = []
        mid_row = Text(f"▶ mid    {px(mid):>12}", style="bold #5ec8f2")
        m = -1
        for lv, t in rows:
            if m < 0 and mid >= lv:
                m = len(lines)
                lines.append(mid_row)
            lines.append(t)
        if m < 0:
            m = len(lines)
            lines.append(mid_row)
        room = self.query_one("#ladder", Panel).size.height - 4
        if room > 4 and len(lines) > room:      # small screens: keep the rows around the price
            lo = max(0, min(m - room // 2, len(lines) - room))
            lines = lines[lo:lo + room]
        for t in lines:
            out.append_text(t)
            out.append("\n")
        units = g["n"] - g["gap"]
        out.append(f"\n{units:+d} units = {units * g['unit']:+.5g} {s['coin']}", style="#cfe3f5")
        self.query_one("#ladder", Panel).update(out)

    def _stats(self, s):
        st = s["stats"]
        tb = self._kv()
        tb.add_row("round trips", f"{st['trips']}")
        tb.add_row("grid profit", pnl(st["grid_profit"]))
        tb.add_row("stop-outs", Text(f"{st['stops']}", style="#ff6b6b" if st["stops"] else ""))
        tb.add_row("lost at stops", Text(f"-{usd(st['stop_loss'])}", style="#ff6b6b" if st["stop_loss"] else ""))
        on = st["running_s"] / s["uptime"] * 100 if s["uptime"] else 0
        tb.add_row("grid on", f"{on:.0f}% of {dur(s['uptime'])}")
        tb.add_row("fills / grids", f"{st['fills']} / {st['grids']}")
        age = s["data_age"]
        feed = Text("ok" if age is not None and age < 15 else "stale", style="#4fd18b" if age is not None and age < 15 else "#ff6b6b")
        tb.add_row("feed", Text.assemble(feed, f"  {s['trades_seen']:,} trades, {s['ws']['reconnects']} reconnects"))
        self.query_one("#stats", Panel).update(tb)

    def _chart(self, s):
        w = max(10, self.query_one("#chart", Panel).size.width - 1)
        t = Text(no_wrap=True)
        cl = s["closes"]
        if cl:
            t.append(spark(cl, w) + "\n", style="#5ec8f2")
            t.append(f"lo {px(min(cl))}  hi {px(max(cl))}  ({(max(cl) / min(cl) - 1) * 100:.2f}%)\n", style="dim")
        eq = s["equity_hist"]
        if len(eq) > 1:
            t.append(spark(eq, w) + "\n", style="#4fd18b" if eq[-1] >= eq[0] else "#ff6b6b")
            t.append(f"equity {usd(min(eq))} – {usd(max(eq))}, 5-min samples", style="dim")
        else:
            t.append("equity curve appears after 10 minutes", style="dim")
        self.query_one("#chart", Panel).update(t)

    def _fills(self, s):
        tb = Table(expand=True, box=None, header_style="bold #5ec8f2", pad_edge=False)
        for col, j in (("time", "left"), ("side", "left"), ("price", "right"), ("size", "right"), ("P&L", "right")):
            tb.add_column(col, justify=j, no_wrap=True)
        rows = s["fills"][-12:][::-1]
        if not rows:
            tb.add_row(Text("no fills yet", style="dim"), "", "", "", "")
        for f in rows:
            side = Text(("STOP " if f["kind"] == "stop" else "") + ("BUY" if f["side"] == "B" else "SELL"),
                        style="bold #ff6b6b" if f["kind"] == "stop" else ("#7fe0a8" if f["side"] == "B" else "#ff8f8f"))
            tb.add_row(time.strftime("%H:%M:%S", time.localtime(f["ts"])), side, px(f["px"]), f"{f['sz']:.5g}",
                       pnl(f["pnl"] - f["fee"]) if f["pnl"] else Text(f"-{usd(f['fee'])}", style="dim"))
        self.query_one("#fills", Panel).update(tb)
