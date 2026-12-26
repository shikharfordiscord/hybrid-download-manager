"""HTTP connection budgeting and passive/active bandwidth feedback.

Only TCP handshakes are timed. No HTTP requests, request headers, URL paths
or third-party endpoints are used for measurement.
"""
from __future__ import annotations

import socket
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import getproxies

from hydownload.guard import allowed_ip

from .cache import NumericCache, identifier

SMART, MAXIMUM, BACKGROUND = "Smart Balance", "Maximum Speed", "Background"
Address = tuple[str, int]


def address(value: str, *, endpoint=False) -> Address:
    if endpoint and "://" not in value:
        value = "https://" + value
    parsed = urlsplit(value)
    host = parsed.hostname
    if (not host or parsed.scheme not in {"http", "https"} or parsed.port == 0
            or any(c.isspace() or c in "/\\%@" for c in host)
            or endpoint and (parsed.username is not None or parsed.path not in ("", "/")
                             or parsed.query or parsed.fragment)):
        raise ValueError("Enter a host and optional port without credentials or a path")
    return host.rstrip(".").lower(), parsed.port or (443 if parsed.scheme == "https" else 80)


def _proxy_configured() -> bool:
    try:
        proxies = getproxies()
        return any(proxies.get(key) for key in ("http", "https", "all"))
    except OSError:
        return True


@dataclass
class Transfer:
    target: Address
    splits: int
    proxy: bool
    samples: int = 0
    peak: int = 0
    connections: int = 0


class Parallelism:
    """Choose connections before add. Changing split mid-stream restarts aria2 jobs."""

    def __init__(self, ceiling=16):
        self.ceiling = max(1, min(16, ceiling))
        self.transfers: dict[str, Transfer] = {}
        self.cache = NumericCache(Path.home() / ".aria2" / "hydownload_profiles.json",
                                  {"splits", "best", "speed"})

    def prepare(self, source: str, options: dict, mode: str) -> Transfer:
        target = address(source)
        profile = self.cache.entries.get(identifier(target[0]), {})
        splits = int(profile.get("splits", 8 if mode == MAXIMUM else 4))
        if mode == BACKGROUND:
            splits = min(2, splits)
        # aria2's limit is per download. Reserve one slot for each of the
        # other possible simultaneous jobs so a batch cannot monopolise a host.
        peers = [t.splits for t in self.transfers.values() if t.target[0] == target[0]]
        available = max(1, 16 - sum(peers) - max(0, 4 - len(peers)))
        splits = max(1, min(self.ceiling, available, splits))
        options.setdefault("split", str(splits))
        options.setdefault("max-connection-per-server", str(splits))
        options.setdefault("min-split-size", "2M")
        options.setdefault("max-tries", "3")
        options.setdefault("retry-wait", "2")
        options.setdefault("timeout", "20")
        options.setdefault("max-file-not-found", "1")
        proxy = any(options.get(k) for k in ("http-proxy", "https-proxy", "all-proxy"))
        return Transfer(target, min(int(options["split"]), int(options["max-connection-per-server"])), proxy)

    def observe(self, stats, mode: str) -> Address | None:
        """Learn from actual segment use and observed throughput on nontrivial files."""
        target = None
        for stat in stats:
            job = self.transfers.get(stat.gid)
            if job is None:
                continue
            if stat.status == "active":
                if not job.proxy and not stat.is_torrent:
                    target = target or job.target
                if stat.download_speed > 0 and stat.total_bytes >= 8 * 1024**2:
                    job.samples += 1
                    job.peak = max(job.peak, stat.download_speed)
                    job.connections = max(job.connections, stat.connections)
                continue
            if stat.status not in ("complete", "removed", "error"):
                continue
            del self.transfers[stat.gid]
            key = identifier(job.target[0])
            old = self.cache.entries.get(key, {})
            if stat.status == "error" and str(stat.error_code) == "8":
                # Server rejected resumption. Prefer a single connection next time.
                self.cache.put(key, splits=1, best=1, speed=0)
            elif stat.is_complete and job.samples >= 4 and mode != BACKGROUND:
                best, speed = old.get("best", job.splits), old.get("speed", 0)
                if job.connections <= 1 and job.splits > 1:
                    best, speed, trial = 1, job.peak, 1
                elif job.peak > 1.10 * speed:
                    best, speed = job.splits, job.peak
                    trial = min(16, 2 * best)
                else:
                    # Revert an unhelpful experiment; age out stale high water marks.
                    trial = best
                    speed = max(job.peak, int(speed * .95))
                self.cache.put(key, splits=trial, best=best, speed=speed)
        self.cache.save()
        return target


