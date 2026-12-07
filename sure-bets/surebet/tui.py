"""Terminal dashboard (Textual). Keys: up/down pick an arb, s scan now, p pause, q quit (scanner keeps running)."""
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

from .arb import Arb, Leg, outcome_table

Provider = Callable[[], Awaitable[dict]]
Control = Callable[[str], Awaitable[None]]

SHORT = {"williamhill": "WillHill", "paddypower": "PaddyP", "betfair_ex_uk": "BF-exch", "betfair_ex_eu": "BF-exch",
         "betfair_sb_uk": "BF-sbk", "betfred_uk": "Betfred", "ladbrokes_uk": "Ladbrokes", "unibet_uk": "Unibet",
         "betvictor": "BetVictor", "boylesports": "Boyle", "livescorebet": "LiveScore", "sport888": "888",
         "betano_uk": "Betano", "virginbet": "Virgin", "smarkets": "Smarkets", "matchbook": "Matchbook",
         "skybet": "SkyBet", "coral": "Coral", "betway": "Betway", "grosvenor": "Grosvenor", "casumo": "Casumo",
         "leovegas": "LeoVegas"}


def bk(b: str) -> str:
    return SHORT.get(b, b)


def ago(ts: float) -> str:
    if not ts:
        return "never"
    s = int(time.time() - ts)
    return f"{s}s ago" if s < 120 else (f"{s // 60}m ago" if s < 7200 else f"{s // 3600}h ago")


def until(ts: float) -> str:
    s = int(ts - time.time())
    if s <= 0:
        return "now"
    return f"{s}s" if s < 120 else (f"{s // 60}m" if s < 7200 else f"{s // 3600}h{(s % 3600) // 60:02d}m")


def dur(s: float) -> str:
    s = int(s)
    return f"{s}s" if s < 120 else (f"{s // 60}m" if s < 7200 else f"{s // 3600}h")


class Panel(Static):
    def __init__(self, title: str, **kw):
        super().__init__(**kw)
        self.border_title = title


