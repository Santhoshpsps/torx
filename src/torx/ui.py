from __future__ import annotations

from rich.console import Console, Group
from rich.live import Live
from rich.padding import Padding
from rich.panel import Panel
from rich.progress import BarColumn, Progress as RichProgress, TextColumn
from rich.table import Table
from rich.text import Text

from .downloader import Diagnostics, Progress


# Map libtorrent state strings to friendly labels for non-technical users.
FRIENDLY_STATE = {
    "queued": "Getting ready",
    "checking": "Checking files you already have",
    "downloading metadata": "Looking up file info",
    "downloading": "Downloading",
    "finished": "Finished",
    "seeding": "Sharing with others",
    "allocating": "Preparing space",
    "checking resume data": "Resuming where you left off",
}


def _fmt_size(n: int) -> str:
    """Friendly size in MB/GB (SI-ish — matches what users see elsewhere)."""
    units = [("B", 1), ("KB", 1024), ("MB", 1024**2), ("GB", 1024**3), ("TB", 1024**4)]
    for label, scale in reversed(units):
        if n >= scale or label == "B":
            value = n / scale
            if label == "B":
                return f"{n} B"
            return f"{value:,.1f} {label}"
    return f"{n} B"


def _fmt_rate(n: int) -> str:
    return f"{_fmt_size(n)}/s"


def _fmt_eta(seconds: float | None) -> str:
    if seconds is None:
        return "—"
    s = int(seconds)
    if s < 30:
        return "less than a minute"
    if s < 90:
        return "about a minute"
    if s < 3600:
        minutes = round(s / 60)
        return f"about {minutes} minutes"
    hours = s // 3600
    minutes = (s % 3600) // 60
    if minutes == 0:
        return f"about {hours} {'hour' if hours == 1 else 'hours'}"
    return f"about {hours}h {minutes}m"


def _friendly_state(state: str) -> str:
    return FRIENDLY_STATE.get(state, state.capitalize())


def _people_line(p: Progress) -> str:
    if p.num_peers == 0:
        return "[yellow]Looking for people to download from…[/yellow]"
    person = "person" if p.num_peers == 1 else "people"
    if p.num_seeds == 0:
        return f"[bold]{p.num_peers}[/bold] {person} sharing parts of the file"
    finished_word = "has" if p.num_seeds == 1 else "have"
    return (
        f"[bold]{p.num_peers}[/bold] {person}, "
        f"[green]{p.num_seeds}[/green] {finished_word} the full file"
    )


def _stats_table(p: Progress, d: Diagnostics) -> Table:
    t = Table.grid(padding=(0, 2))
    t.add_column(style="dim", justify="right")
    t.add_column()
    if p.state in ("downloading metadata", "queued", "checking", "checking resume data"):
        t.add_row("Status", f"[yellow]{_friendly_state(p.state)}…[/yellow]")
    else:
        t.add_row("Status", _friendly_state(p.state))
    speed_text = f"[bold green]{_fmt_rate(p.download_rate_smoothed)}[/bold green]"
    if d.bandwidth_ceiling and d.bandwidth_ceiling > 0 and p.download_rate_smoothed > 0:
        pct = min(p.download_rate_smoothed / d.bandwidth_ceiling * 100, 999)
        speed_text += f"  [dim]({pct:.0f}% of {_fmt_rate(d.bandwidth_ceiling)} capacity)[/dim]"
    t.add_row("Speed", speed_text)
    if p.total_wanted > 0:
        t.add_row(
            "Downloaded",
            f"{_fmt_size(p.total_wanted_done)} of {_fmt_size(p.total_wanted)}",
        )
    if p.eta_seconds is not None:
        t.add_row("Time left", _fmt_eta(p.eta_seconds))
    t.add_row("Sharing", _people_line(p))
    if d.swarm_warning:
        t.add_row("", f"[bold yellow]Heads up:[/bold yellow] [yellow]{d.swarm_warning}[/yellow]")
    return t


