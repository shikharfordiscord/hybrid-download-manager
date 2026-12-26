# Local transfer benchmarks

The HTTP benchmark runs against a temporary loopback origin using aria2c. It reads the v3.2.1 source backup when comparing versions. Every worker starts with a fresh home directory and separate output folder. It disables aria2 config, netrc, proxies, DHT, local discovery, and peer exchange. The benchmark records SHA-256 for every finished file and aborts if any digest differs from the origin payload.

```sh
python benchmarks/http_benchmark.py --backends raw baseline --baseline /path/to/source.tar.gz --json /tmp/hydownload-baseline.json
python benchmarks/http_benchmark.py --json /tmp/hydownload-http.json
python benchmarks/http_benchmark.py --suite profiles --backends current --runs 3 --json /tmp/hydownload-profiles.json
```

The default compares raw aria2 and the current controller. To include the previous implementation, pass `--backends raw baseline current --baseline /path/to/source.tar.gz` with a trusted source snapshot. The benchmark executes Python from that archive. The `raw` backend submits directly to a standalone aria2 JSON-RPC daemon. `baseline` and `current` submit through each version's `DownloadController`. The default matrix runs 1, 4, 8, and 16 requested splits on both Range and no-Range routes. It rotates backend order for each of five repetitions. The 32 MiB payload uses deterministic random bytes with a nominal per-connection cap of 24 MiB/s.

Elapsed time starts immediately before submitting downloads and ends when aria2 reports actual completion, polling completion every 20 ms. It excludes daemon startup, digest calculation, and shutdown. The application controller and archive scheduler run on a 600 ms polling interval. Peak origin connections can include brief rejected Range attempts. The JSON field `successful_range_requests` counts only `206 Partial Content` responses.

The profiles suite tests a cold start for each mode and uses the application's archive scheduling limits. It compares an open origin, an origin that ignores Range, a 100 ms response delay, a shared 4 MiB/s origin, and a four-part group. The shared-capacity case overlaps the background transfer with repeated 64 KiB foreground reads and records their response latency. The response-delay case affects HTTP responses. The application's latency probe samples TCP handshakes, which remain local. `--case` can repeat to filter scenarios by name.

Run `python benchmarks/desktop.py` to sample idle process CPU and offscreen queue rendering. Run the real-daemon checks with the following command. Tests that require missing native binaries skip automatically. The suite uses a temporary home directory created before app imports.

```sh
python -m pytest -q tests/test_integration.py tests/test_regression.py
```

For the alpha 3 direct transfer comparison set `HY_BENCH_POLL_MS=3` and run the benchmark with `--case range/16 --size-mib 256 --connection-mib-per-second 24 --runs 7 --warmups 1 --backends baseline current` and the trusted alpha 2 source tarball as the baseline. This setting controls the test harness completion sampling only.
