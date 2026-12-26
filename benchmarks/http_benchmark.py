"""Compare archived HyDownload, the working tree, and direct aria2 RPC on localhost."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import secrets
import shutil
import socket
import statistics
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from contextlib import contextmanager
from http.client import HTTPConnection
from pathlib import Path
from urllib.parse import urlsplit

from local_origin import MIB, OFFLINE_ARIA2_ARGS, LocalOrigin, Route, deterministic_bytes

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_BASELINE = ROOT / "benchmarks" / "baseline.tar.gz"
STAT_KEYS = ("status", "errorCode", "errorMessage", "completedLength", "connections")
PROFILES = ("Smart Balance", "Maximum Speed", "Background")
ARCHIVE_PARALLELISM = {"Smart Balance": 2, "Maximum Speed": 4, "Background": 1}
POLL_SECONDS = 0.60
COMPLETION_MS = max(1, int(os.getenv("HY_BENCH_POLL_MS", "20")))


@contextmanager
def direct_rpc(aria2c, destination):
    import aria2p

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    secret = secrets.token_urlsafe(32)
    config = destination.parent / "rpc.conf"
    config.touch(mode=0o600)
    config.write_text(f"rpc-secret={secret}\n")
    cmd = [
        aria2c, "--enable-rpc=true", "--rpc-listen-all=false", f"--rpc-listen-port={port}",
        f"--conf-path={config}", f"--dir={destination}", "--file-allocation=none",
        "--continue=true", "--max-concurrent-downloads=5", "--summary-interval=0",
        *(a for a in OFFLINE_ARIA2_ARGS if not a.startswith("--no-conf")),
    ]
    with subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as process:
        cli = aria2p.Client(host="http://127.0.0.1", port=port, secret=secret)
        try:
            deadline = time.monotonic() + 5
            while True:
                if process.poll() is not None or time.monotonic() >= deadline:
                    raise RuntimeError("Direct aria2 RPC did not start")
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                        break
                except ConnectionError:
                    time.sleep(0.02)
            yield cli, None
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    process.kill()


@contextmanager
def app_rpc(source_tree, aria2c, destination, profile):
    sys.path.insert(0, source_tree)
    from download_controller import DownloadController
    from engine_manager import Aria2Engine

    engine = Aria2Engine(download_dir=destination, aria2c_path=aria2c, extra_args=list(OFFLINE_ARIA2_ARGS))
    engine.allow_loopback = True
    with engine:
        controller = DownloadController(engine)
        if profile:
            controller.configure(profile)
        try:
            yield engine.client.client, controller
        finally:
            if hasattr(controller, "close"):
                controller.close()
            elif sys.platform != "win32" and engine.is_running:
                # The archived engine can wait on a synchronous RPC shutdown. The
                # transfer was already recorded and hashed, so stop it via SIGTERM.
                engine._process.terminate()
                try:
                    engine._process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    pass


def read_digest(path):
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


@contextmanager
def foreground_traffic(url):
    """Time small overlapping reads sharing the same rate-limited origin."""
    timings = []
    if not url:
        yield timings
        return
    stop = threading.Event()
    endpoint = urlsplit(url)

    def read_repeatedly():
        while not stop.is_set():
            start = time.monotonic()
            connection = HTTPConnection(endpoint.hostname, endpoint.port, timeout=2)
            try:
                connection.request("GET", endpoint.path)
                response = connection.getresponse()
                body = response.read()
                if response.status == 200 and len(body) == 64 * 1024 and not stop.is_set():
                    timings.append((time.monotonic() - start) * 1000)
            finally:
                connection.close()
            stop.wait(0.15)

    thread = threading.Thread(target=read_repeatedly, daemon=True)
    thread.start()
    try:
        yield timings
    finally:
        stop.set()
        thread.join(timeout=3)


def measure(worker):
    """Run entirely in an isolated child with HOME set before importing app code."""
    destination = Path(worker["destination"])
    destination.mkdir()
    target = (
        direct_rpc(worker["aria2c"], destination)
        if worker["backend"] == "raw"
        else app_rpc(worker["source_tree"], worker["aria2c"], destination, worker["profile"])
    )
    options = {}
    if worker["split"]:
        options.update({
            "split": str(worker["split"]),
            "max-connection-per-server": str(worker["split"]),
            "min-split-size": "1M",
        })
    urls = worker["urls"]
    with target as (client, controller), foreground_traffic(worker.get("foreground")) as latencies:
        group = None
        if controller is not None and len(urls) > 1:
            from repack_manager import RepackManager

            manager = RepackManager(controller, destination)
            title, items = next(iter(manager.parse_links_blob("\n".join(urls)).items()))
            group = manager.create_group(
                title, items, download_dir=destination, auto_extract=False,
                auto_verify=False, sequential=False,
            )
            if hasattr(group, "parallelism"):
                group.parallelism = ARCHIVE_PARALLELISM.get(worker["profile"], 2)
        start = time.monotonic()
        if group is not None:
            manager.start_group(group.group_id)
            gids = []
        elif controller is not None:
            gids = [controller.add(urls[0], options=options).gid]
        else:
            gids = [client.add_uri([url], options=options) for url in urls]
        elapsed = 0.0
        peak_connections = 0
        applied_limit = 0
        next_poll = start
        while time.monotonic() - start < 60:
            if controller is not None and time.monotonic() >= next_poll:
                next_poll = time.monotonic() + POLL_SECONDS
                stats = controller.get_all_stats()
                global_stats = {}
                if hasattr(controller, "tick"):
                    global_stats = controller.get_global_stats()
                    controller.tick(stats, global_stats)
                    applied_limit = max(applied_limit, global_stats.get("limit_bps", 0))
                if group is not None:
                    if hasattr(group, "parallelism"):
                        parallelism = ARCHIVE_PARALLELISM.get(worker["profile"], 2)
                        if global_stats.get("balance_status") == "Reducing latency":
                            parallelism = 1
                        manager.update_status({stat.gid: stat for stat in stats}, parallelism)
                    else:
                        manager.update_status()
                    if group.status.name == "ERROR":
                        raise RuntimeError(group.status_message)
                    gids = [part.gid for part in group.parts if part.gid is not None]
            state = [client.tell_status(gid, keys=list(STAT_KEYS)) for gid in gids]
            peak_connections = max([peak_connections, *(int(s.get("connections", 0)) for s in state)])
            errors = [s for s in state if s["status"] in ("error", "removed")]
            if errors:
                status = [(s["status"], s.get("errorCode"), s.get("errorMessage")) for s in errors]
                raise RuntimeError(f"Local transfer failed: {status}")
            if len(state) == len(urls) and all(s["status"] == "complete" for s in state):
                elapsed = time.monotonic() - start
                break
            time.sleep(COMPLETION_MS / 1000)
        if not elapsed:
            raise TimeoutError(f"Transfer did not complete: {state}")
        files = sorted(path for path in destination.iterdir() if path.is_file())
        written = {path.name: read_digest(path) for path in files}
        if written != worker["expected"]:
            raise AssertionError(f"Files differ from expected payloads: {written}")
        return {
            "elapsed_seconds": elapsed,
            "foreground_latency_ms": latencies.copy(),
            "peak_applied_limit_bytes_per_second": applied_limit,
            "peak_aria2_connections": peak_connections,
            "sha256": written,
        }


def experiment(origin, case, backend, source_tree, aria2c, home, index, payload):
    run = home / f"run-{index}"
    run.mkdir()
    paths = [
        f"/run-{index}/" + (f"archive.part{part + 1:02d}.rar" if case["parts"] > 1 else "payload.bin")
        for part in range(case["parts"])
    ]
    expected = {}
    for part, path in enumerate(paths):
        if case["parts"] == 1:
            body = payload
        else:
            size = len(payload) // case["parts"]
            body = payload[part * size : (part + 1) * size]
        origin.routes[path] = Route(body, case["range"], case["connection_rate"], case["delay"])
        expected[path.rsplit("/", 1)[-1]] = hashlib.sha256(body).hexdigest()
    foreground = ""
    if case["aggregate"]:
        foreground_path = f"/foreground/run-{index}.bin"
        origin.routes[foreground_path] = Route(payload[: 64 * 1024])
        foreground = origin.url(foreground_path)
    env = {key: value for key, value in os.environ.items() if not key.lower().endswith("_proxy")}
    env.update({"HOME": str(run), "USERPROFILE": str(run), "XDG_CONFIG_HOME": str(run / ".config")})
    config = {
        "backend": backend, "source_tree": str(source_tree), "destination": str(run / "download"),
        "aria2c": aria2c, "urls": [origin.url(path) for path in paths], "expected": expected,
        "profile": case["profile"] if backend == "current" else None, "split": case["split"],
        "foreground": foreground,
    }
    result = subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), "--worker"],
        env=env, cwd=run, input=json.dumps(config), capture_output=True, text=True, timeout=75,
    )
    if result.returncode:
        raise RuntimeError(f"{backend} {case['name']} failed: {result.stderr}")
    measurement = json.loads(result.stdout)
    snapshot = origin.snapshot()
    range_headers = [header for path, method, header, status in snapshot["requests"] if path in paths and method == "GET" and status == 206]
    measurement.update({
        **case,
        "backend": backend,
        "mib_per_second": sum((run / "download" / name).stat().st_size for name in expected) / MIB / measurement["elapsed_seconds"],
        "successful_range_requests": len(range_headers),
        "peak_origin_connections_per_file": max(snapshot["peak_connections"].get(path, 0) for path in paths),
        "peak_parallel_files": snapshot["peak_parallel_by_parent"].get(f"/run-{index}", 0),
    })
    shutil.rmtree(run)
    return measurement


def test_cases(suite):
    if suite in ("splits", "all"):
        for ranges in (True, False):
            for split in (1, 4, 8, 16):
                yield dict(name=f"{'range' if ranges else 'no-range'}/{split}", range=ranges,
                           split=split, parts=1, delay=0, aggregate=0, profile=None)
    if suite in ("profiles", "all"):
        for profile in PROFILES:
            for name, ranges, parts, delay, aggregate in (
                ("open", True, 1, 0, 0),
                ("no-range", False, 1, 0, 0),
                ("high-latency", True, 1, 0.10, 0),
                ("contended", True, 1, 0, 4 * MIB),
                ("multipart", True, 4, 0, 0),
            ):
                yield dict(name=f"{profile}/{name}", range=ranges, split=None, parts=parts,
                           delay=delay, aggregate=aggregate, profile=profile)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, default=DEFAULT_BASELINE)
    parser.add_argument("--backends", nargs="+", choices=("raw", "baseline", "current"),
                        default=("raw", "current"))
    parser.add_argument("--suite", choices=("splits", "profiles", "all"), default="splits")
    parser.add_argument("--runs", type=int, default=5)
    parser.add_argument("--warmups", type=int, default=0, help="Unreported warmup runs per backend and case")
    parser.add_argument("--case", action="append", help="Run only cases containing this name fragment")
    parser.add_argument("--size-mib", type=int, default=32)
    parser.add_argument("--connection-mib-per-second", type=int, default=24)
    parser.add_argument("--aria2c", default=shutil.which("aria2c"))
    parser.add_argument("--json", type=Path, help="Write every transfer measurement with SHA-256 digests")
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.worker:
        print(json.dumps(measure(json.load(sys.stdin))))
        return
    executable = shutil.which(args.aria2c) if args.aria2c else None
    if not executable:
        parser.error("aria2c was not found. Pass --aria2c or add it to PATH.")
    if args.runs < 1 or args.size_mib < 1 or args.connection_mib_per_second < 1 or args.warmups < 0:
        parser.error("Runs, size, and connection rate must be positive. Warmups must be nonnegative.")
    cases = list(test_cases(args.suite))
    known_names = {case["name"] for case in cases}
    if args.case:
        cases = [case for case in cases if any(
            case["name"] == name if name in known_names else name in case["name"] for name in args.case
        )]
    if not cases:
        parser.error("--case did not match any selected cases")
    payload = deterministic_bytes(args.size_mib * MIB)
    report = {
        "system": platform.platform(),
        "python": platform.python_version(),
        "aria2": subprocess.check_output([executable, "--version"], text=True).splitlines()[0],
        "payload_bytes": len(payload),
        "completion_poll_ms": COMPLETION_MS,
        "warmups_per_case_and_backend": args.warmups,
        "payload_sha256": hashlib.sha256(payload).hexdigest(),
        "results": [],
    }
    if "baseline" in args.backends:
        report["baseline_archive_sha256"] = read_digest(args.baseline)
    case_index = 0
    with tempfile.TemporaryDirectory(prefix="hydownload-benchmark-") as temp:
        home = Path(temp)
        original = home / "baseline"
        if "baseline" in args.backends:
            original.mkdir()
            with tarfile.open(args.baseline) as archive:
                archive.extractall(original, filter="data")
        for case in cases:
            case["connection_rate"] = args.connection_mib_per_second * MIB
            results = []
            backends = tuple(dict.fromkeys(args.backends))
            with LocalOrigin(case["aggregate"]) as origin:
                for repetition in range(-args.warmups, args.runs):
                    # Rotate backend order so warm caches and time drift don't favor one backend.
                    offset = repetition % len(backends)
                    for backend in backends[offset:] + backends[:offset]:
                        case_index += 1
                        measurement = experiment(origin, case, backend, original if backend == "baseline" else ROOT,
                                                 executable, home, case_index, payload)
                        if repetition < 0:
                            continue
                        measurement["repetition"] = repetition + 1
                        results.append(measurement)
            report["results"].extend(results)
            for backend in backends:
                matched = [value for value in results if value["backend"] == backend]
                latencies = [sample for item in matched for sample in item.get("foreground_latency_ms", [])]
                latency = f"  foreground median {statistics.median(latencies):.1f} ms" if latencies else ""
                print(f"{case['name']:<31} {backend:<9} "
                      f"{statistics.median(v['elapsed_seconds'] for v in matched):.3f}s median  "
                      f"{statistics.median(v['mib_per_second'] for v in matched):6.2f} MiB/s  "
                      f"peak sockets {max(v['peak_origin_connections_per_file'] for v in matched)}  "
                      f"peak files {max(v['peak_parallel_files'] for v in matched)}{latency}", flush=True)
            if args.json:
                args.json.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
