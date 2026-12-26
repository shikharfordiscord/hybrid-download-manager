# HyDownload 4.0 alpha performance report

Measurements used Apple Silicon macOS, Python 3.13.15 and aria2 1.37.0. All source files came from a deterministic loopback origin. The harness verifies every downloaded file with SHA-256. The numbers measure this machine and test fixture. They do not predict a particular ISP, website or torrent swarm.

## Sharing a busy link

Five transfers per mode, each 16 MiB, competed with repeated 64 KiB foreground reads on a shared origin capped at 4 MiB/s. Each run started with a new profile. Transfer speed is the median across runs. Foreground time is the median over the pooled foreground requests.

| Mode | Download MiB/s | Foreground request |
| --- | ---: | ---: |
| Smart Balance | 3.70 | 67.2 ms |
| Maximum Speed | 3.76 | 128.8 ms |
| Background | 1.54 | 20.8 ms |

Smart Balance preserved about 98% of Maximum Speed throughput while cutting median foreground time by 48% in this test. The modes start with different numbers of connections. A four-second transfer only just reaches the first Smart Balance adjustment. This measures the overall mode behavior, not the isolated effect of latency feedback. TCP probes were local. The experiment does not reproduce wide-area congestion.

[Raw mode results](results/modes.json) · [Exploratory 32 MiB runs, one sample per case](results/pilot.json)

## Engine overhead

The controller and standalone engine received the same explicit split settings. These are comparison settings, not the default mode settings. The 256 MiB comparison used 12 MiB/s per origin connection and one unreported warmup followed by five alternating runs per backend. All three backends reached 16 concurrent origin connections.

| 256 MiB transfer | Standalone | v3.2.1 | v4 alpha | v4 vs standalone |
| --- | ---: | ---: | ---: | ---: |
| Initial server backlog | 186.52 | 182.64 | 168.31 | 90.2% |
| Server backlog of 64 | 186.47 | 184.31 | 187.33 | 100.5% |

Speeds are median MiB/s. The first measurement missed the 95% target. The second met it after increasing the benchmark server's pending connection queue to accommodate a burst of 16 simultaneous starts. This was a fixture change. Host load and timing also vary between runs. The small difference between v4 and standalone is insufficient evidence of a speed advantage.

[Initial measurements](results/initial-sustained.json) · [Repeated measurements](results/sustained.json)

The first 32 MiB matrix used 24 MiB/s per connection and five alternating runs per configuration.

| Requested splits | Standalone | v3.2.1 | v4 alpha |
| ---: | ---: | ---: | ---: |
| 1 | 23.66 | 23.43 | 23.82 |
| 4 | 91.78 | 88.23 | 89.41 |
| 8 | 166.88 | 159.27 | 168.71 |
| 16 | 290.24 | 251.17 | 230.51 |

The 16-split short-file case missed the target. The 20 ms completion sampling interval is substantial for transfers under 150 ms. Without range support all cases stayed near 23–24 MiB/s. Higher split counts did not help those servers. [Full matrix](results/splits.json)

## Desktop

An isolated offscreen sample measured 0.11% process CPU over ten idle seconds, excluding the aria2 process, with clipboard monitoring and sleep prevention disabled. The first render of 1,000 synthetic rows took 10.6 ms and a refresh took 7.2 ms. This single sample is a regression reference, not a latency guarantee. [Desktop sample](results/desktop.json)

## Reproduce

Run the following from the project root with a trusted copy of the original source backup.

~~~sh
python benchmarks/http_benchmark.py --suite profiles --case contended --backends current --size-mib 16 --runs 5
python benchmarks/http_benchmark.py --case range/16 --size-mib 256 --connection-mib-per-second 12 --warmups 1 --runs 5 --backends raw baseline current --baseline /path/to/source.tar.gz
python benchmarks/desktop.py
~~~

Remaining validation includes physical Windows hardware, real browser interception, low-bandwidth and multi-gigabit WANs, proxy variations and long-running mixed queues. The 95% throughput goal is not established across all workloads.