def _diagnostics_table(d: Diagnostics) -> Table:
    t = Table.grid(padding=(0, 2))
    t.add_column(style="dim", justify="right")
    t.add_column()
    listen = f"{d.listen_port}"
    listen += " [green](open)[/green]" if d.listen_bound else " [red](not open)[/red]"
    listen += " [green]+ UPnP[/green]" if d.upnp_mapped else " [dim](no UPnP)[/dim]"
    t.add_row("Listen port", listen)
    t.add_row("DHT network", f"{d.dht_nodes} nodes")
    t.add_row("Your public IP", d.external_ip or "[dim]unknown[/dim]")
    if d.webseeds:
        ws_short = [u if len(u) <= 60 else u[:57] + "…" for u in d.webseeds[:3]]
        suffix = f"  [dim](+{len(d.webseeds) - 3} more)[/dim]" if len(d.webseeds) > 3 else ""
        t.add_row("HTTP mirrors", "\n".join(ws_short) + suffix)
    if d.trackers:
        lines = []
        for tr in d.trackers:
            color = {"ok": "green", "error": "red", "announcing": "yellow"}.get(tr.state, "dim")
            url_short = tr.url if len(tr.url) <= 50 else tr.url[:47] + "…"
            lines.append(f"[{color}]{tr.state:10}[/{color}] {url_short}")
        t.add_row("Trackers", "\n".join(lines))
    if d.top_peers:
        lines = []
        for p in d.top_peers:
            client = p.client[:24] if p.client else "?"
            lines.append(
                f"{p.addr:22} {_fmt_rate(p.down_rate):>12}  "
                f"{p.progress * 100:5.1f}%  {client}"
            )
        t.add_row("Fastest peers", "\n".join(lines))
    if d.recent_errors:
        t.add_row(
            "Recent issues",
            "\n".join(f"[red]{e[:80]}[/red]" for e in list(d.recent_errors)[-3:]),
        )
    return t


def print_welcome(console: Console, source: str, save_path: str) -> None:
    src_label = "magnet link" if source.startswith("magnet:") else source
    if source.startswith("magnet:") and "dn=" in source:
        try:
            name = source.split("dn=", 1)[1].split("&", 1)[0]
            name = name.replace("+", " ").replace("%20", " ")
            src_label = f"magnet link ({name})"
        except Exception:
            pass
    text = Text()
    text.append("torx", style="bold cyan")
    text.append("  ")
    text.append("— torrent downloader", style="dim")
    text.append("\n\n")
    text.append("Source:  ", style="dim")
    text.append(f"{src_label}\n")
    text.append("Saving:  ", style="dim")
    text.append(f"{save_path}\n")
    console.print(Padding(text, (1, 2)))


def print_done(console: Console, name: str, save_path: str, total_bytes: int) -> None:
    msg = Text()
    msg.append("Done!", style="bold green")
    msg.append("  ")
    msg.append(name, style="bold")
    msg.append("\n")
    msg.append(f"     {_fmt_size(total_bytes)} saved to ", style="dim")
    msg.append(f"{save_path}", style="cyan")
    console.print(Padding(msg, (1, 2)))


def print_interrupted(console: Console, save_path: str) -> None:
    msg = Text()
    msg.append("Stopped.", style="bold yellow")
    msg.append("  Your progress is saved — run the same command later to continue.\n", style="dim")
    msg.append(f"     Partial download in {save_path}", style="dim")
    console.print(Padding(msg, (1, 2)))


def print_error(console: Console, message: str, hint: str | None = None) -> None:
    text = Text()
    text.append("Error: ", style="bold red")
    text.append(message)
    if hint:
        text.append("\n       ")
        text.append(hint, style="dim")
    console.print(Padding(text, (1, 2)))


_EMPTY_PROGRESS = Progress(
    name="",
    state="queued",
    progress=0.0,
    download_rate=0,
    download_rate_smoothed=0,
    upload_rate=0,
    num_peers=0,
    num_seeds=0,
    total_wanted=0,
    total_wanted_done=0,
    eta_seconds=None,
    ratio=0.0,
    is_finished=False,
    is_seeding=False,
)


class LiveUI:
    def __init__(self, console: Console | None = None, *, debug: bool = False) -> None:
        self.console = console or Console()
        self.debug = debug
        self.bar = RichProgress(
            TextColumn(" "),
            BarColumn(bar_width=None, complete_style="green", finished_style="bold green"),
            TextColumn("[bold]{task.percentage:>5.1f}%"),
            console=self.console,
            transient=False,
            expand=True,
        )
        self.task_id = self.bar.add_task("downloading", total=1000)

    def _build(self, p: Progress, d: Diagnostics) -> Group:
        title = Text()
        title.append(p.name or "Connecting…", style="bold cyan")
        body = [title, Text(""), self.bar, Text(""), _stats_table(p, d)]
        if self.debug:
            body.append(Text(""))
            body.append(Text("Technical details", style="dim italic"))
            body.append(_diagnostics_table(d))
        return Group(*body)

    def __enter__(self) -> "LiveUI":
        self._live = Live(
            Panel(
                self._build(_EMPTY_PROGRESS, Diagnostics(listen_port=0)),
                border_style="cyan",
                padding=(1, 2),
            ),
            console=self.console,
            refresh_per_second=2,
        )
        self._live.__enter__()
        return self

    def render(self, p: Progress, d: Diagnostics) -> None:
        self.bar.update(self.task_id, completed=int(p.progress * 1000))
        self._live.update(
            Panel(self._build(p, d), border_style="cyan", padding=(1, 2))
        )

    def __exit__(self, *exc) -> None:
        self._live.__exit__(*exc)
