"""Simple HTTP-based bandwidth probe.

Used to surface a baseline "your line can do X" alongside the live torrent
speed so users can tell whether slowness is on their end or the swarm's.
"""
from __future__ import annotations

import time
import urllib.error
import urllib.request


# Try several endpoints in order — Cloudflare is best but its WAF is moody;
# Cachefly + Hetzner are stable fallbacks.
DEFAULT_URLS = [
    "https://speed.cloudflare.com/__down?bytes=104857600",  # 100 MiB
    "https://cachefly.cachefly.net/100mb.test",
    "https://nbg1-speed.hetzner.com/100MB.bin",
    "https://hil-speed.hetzner.com/100MB.bin",
]

DEFAULT_DURATION = 5.0   # seconds of sampling
CONNECT_TIMEOUT = 6.0    # per-endpoint connection timeout
MIN_VALID_DURATION = 2.0  # below this, treat as failure and try next endpoint
MIN_VALID_BYTES = 1 * 1024 * 1024  # 1 MiB minimum sample
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)


def _try_url(url: str, duration_s: float) -> int:
    """Return bytes/sec from one endpoint, or 0 if sample is too short to trust."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=CONNECT_TIMEOUT) as resp:
            start = time.monotonic()  # discount connect cost
            total = 0
            while True:
                if time.monotonic() - start >= duration_s:
                    break
                chunk = resp.read(131072)
                if not chunk:
                    break
                total += len(chunk)
        elapsed = time.monotonic() - start
        # Require a real sample window — short reads (e.g. WAF returns the
        # response quickly with little data) would give nonsense ceilings.
        if elapsed < MIN_VALID_DURATION or total < MIN_VALID_BYTES:
            return 0
        return int(total / elapsed)
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError):
        return 0


def measure_bandwidth(duration_s: float = DEFAULT_DURATION) -> int:
    """Return measured bytes/sec; tries fallback endpoints. Returns 0 if all fail."""
    for url in DEFAULT_URLS:
        result = _try_url(url, duration_s)
        if result > 0:
            return result
    return 0
