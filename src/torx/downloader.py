from __future__ import annotations

import logging
import resource
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterator

import libtorrent as lt
import platformdirs

log = logging.getLogger("torx")

RATE_EMA_ALPHA = 0.2
POLL_INTERVAL = 0.5
SHUTDOWN_RESUME_WAIT = 5.0
MAX_TRACKERS_SHOWN = 5
MAX_PEERS_SHOWN = 5
MAX_RECENT_ERRORS = 5
MAX_TORRENT_FILE_BYTES = 10 * 1024 * 1024  # 10 MiB hard cap on .torrent files.
PER_TORRENT_CONNECTIONS = 300
PER_TORRENT_UPLOAD_SLOTS = 30
NOFILE_TARGET = 8192
DEAD_SWARM_GRACE_SECONDS = 60

# Curated public trackers appended to non-private torrents to widen peer discovery.
# Source: well-known long-running public trackers; refresh periodically.
CURATED_TRACKERS = [
    "udp://tracker.opentrackr.org:1337/announce",
    "udp://tracker.openbittorrent.com:6969/announce",
    "udp://exodus.desync.com:6969/announce",
    "udp://open.stealth.si:80/announce",
    "udp://explodie.org:6969/announce",
    "udp://tracker.torrent.eu.org:451/announce",
]


def raise_nofile_limit(target: int = NOFILE_TARGET) -> tuple[int, int]:
    """Raise RLIMIT_NOFILE so file_pool_size + connections don't starve fds."""
    try:
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    except (ValueError, OSError):
        return (0, 0)
    new_soft = min(max(soft, target), hard)
    if new_soft != soft:
        try:
            resource.setrlimit(resource.RLIMIT_NOFILE, (new_soft, hard))
        except (ValueError, OSError) as e:
            log.warning("could not raise RLIMIT_NOFILE: %s", e)
    return (new_soft, hard)


@dataclass
class Progress:
    name: str
    state: str
    progress: float
    download_rate: int  # instantaneous
    download_rate_smoothed: int  # EMA — use this for ETA
    upload_rate: int
    num_peers: int
    num_seeds: int
    total_wanted: int
    total_wanted_done: int
    eta_seconds: float | None
    ratio: float
    is_finished: bool
    is_seeding: bool


@dataclass
class TrackerInfo:
    url: str
    state: str
    message: str = ""


@dataclass
class PeerLine:
    addr: str
    client: str
    down_rate: int
    up_rate: int
    progress: float


@dataclass
class Diagnostics:
    listen_port: int
    listen_bound: bool = False
    dht_nodes: int = 0
    external_ip: str | None = None
    upnp_mapped: bool = False
    webseeds: list[str] = field(default_factory=list)
    trackers: list[TrackerInfo] = field(default_factory=list)
    top_peers: list[PeerLine] = field(default_factory=list)
    recent_errors: deque[str] = field(default_factory=lambda: deque(maxlen=MAX_RECENT_ERRORS))
    swarm_warning: str | None = None
    bandwidth_ceiling: int | None = None  # bytes/sec from optional --speedtest probe


_STATE_NAMES = [
    "queued",
    "checking",
    "downloading metadata",
    "downloading",
    "finished",
    "seeding",
    "allocating",
    "checking resume data",
]