class BetDesk(App):
    CSS = """
    Screen { background: #0b0f0c; }
    #status { dock: top; height: 1; background: #13261a; color: #d4efd9; padding: 0 1; }
    #desk { height: 1fr; }
    #left { width: 2fr; }
    #right { width: 1.2fr; }
    #top { height: 10; }
    Panel { height: 1fr; width: 1fr; border: round #2d5a3a; border-title-color: #6fe08f; border-title-style: bold; padding: 0 1; overflow: hidden; }
    Screen.narrow #desk { layout: vertical; }
    Screen.narrow #left { width: 100%; height: 1fr; }
    Screen.narrow #right { width: 100%; height: 24; }
    Screen.narrow #top { height: 7; }
    Screen.narrow #sports { display: none; }
    Screen.narrow #slip { height: 17; }
    """
    BINDINGS = [Binding("up,k", "move(-1)", "prev", show=False), Binding("down,j", "move(1)", "next", show=False),
                Binding("s", "scan", "scan now"), Binding("p", "pause", "pause"), Binding("q", "quit", "quit")]

    def __init__(self, provider: Provider, control: Control, attached: bool = False):
        super().__init__()
        self.provider, self.ctl, self.attached = provider, control, attached
        self.narrow = None
        self.sel = 0
        self.last: dict | None = None

    def compose(self) -> ComposeResult:
        yield Static("connecting…", id="status")
        with Horizontal(id="desk"):
            with Vertical(id="left"):
                with Horizontal(id="top"):
                    yield Panel("API CREDITS", id="quota")
                    yield Panel("SPORTS", id="sports")
                yield Panel("SURE BETS (profit after commission)", id="opps")
            with Vertical(id="right"):
                yield Panel("BET SLIP (↑↓ to pick)", id="slip")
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

    async def action_scan(self):
        self.notify("scanning the next sport now (uses credits)")
        await self.ctl("scan")

    def action_move(self, d: int):
        self.sel = max(0, self.sel + d)
        if self.last:
            self._render(self.last)

    async def refresh_data(self) -> None:
        try:
            s = await self.provider()
        except Exception as e:  # noqa: BLE001
            self.query_one("#status", Static).update(Text(f" scanner not reachable ({e}). Is the surebet service running?", style="bold red"))
            return
        self.last = s
        self._render(s)

    def _render(self, s: dict) -> None:
        self.sel = min(self.sel, max(0, len(s["opps"]) - 1))
        self._status(s)
        self._quota(s)
        self._sports(s)
        self._opps(s)
        self._slip(s)
        lp = self.query_one("#log", Panel)
        n = max(1, lp.size.height - 2)
        lp.update(Text("\n".join(s["log"][-n:]), style="#a9c4b0", no_wrap=True, overflow="ellipsis"))

    def _status(self, s):
        t = Text()
        t.append(" SURE-BETS ", style="bold black on #6fe08f")
        t.append(" ALERTS ONLY ", style="bold black on #f2c45e")
        if s["demo"]:
            t.append(" DEMO DATA ", style="bold white on #8a3ea8")
        if s["paused"]:
            t.append(" PAUSED ", style="bold white on #a83e3e")
        if not s["has_key"]:
            t.append(" NO API KEY: run betkey YOUR_KEY ", style="bold white on #a83e3e")
        t.append(f"  £{s['stake']:.0f} per arb   {datetime.now():%H:%M:%S}")
        if self.attached:
            t.append("  (attached)", style="dim")
        self.query_one("#status", Static).update(t)

    def _quota(self, s):
        q, st = s["quota"], s["stats"]
        tb = Table.grid(padding=(0, 1))
        tb.add_column(style="#8fb59a")
        tb.add_column(justify="right")
        rem = "?" if q["remaining"] is None else f"{q['remaining']:,}"
        tb.add_row("credits left", Text(rem, style="red" if q["remaining"] is not None and q["remaining"] < 20 else "bold"))
        tb.add_row("cost per call", str(q["cost"]))
        tb.add_row("one call every", dur(q["interval"]))
        tb.add_row("next call in", until(q["next_call"]) if q["next_call"] else "-")
        tb.add_row("resets", datetime.fromtimestamp(q["reset"]).strftime("%d %b"))
        tb.add_row("calls / errors", f"{st['calls']} / {st['errors']}")
        tb.add_row("arbs found", f"{st['found']}  (alerts {st['alerts']}{'' if s['telegram'] else ', telegram off'})")
        self.query_one("#quota", Panel).update(tb)

    def _sports(self, s):
        tb = Table(expand=True, box=None, header_style="bold #6fe08f", pad_edge=False)
        for c, j in (("sport", "left"), ("ev", "right"), ("bks", "right"), ("best", "right"), ("scanned", "right")):
            tb.add_column(c, justify=j, no_wrap=True)
        for sp in s["sports"]:
            b = s["by_sport"].get(sp)
            name = sp.replace("soccer_", "").replace("basketball_", "").replace("icehockey_", "").replace("americanfootball_", "")
            if not b:
                tb.add_row(name, "", "", "", Text("waiting", style="dim"))
            elif b.get("error"):
                tb.add_row(name, "", "", "", Text("error", style="red"))
            else:
                best = b["best_pct"]
                col = "bold green" if best >= 0 else ("yellow" if best > -1.5 else "#8fb59a")
                tb.add_row(name, str(b["events"]), str(b["books"]), Text(f"{best:+.2f}%" if best > -99 else "-", style=col), ago(b["ts"]))
        for sp in s["inactive"]:
            tb.add_row(Text(sp, style="dim"), "", "", "", Text("off-season", style="dim"))
        self.query_one("#sports", Panel).update(tb)

    def _opps(self, s):
        tb = Table(expand=True, box=None, header_style="bold #6fe08f", pad_edge=False)
        cols = [("", "left"), ("profit", "right"), ("+£", "right"), ("kick-off", "right")]
        if not self.narrow:
            cols += [("mkt", "left"), ("books", "left"), ("seen", "right")]
        for c, j in cols:
            tb.add_column(c, justify=j, no_wrap=True)
        tb.add_column("event", ratio=1, no_wrap=True, overflow="ellipsis")
        if not s["opps"]:
            msg = "no sure bets right now (they are rare and short-lived; near misses show in SPORTS)"
            tb.add_row(*[""] * len(cols), Text(msg, style="dim"))
        for i, o in enumerate(s["opps"][:40]):
            mark = "▶" if i == self.sel else ""
            col = "red" if o["suspicious"] else ("bold green" if o["pct"] >= s["alert_pct"] else "yellow")
            pct = Text(f"{o['pct']:.2f}%" + ("?" if o["suspicious"] else ""), style=col)
            ko = datetime.fromtimestamp(o["start"]).strftime("%a %H:%M") if o["start"] else ""
            cells = [mark, pct, f"{o['profit']:.2f}", ko]
            if not self.narrow:
                mk = ("LAY " if o["kind"] == "lay" else "") + o["market"] + (f" {o['line']}" if o["line"] else "")
                cells += [mk, "+".join(bk(lg["book"]) for lg in o["legs"]), dur(o["age"])]
            ev = Text(o["event"], style="reverse" if i == self.sel else "")
            tb.add_row(*cells, ev)
        self.query_one("#opps", Panel).update(tb)

    def _slip(self, s):
        p = self.query_one("#slip", Panel)
        if not s["opps"]:
            p.update(Text("Pick an arb to see exactly what to stake on each bookie.\n\n"
                          "Place the leg with the bookie that is most likely to cut or limit first; "
                          "only place the others once it is accepted at that price.", style="dim"))
            return
        o = s["opps"][self.sel]
        t = Text()
        t.append(f"{o['event']}\n", style="bold")
        t.append(f"{o['sport']}  {o['market']} {o['line']}\n".replace("  \n", "\n"), style="#8fb59a")
        if o["start"]:
            t.append(f"starts {datetime.fromtimestamp(o['start']):%a %d %b %H:%M}\n", style="#8fb59a")
        t.append("\n")
        for lg in o["legs"]:
            if lg["kind"] == "lay":
                t.append("LAY  ", style="bold #f28f8f")
                t.append(f"{lg['outcome']} @ {lg['odds']}\n", style="bold")
                t.append(f"     on {bk(lg['book'])}: lay stake £{lg['stake']:.2f}\n     liability £{lg['liability']:.2f}"
                         f" (comm {lg['commission'] * 100:.0f}%)\n")
            else:
                t.append("BACK ", style="bold #6fe08f")
                t.append(f"{lg['outcome']} @ {lg['odds']}\n", style="bold")
                cm = f" (comm {lg['commission'] * 100:.0f}%)" if lg["commission"] else ""
                t.append(f"     on {bk(lg['book'])}: stake £{lg['stake']:.2f}{cm}\n")
        t.append(f"\noutlay £{o['outlay']:.2f}\n")
        a = Arb(o["kind"], [Leg(**lg) for lg in o["legs"]], o["outlay"], o["profit"], o["pct"], 0)
        for name, pnl in outcome_table(a):
            t.append(f"  if {name}: ", style="#8fb59a")
            t.append(f"{pnl:+.2f}\n", style="green" if pnl >= 0 else "red")
        t.append(f"\nworst case {o['profit']:+.2f} ({o['pct']:.2f}%)\n", style="bold green" if o["profit"] > 0 else "bold red")
        t.append(f"quote age ~{dur(o['age_s'] + o['age'])}: check the prices are still there\n", style="#f2c45e")
        if o["suspicious"]:
            t.append("Edge this big is usually a palpable error or stale price; bookies can void those.\n", style="bold red")
        p.update(t)