def _network_route():
    """Ask the OS which local address it would use. UDP connect sends no packets."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("192.0.2.1", 9))
            return sock.getsockname()[0]
    except OSError:
        return None


class Probe:
    """One in-flight probe at most. Resolver stalls cannot block RPC or shutdown."""

    def __init__(self):
        self.worker = None
        self.result = None
        self.next_at = 0.0

    def _measure(self, target: Address, generation: int):
        delay = None
        try:
            info = socket.getaddrinfo(*target, type=socket.SOCK_STREAM)
            for family, kind, proto, _, addr in info[:2]:
                if not allowed_ip(str(addr[0])):
                    continue
                try:
                    with socket.socket(family, kind, proto) as sock:
                        sock.settimeout(1.0)
                        start = time.monotonic()
                        sock.connect(addr)
                        delay = (time.monotonic() - start) * 1000
                        break
                except OSError:
                    continue
        except (OSError, UnicodeError):
            pass
        self.result = generation, delay

    def poll(self, target, now, generation):
        if self.worker is not None and self.worker.is_alive():
            return None
        result, self.result = self.result, None
        if now >= self.next_at:
            self.next_at = now + 12
            self.worker = threading.Thread(target=self._measure, args=(target, generation),
                                           name="HyDownload-latency", daemon=True)
            self.worker.start()
        if result and result[0] == generation:
            return result[1]
        return None


class Balance:
    """Estimate capacity passively, back off on latency, periodically test headroom."""

    def __init__(self):
        self.mode = SMART
        self.endpoint = None
        self.probe = Probe()
        self.route = None
        self.next_route_check = 0.0
        self.proxied = False
        self.generation = 0
        self.reset()

    def reset(self):
        self.generation += 1
        self.target = self.latency = self.baseline = None
        self.peak = self.next_update = self.next_trial = self.latency_until = 0.0
        self.limit = 0
        self.low_since = None
        self.status = "Idle"

    def configure(self, mode, endpoint):
        if mode not in (SMART, MAXIMUM, BACKGROUND):
            raise ValueError("Unknown download mode")
        target = address(endpoint.strip(), endpoint=True) if endpoint.strip() else None
        if (mode, target) != (self.mode, self.endpoint):
            self.mode, self.endpoint = mode, target
            self.reset()

    def sample(self, speed: int, active: bool, origin: Address | None):
        now = time.monotonic()
        if not active or self.mode == MAXIMUM:
            self.reset()
            if active:
                self.status = "Unlimited"
            return
        if now >= self.next_route_check:
            self.next_route_check = now + 5
            self.proxied = _proxy_configured()
            route = _network_route()
            if route != self.route:
                self.route = route
                self.reset()
        target = self.endpoint or origin
        if self.mode != SMART or self.proxied:
            target = None
        if target != self.target:
            self.generation += 1
            self.target, self.latency, self.baseline = target, None, None
        if target:
            delay = self.probe.poll(target, now, self.generation)
            if delay is not None:
                self.latency = delay
                self.baseline = min(delay, self.baseline if self.baseline is not None else delay)
                self.latency_until = now + 24
            if now >= self.latency_until:
                self.latency = self.baseline = None

        # Estimate available bandwidth from live traffic. Let a fresh transfer
        # ramp up before imposing a limit, then periodically try additional capacity.
        # A route can slow down without changing its local address. Relearn
        # after sustained under-utilisation, ignoring normal cap-induced drops.
        if self.limit and 0 < speed < self.limit * .75:
            if self.low_since is None:
                self.low_since = now
            elif now - self.low_since >= 9:
                self.peak = speed
                self.low_since = None
        else:
            self.low_since = None
        self.peak = max(speed, self.peak)
        if not self.peak:
            self.status = "Measuring"
            return
        if not self.next_update:
            self.next_update = now + (1 if self.mode == BACKGROUND else 4)
            self.next_trial = now + 35
            self.status = "Measuring"
            return
        if now < self.next_update:
            return
        self.next_update = now + 3
        if self.mode == BACKGROUND:
            self.status = "Background"
            fraction = .40
        elif self.latency is not None and self.baseline is not None and self.latency > self.baseline * 1.5 + 20:
            self.status = "Reducing latency"
            fraction = .70
        elif now >= self.next_trial:
            self.status = "Measuring"
            self.next_trial = now + 35
            self.limit = 0
            self.peak = speed
            return
        else:
            self.status = "Balancing" if self.latency is not None else "Passive"
            fraction = .92
        desired = max(1, int(self.peak * fraction))
        if not self.limit or abs(desired - self.limit) > self.limit * .05:
            self.limit = desired