def _settings(listen_port: int) -> dict:
    """libtorrent settings tuned for single-torrent download throughput.

    Rationale lives next to each value. Anything that only affects upload
    or multi-torrent scheduling is intentionally left at default.
    """
    alert_mask = (
        lt.alert.category_t.error_notification
        | lt.alert.category_t.status_notification
        | lt.alert.category_t.tracker_notification
        | lt.alert.category_t.dht_notification
        | lt.alert.category_t.port_mapping_notification
    )
    return {
        "user_agent": "torx/0.1 libtorrent/2.0",
        "listen_interfaces": f"0.0.0.0:{listen_port},[::]:{listen_port}",
        # Peer discovery.
        "enable_dht": True,
        "enable_lsd": True,
        "enable_upnp": True,
        "enable_natpmp": True,
        # Both transports — peers may speak only one. uTP self-regulates under congestion.
        "enable_outgoing_utp": True,
        "enable_incoming_utp": True,
        "enable_outgoing_tcp": True,
        "enable_incoming_tcp": True,
        "mixed_mode_algorithm": lt.bandwidth_mixed_algo_t.prefer_tcp,
        # Connection scaling for a single hot torrent.
        "connections_limit": 800,
        # No queue caps — let every torrent run flat-out.
        "active_downloads": -1,
        "active_seeds": -1,
        "active_limit": -1,
        # Ramp connections faster — defaults are very conservative.
        "connection_speed": 30,
        "peer_connect_timeout": 7,
        # Download request pipeline (this is the actual download-side knob).
        "max_out_request_queue": 1500,
        "request_queue_time": 5,
        "whole_pieces_threshold": 30,
        # Disk pipeline — #1 bottleneck above ~500 Mbps on multicore boxes.
        "aio_threads": 32,
        # Hashing CPU-bound on a single thread at ≥1 Gbps; spread it.
        "hashing_threads": 16,
        # Groups nearby pieces; 2–3× win on HDD, neutral on SSD.
        "piece_extent_affinity": True,
        # Bigger fd cache → no open/close churn on multi-file torrents.
        "file_pool_size": 512,
        # Larger in-memory queue between network and disk smooths over fsync stalls.
        # Default 1 MiB lasts ~10 ms at NVMe speeds; 16 MiB rides through hiccups.
        "max_queued_disk_bytes": 16 * 1024 * 1024,
        # OS-level socket buffers. At >100 Mbps the OS defaults (256 KB on macOS)
        # become the bandwidth-delay-product ceiling. 4 MiB removes that cap.
        "send_socket_buffer_size": 4 * 1024 * 1024,
        "recv_socket_buffer_size": 4 * 1024 * 1024,
        # Per-peer receive buffer. Fast seeders burst whole pieces (2–4 MB);
        # default 1 MiB applies backpressure and dips throughput.
        "max_peer_recv_buffer_size": 4 * 1024 * 1024,
        # More DHT peer candidates per torrent (helps under-tracked content).
        "dht_max_peers": 2000,
        # Drop inactive peers sooner — free the slot, try a fresh peer.
        "peer_timeout": 60,
        # Webseed pipeline. Default (5 in-flight × 16 MiB) caps a single CDN
        # mirror below what it can serve; (16 × 64 MiB) lets one mirror saturate
        # a 1 Gbps line on its own.
        "urlseed_pipeline_size": 16,
        "urlseed_max_request_bytes": 64 * 1024 * 1024,
        "urlseed_wait_retry": 10,
        # Announce to every tracker in every tier (not the libtorrent default of one-per-tier).
        # More peer sources, faster bootstrap on swarms with mixed-quality trackers.
        "announce_to_all_trackers": True,
        "announce_to_all_tiers": True,
        # No artificial throttles by default.
        "download_rate_limit": 0,
        "upload_rate_limit": 0,
        # Encryption: enabled both ways (some swarms require it).
        "out_enc_policy": lt.enc_policy.enabled,
        "in_enc_policy": lt.enc_policy.enabled,
        "allowed_enc_level": lt.enc_level.both,
        # DHT bootstrap a bit more aggressive so magnets resolve fast.
        "dht_announce_interval": 60,
        # Surface what's happening to the user.
        "alert_mask": alert_mask,
    }


_DHT_ROUTERS = [
    ("router.bittorrent.com", 6881),
    ("router.utorrent.com", 6881),
    ("dht.transmissionbt.com", 6881),
    ("dht.aelitis.com", 6881),
]


def _resume_dir() -> Path:
    d = Path(platformdirs.user_state_dir("torx")) / "resume"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _log_dir() -> Path:
    d = Path(platformdirs.user_log_dir("torx"))
    d.mkdir(parents=True, exist_ok=True)
    return d


def default_download_dir() -> Path:
    """Always ~/Downloads, created if missing."""
    d = Path.home() / "Downloads"
    d.mkdir(parents=True, exist_ok=True)
    return d


