from __future__ import annotations

import json
import signal
import sys
import threading
from dataclasses import asdict
from pathlib import Path

import typer
from rich.console import Console

from . import __version__
from .downloader import (
    Downloader,
    configure_logging,
    default_download_dir,
    raise_nofile_limit,
)
from .speedtest import measure_bandwidth
from .ui import LiveUI, print_done, print_error, print_interrupted, print_welcome


def _fmt_mbps(bytes_per_sec: int) -> str:
    mb = bytes_per_sec / (1024 * 1024)
    return f"{mb:.1f} MB/s"

app = typer.Typer(
    add_completion=False,
    help="torx — a simple, fast torrent downloader. Files go to your Downloads folder.",
)
console = Console()


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(f"torx {__version__}")
        raise typer.Exit()


@app.command()
def main(
    source: str = typer.Argument(
        ...,
        metavar="TORRENT",
        help="A magnet link (in quotes) or a path to a .torrent file.",
    ),
    share: bool = typer.Option(
        False,
        "--share",
        "--seed",
        help="Keep sharing the file with others after the download finishes.",
    ),
    mirror: list[str] = typer.Option(
        [], "--mirror", help="HTTP(S) URL of a direct download mirror (advanced)."
    ),
    debug: bool = typer.Option(
        False, "--debug", help="Show technical details (port, DHT, trackers, peers)."
    ),
    json_out: bool = typer.Option(
        False, "--json", help="Output machine-readable JSON instead of the live display."
    ),
    port: int = typer.Option(
        6881, "--port", help="Listen port for incoming connections (advanced)."
    ),
    no_augment_trackers: bool = typer.Option(
        False,
        "--no-augment-trackers",
        help="Don't add curated public trackers to public torrents (advanced).",
    ),
    stream: bool = typer.Option(
        False,
        "--stream",
        help="Prioritize the start and end of the file so you can preview while it downloads.",
    ),
    speedtest: bool = typer.Option(
        False,
        "--speedtest",
        help="Measure your network speed before starting (helps tell if slowness is the swarm or your link).",
    ),
    _version: bool = typer.Option(
        False, "--version", callback=_version_callback, is_eager=True, help="Show version and exit."
    ),
) -> None:
    """
    Download a torrent. Files are saved to ~/Downloads.

    Examples:

      torx 'magnet:?xt=urn:btih:...'

      torx ~/Downloads/movie.torrent

      torx ubuntu.torrent --share
    """
    log_path = configure_logging()
    raise_nofile_limit()
    save_dir = default_download_dir()

    if not (source.startswith("magnet:") or Path(source).expanduser().exists()):
        if source.lower().startswith(("magent:", "magnt:")):
            print_error(
                console,
                "That doesn't look like a valid magnet link.",
                hint="Magnet links start with 'magnet:?xt=...'. Did you mistype it?",
            )
        elif source.lower().startswith("magnet"):
            print_error(
                console,
                "Magnet link is missing a colon.",
                hint="It should look like: magnet:?xt=urn:btih:...",
            )
        else:
            print_error(
                console,
                f"Can't find file: {source}",
                hint="Pass a path to a .torrent file or a magnet link (in quotes).",
            )
        raise typer.Exit(code=2)

    # Optional baseline speedtest before any libtorrent work. Helps users
    # tell whether slow downloads are their link or the swarm.
    bandwidth_ceiling = 0
    if speedtest and not json_out:
        with console.status("Measuring your network speed…", spinner="dots"):
            bandwidth_ceiling = measure_bandwidth()
        if bandwidth_ceiling > 0:
            console.print(
                f"[dim]Network capacity:[/dim] [bold]{_fmt_mbps(bandwidth_ceiling)}[/bold]"
            )
        else:
            console.print("[dim]Couldn't measure network speed (offline or blocked).[/dim]")

    try:
        dl = Downloader(
            out_dir=save_dir,
            listen_port=port,
            mirrors=mirror,
            augment_trackers=not no_augment_trackers,
        )
        if stream:
            dl.enable_streaming()
        if bandwidth_ceiling:
            dl.diagnostics.bandwidth_ceiling = bandwidth_ceiling
        # Pre-warm the DHT for magnets so the first add_torrent has somewhere
        # to look. For .torrent files this is usually unnecessary (trackers
        # work), but cheap to do.
        if source.startswith("magnet:") and not json_out:
            with console.status("Finding peers on the BitTorrent network…", spinner="dots"):
                dl.bootstrap_dht(timeout_s=3.0)
        elif source.startswith("magnet:"):
            dl.bootstrap_dht(timeout_s=3.0)
        dl.add(source)
    except FileNotFoundError as e:
        print_error(console, str(e))
        raise typer.Exit(code=2)
    except ValueError as e:
        print_error(console, str(e))
        raise typer.Exit(code=2)
    except RuntimeError as e:
        # libtorrent raises RuntimeError on duplicate-add and similar.
        if "duplicate" in str(e).lower():
            print_error(
                console,
                "This torrent is already being downloaded.",
                hint="Stop the other download first, or wait for it to finish.",
            )
        else:
            print_error(console, f"Could not start: {e}")
        raise typer.Exit(code=2)

    shutdown = threading.Event()

    def _on_signal(_signum, _frame):
        shutdown.set()

    signal.signal(signal.SIGINT, _on_signal)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _on_signal)

    if not json_out:
        print_welcome(console, source, str(save_dir))

    try:
        if json_out:
            _run_json(dl, shutdown)
        else:
            _run_tui(dl, shutdown, debug=debug)

        if share and not shutdown.is_set():
            _run_share(dl, shutdown, json_out, debug=debug)
    finally:
        if not json_out and debug:
            console.print(f"[dim]Log: {log_path}[/dim]")
        dl.shutdown()


def _final_name_and_size(dl: Downloader) -> tuple[str, int]:
    assert dl.handle is not None
    s = dl.handle.status()
    return (s.name or "(unknown)", s.total_wanted)


def _run_tui(dl: Downloader, shutdown: threading.Event, *, debug: bool) -> None:
    with LiveUI(console=console, debug=debug) as ui:
        for p in dl.stream(should_stop=shutdown.is_set):
            ui.render(p, dl.diagnostics)
    if shutdown.is_set():
        print_interrupted(console, str(dl.out_dir))
    else:
        name, size = _final_name_and_size(dl)
        print_done(console, name, str(dl.out_dir / name), size)


def _run_json(dl: Downloader, shutdown: threading.Event) -> None:
    for p in dl.stream(should_stop=shutdown.is_set):
        sys.stdout.write(json.dumps(asdict(p)) + "\n")
        sys.stdout.flush()


def _run_share(
    dl: Downloader, shutdown: threading.Event, json_out: bool, *, debug: bool
) -> None:
    if json_out:
        for p in dl.stream(until_complete=False, should_stop=shutdown.is_set, poll_interval=1.0):
            sys.stdout.write(json.dumps(asdict(p)) + "\n")
            sys.stdout.flush()
        return
    console.print(
        "[dim]Sharing with others. Press Ctrl+C to stop.[/dim]"
    )
    with LiveUI(console=console, debug=debug) as ui:
        for p in dl.stream(until_complete=False, should_stop=shutdown.is_set, poll_interval=1.0):
            ui.render(p, dl.diagnostics)


if __name__ == "__main__":
    app()