def configure_logging() -> Path:
    log_path = _log_dir() / "torx.log"
    handler = logging.FileHandler(log_path)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(handler)
    log.setLevel(logging.INFO)
    log.propagate = False
    return log_path


class Downloader:
    def __init__(
        self,
        out_dir: Path,
        listen_port: int = 6881,
        *,
        mirrors: list[str] | None = None,
        augment_trackers: bool = True,
    ) -> None:
        self.out_dir = out_dir.expanduser().resolve()
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self.listen_port = listen_port
        self.mirrors = list(mirrors or [])
        self.augment_trackers = augment_trackers
        self.session = lt.session(_settings(listen_port))
        for host, port in _DHT_ROUTERS:
            self.session.add_dht_router(host, port)
        self.handle: lt.torrent_handle | None = None
        self.info_hash: str | None = None
        self.diagnostics = Diagnostics(listen_port=listen_port)
        self._rate_ema: float = 0.0
        self._added_at: float | None = None
        self._stream_mode: bool = False
        self._streaming_applied: bool = False
        # Dedupe key for tracker errors: libtorrent fires one alert per local
        # network interface, so a single failure produces 7+ duplicate lines.
        self._seen_tracker_errors: set[tuple[str, str]] = set()

    # ---- DHT pre-warm ----------------------------------------------------

    def bootstrap_dht(self, timeout_s: float = 3.0) -> bool:
        """Block up to timeout_s waiting for the DHT to bootstrap.

        Returns True if dht_bootstrap_alert fired, False on timeout. For thin
        magnets (1–2 flaky trackers) this saves 30–60 s of "stuck at 0 peers"
        because the DHT query has somewhere to look when the torrent is added.
        For healthy swarms it returns in <500 ms — invisible to the user.
        """
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            wait_ms = max(int((deadline - time.monotonic()) * 1000), 100)
            self.session.wait_for_alert(wait_ms)
            for alert in self.session.pop_alerts():
                self._handle_alert(alert)
                if isinstance(alert, lt.dht_bootstrap_alert):
                    log.info("DHT bootstrapped in %.2fs", timeout_s - (deadline - time.monotonic()))
                    return True
            # Cheap fast-exit: if the routing table already has nodes, treat as ready.
            if self.session.status().dht_nodes >= 10:
                return True
        log.info("DHT bootstrap timed out after %.1fs", timeout_s)
        return False

    # ---- streaming priority ----------------------------------------------

    def enable_streaming(self) -> None:
        """Bump priority on first 2% and last 1% of pieces.

        Lets media players preview/play while the rest still downloads.
        Safe to call before metadata arrives — gets re-applied when metadata
        lands via the alert handler.
        """
        self._stream_mode = True
        if self.handle is not None:
            self._apply_streaming()

    def _apply_streaming(self) -> None:
        if self._streaming_applied or self.handle is None:
            return
        ti = self.handle.torrent_file()
        if ti is None:
            return  # wait for metadata; alert handler will retry
        n = ti.num_pieces()
        if n < 20:
            return  # too small to matter
        front = max(1, int(n * 0.02))
        back = max(1, int(n * 0.01))
        for i in range(front):
            self.handle.piece_priority(i, 7)
        for i in range(n - back, n):
            self.handle.piece_priority(i, 7)
        self._streaming_applied = True
        log.info("streaming priority applied: first %d, last %d of %d pieces", front, back, n)

    # ---- adding torrents -------------------------------------------------

    def add(self, source: str) -> lt.torrent_handle:
        params = self._params_from_source(source)
        params.save_path = str(self.out_dir)
        params.flags |= lt.torrent_flags.auto_managed
        params.flags &= ~lt.torrent_flags.paused
        params.flags &= ~lt.torrent_flags.sequential_download
        self.handle = self.session.add_torrent(params)
        self.info_hash = str(self.handle.info_hashes().get_best())
        self._added_at = time.monotonic()

        # Per-torrent caps. Upload slots are the tit-for-tat lever — starved
        # upload slots = slower downloads even with spare bandwidth.
        self.handle.set_max_connections(PER_TORRENT_CONNECTIONS)
        self.handle.set_max_uploads(PER_TORRENT_UPLOAD_SLOTS)

        # User-supplied HTTP mirrors (BEP 19). Often faster than the swarm
        # for well-mirrored content (Linux ISOs, datasets, archives).
        for mirror in self.mirrors:
            self.handle.add_url_seed(mirror)
            log.info("added url-seed (--mirror): %s", mirror)

        # Tracker augmentation: widen the peer pool with curated public trackers.
        # For .torrent files we check priv() immediately. For magnets we augment
        # right away — without this, finding peers (and therefore metadata) on
        # an under-tracked magnet can take forever. Private magnets exist but
        # are vanishingly rare; --no-augment-trackers is the opt-out.
        if self.augment_trackers:
            ti = self.handle.torrent_file()
            if ti is not None:
                self._maybe_augment_trackers(ti)
            else:
                self._inject_public_trackers()

        # If we already have metadata (.torrent file path), set streaming
        # priorities now; otherwise the metadata alert handler will apply.
        if self._stream_mode:
            self._apply_streaming()

        log.info("Added torrent %s (info_hash=%s)", source, self.info_hash)
        return self.handle

    def _maybe_augment_trackers(self, ti: lt.torrent_info) -> None:
        if ti.priv():
            log.info("private torrent — skipping tracker augmentation")
            return
        self._inject_public_trackers()

    def _inject_public_trackers(self) -> None:
        assert self.handle is not None
        for url in CURATED_TRACKERS:
            try:
                self.handle.add_tracker({"url": url, "tier": 1})
            except Exception as e:  # noqa: BLE001
                log.debug("could not add tracker %s: %s", url, e)
        try:
            self.handle.force_reannounce()
            self.handle.force_dht_announce()
        except Exception as e:  # noqa: BLE001
            log.debug("force_reannounce failed: %s", e)
        log.info("augmented with %d curated trackers", len(CURATED_TRACKERS))

    def _params_from_source(self, source: str) -> lt.add_torrent_params:
        if source.startswith("magnet:"):
            params = lt.parse_magnet_uri(source)
            info_hash = str(params.info_hashes.get_best())
            return self._merge_resume(params, info_hash)
        path = Path(source).expanduser().resolve()
        if not path.exists():
            raise FileNotFoundError(f"Torrent file not found: {source}")
        if path.stat().st_size > MAX_TORRENT_FILE_BYTES:
            raise ValueError(
                f".torrent file is suspiciously large ({path.stat().st_size} bytes); refusing."
            )
        ti = lt.torrent_info(str(path))
        info_hash = str(ti.info_hashes().get_best())
        params = lt.add_torrent_params()
        params.ti = ti
        return self._merge_resume(params, info_hash)

    def _merge_resume(self, params: lt.add_torrent_params, info_hash: str) -> lt.add_torrent_params:
        resume_path = _resume_dir() / f"{info_hash}.fastresume"
        if not resume_path.exists():
            return params
        try:
            resumed = lt.read_resume_data(resume_path.read_bytes())
        except (RuntimeError, ValueError) as e:
            log.warning("Resume data unreadable, starting fresh: %s (%s)", resume_path, e)
            self.diagnostics.recent_errors.append(f"corrupt resume data ignored ({e})")
            return params
        # Carry torrent_info forward — resume blob may not contain it for magnet links.
        if params.ti is not None:
            resumed.ti = params.ti
        return resumed

    # ---- streaming status ------------------------------------------------

    def stream(
        self,
        *,
        until_complete: bool = True,
        should_stop: Callable[[], bool] | None = None,
        poll_interval: float = POLL_INTERVAL,
    ) -> Iterator[Progress]:
        assert self.handle is not None, "call add() first"
        poll_ms = int(poll_interval * 1000)
        # First yield is immediate so callers see initial state.
        first = True
        while True:
            if should_stop and should_stop():
                return
            self._drain_alerts()
            self._refresh_diagnostics()
            s = self.handle.status()
            yield self._to_progress(s)
            if until_complete and (s.is_seeding or s.is_finished):
                return
            if first:
                first = False
            # wait_for_alert wakes the moment something happens; falls back to timeout.
            self.session.wait_for_alert(poll_ms)

    # ---- alert handling --------------------------------------------------

    def _drain_alerts(self) -> None:
        for alert in self.session.pop_alerts():
            self._handle_alert(alert)

    def _handle_alert(self, alert: lt.alert) -> None:
        # Resume-data alerts: persist immediately.
        if isinstance(alert, lt.save_resume_data_alert):
            self._persist_resume(alert)
            return
        if isinstance(alert, lt.save_resume_data_failed_alert):
            log.warning("save_resume_data failed: %s", alert.message())
            self.diagnostics.recent_errors.append(f"resume save failed: {alert.message()}")
            return
        # Diagnostic-quality alerts: update Diagnostics.
        if isinstance(alert, lt.listen_succeeded_alert):
            self.diagnostics.listen_bound = True
            log.info("listening on %s", alert.message())
            return
        if isinstance(alert, lt.listen_failed_alert):
            self.diagnostics.listen_bound = False
            msg = alert.message()
            log.warning("listen failed: %s", msg)
            self.diagnostics.recent_errors.append(f"listen failed: {msg}")
            return
        if isinstance(alert, lt.portmap_alert):
            self.diagnostics.upnp_mapped = True
            return
        if isinstance(alert, lt.portmap_error_alert):
            self.diagnostics.upnp_mapped = False
            return
        if isinstance(alert, lt.external_ip_alert):
            self.diagnostics.external_ip = str(alert.external_address)
            return
        if isinstance(alert, lt.tracker_error_alert):
            msg = alert.message()
            log.warning("tracker error: %s", msg)
            # Dedupe per tracker URL — libtorrent fires one alert per local
            # network interface, so a single failure produces 7+ duplicates.
            url = getattr(alert, "url", "")
            host = url.split("/")[2] if "/" in url else url
            key = (host, "")  # drop the interface-specific part of the message
            if key not in self._seen_tracker_errors:
                self._seen_tracker_errors.add(key)
                # Extract just the meaningful error suffix (after "v1 ").
                tail = msg.split(" v1 ", 1)[-1] if " v1 " in msg else msg.split("] ", 1)[-1]
                self.diagnostics.recent_errors.append(f"tracker {host}: {tail[:60]}")
            return
        if isinstance(alert, lt.file_error_alert):
            msg = alert.message()
            log.error("file error: %s", msg)
            self.diagnostics.recent_errors.append(f"disk: {msg}")
            return
        if isinstance(alert, lt.metadata_received_alert):
            log.info("metadata received")
            if self.handle is not None:
                ti = self.handle.torrent_file()
                if ti is not None and ti.priv():
                    log.warning(
                        "magnet turned out to be private — public trackers were "
                        "already added. Use --no-augment-trackers next time."
                    )
            if self._stream_mode:
                self._apply_streaming()
            return

    def _persist_resume(self, alert: lt.save_resume_data_alert) -> None:
        if not self.info_hash:
            return
        path = _resume_dir() / f"{self.info_hash}.fastresume"
        try:
            path.write_bytes(lt.write_resume_data_buf(alert.params))
            log.info("resume data saved: %s", path)
        except OSError as e:
            log.warning("could not write resume data: %s", e)

    # ---- diagnostics refresh --------------------------------------------

    def _refresh_diagnostics(self) -> None:
        if self.handle is None or not self.handle.is_valid():
            return
        s = self.handle.status()
        self.diagnostics.dht_nodes = self.session.status().dht_nodes
        # Dead-swarm detection: after 60s of trying, if nobody has the full
        # file, no client-side tuning can help. Tell the user.
        if self._added_at is not None and not s.is_finished:
            elapsed = time.monotonic() - self._added_at
            if elapsed >= DEAD_SWARM_GRACE_SECONDS and s.num_seeds == 0:
                if s.num_peers == 0:
                    self.diagnostics.swarm_warning = (
                        "Nobody is sharing this file right now. "
                        "The swarm may be dead — no amount of waiting will help."
                    )
                else:
                    self.diagnostics.swarm_warning = (
                        f"No one has the full file yet ({s.num_peers} peers "
                        "have partial copies). Download may be slow or incomplete."
                    )
            else:
                self.diagnostics.swarm_warning = None
        try:
            self.diagnostics.webseeds = list(self.handle.url_seeds())
        except Exception:  # noqa: BLE001
            self.diagnostics.webseeds = []
        # Tracker statuses (best-effort — bindings vary across libtorrent versions).
        trackers: list[TrackerInfo] = []
        try:
            for tr in self.handle.trackers()[:MAX_TRACKERS_SHOWN]:
                # In 2.0 bindings tr is a dict-like with 'url', 'verified', 'last_error', etc.
                url = tr["url"] if isinstance(tr, dict) else getattr(tr, "url", "?")
                verified = tr.get("verified", False) if isinstance(tr, dict) else False
                msg = tr.get("message", "") if isinstance(tr, dict) else ""
                state = "ok" if verified else ("announcing" if not msg else "error")
                trackers.append(TrackerInfo(url=url, state=state, message=msg))
        except Exception as e:  # noqa: BLE001
            log.debug("tracker introspection failed: %s", e)
        self.diagnostics.trackers = trackers
        # Top peers by download speed.
        peers: list[PeerLine] = []
        try:
            peer_infos = self.handle.get_peer_info()
            peer_infos.sort(key=lambda p: p.down_speed, reverse=True)
            for p in peer_infos[:MAX_PEERS_SHOWN]:
                addr = f"{p.ip[0]}:{p.ip[1]}" if isinstance(p.ip, tuple) else str(p.ip)
                client = getattr(p, "client", "") or ""
                if isinstance(client, bytes):
                    client = client.decode("utf-8", errors="replace")
                peers.append(
                    PeerLine(
                        addr=addr,
                        client=client,
                        down_rate=p.down_speed,
                        up_rate=p.up_speed,
                        progress=p.progress,
                    )
                )
        except Exception as e:  # noqa: BLE001
            log.debug("peer introspection failed: %s", e)
        self.diagnostics.top_peers = peers
        _ = s  # status snapshot reserved for future panel additions

    # ---- shutdown --------------------------------------------------------

    def save_resume(self) -> None:
        if self.handle is None or not self.handle.is_valid():
            return
        if not self.handle.status().has_metadata:
            return
        self.handle.save_resume_data(lt.torrent_handle.save_info_dict)
        deadline = time.monotonic() + SHUTDOWN_RESUME_WAIT
        while time.monotonic() < deadline:
            self.session.wait_for_alert(int(SHUTDOWN_RESUME_WAIT * 1000))
            for alert in self.session.pop_alerts():
                if isinstance(alert, lt.save_resume_data_alert):
                    self._persist_resume(alert)
                    return
                if isinstance(alert, lt.save_resume_data_failed_alert):
                    log.warning("save_resume_data failed: %s", alert.message())
                    return

    def shutdown(self) -> None:
        try:
            self.save_resume()
        finally:
            self.session.pause()

    # ---- helpers ---------------------------------------------------------

    def _to_progress(self, s: lt.torrent_status) -> Progress:
        state_idx = s.state
        state_name = _STATE_NAMES[state_idx] if 0 <= state_idx < len(_STATE_NAMES) else str(state_idx)
        self._rate_ema = (1 - RATE_EMA_ALPHA) * self._rate_ema + RATE_EMA_ALPHA * s.download_rate
        smoothed = int(self._rate_ema)
        remaining = max(s.total_wanted - s.total_wanted_done, 0)
        eta = remaining / smoothed if smoothed > 1024 else None  # ignore <1 KB/s noise
        ratio = (s.all_time_upload / s.all_time_download) if s.all_time_download > 0 else 0.0
        return Progress(
            name=s.name or "(fetching metadata)",
            state=state_name,
            progress=s.progress,
            download_rate=s.download_rate,
            download_rate_smoothed=smoothed,
            upload_rate=s.upload_rate,
            num_peers=s.num_peers,
            num_seeds=s.num_seeds,
            total_wanted=s.total_wanted,
            total_wanted_done=s.total_wanted_done,
            eta_seconds=eta,
            ratio=ratio,
            is_finished=s.is_finished,
            is_seeding=s.is_seeding,
        )
