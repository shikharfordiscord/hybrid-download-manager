# HyDownload 4.0 alpha

HyDownload is a Python and PyQt6 desktop download manager. aria2 handles HTTP, HTTPS, magnet links and torrents. The app manages the queue, bandwidth, verification and recovery. 7-Zip handles split archives.

**This is a local evaluation build.** Close earlier versions before opening it. The first launch imports the previous queue and can resume unfinished transfers. Read [Upgrading](#upgrading) before using your regular profile.

![A sample queue showing transfer progress, paused jobs and an archive batch](docs/transfers.png)

The screenshot uses sample data. [See the inspector](docs/inspector.png) or read the [benchmark results](benchmarks/RESULTS.md).

See the [security changes and remaining limits](SECURITY-REVIEW.md) before downloading.

## Using the app

Choose **+ Add URL / Magnet**, paste one link per line, or drop a torrent file on the window. The queue supports search, category filters, multi-selection and contextual controls. Click a row and open the inspector for speed history, file selection, connections and activity. Removing a job leaves its files on disk.

Select a transfer and click the toolbar play/pause button or press Space. For a mixed selection, the button pauses running transfers first. Once all selected transfers are paused, it resumes them together. Selecting an archive part controls its batch. The button follows the engine's reported status. Short transitions respect the system Reduce Motion preference when Qt reports it.

| Mode | What changes |
| --- | --- |
| Smart Balance | The default. Estimates throughput, leaves some headroom and backs off when measured connection times increase. |
| Maximum Speed | Releases the global download cap and starts new HTTP jobs with a higher initial connection budget. |
| Background | Limits new HTTP jobs to two connections and targets about 40% of observed peak throughput after an initial measurement. |

A mode change updates live bandwidth limits on the next engine poll. New transfers use the selected split strategy. Changing the number of connections on a running transfer could interrupt it. Actual throughput depends on the network, server, storage and peers.

Smart Balance samples TCP connection time to an active download host. It falls back to transfer statistics for torrents, unavailable probes and proxy configurations. You can enable an independent HTTPS host in Settings. That host can observe your IP address and connection timing. The probe sends no HTTP request, cookies or file details. A slow connection to one host can reflect conditions on that server.

### Archives and torrents

Paste all links for a split archive together. HyDownload checks numbering and rejects gaps or duplicate volumes before submission. It cannot infer a missing final volume from a list that ends early. Choose sequential transfers or allow the scheduler to adjust parallelism. Place corresponding .sha256 or .md5 manifests in the batch directory before verification. A matching checksum only establishes agreement with the provided manifest. Obtain it from a trusted source.

Extraction uses a temporary directory and refuses an existing output folder. Only extract archives from sources you trust. The app does not provide an operating system sandbox for 7-Zip. Password prompts and link entries are unsupported.

Torrent peers can see your network address. Downloading may involve uploads. Continued seeding is opt-in. Select files from the inspector after torrent metadata arrives.

## Upgrading

1. Quit the old app. Keep a private backup of its state and unfinished downloads.
2. Optionally run the isolated smoke test below. It uses a disposable profile and a local HTTP server.
3. Start HyDownload. The new worker imports v3 queue metadata once into ~/.aria2/hydownload.sqlite3. It imports old history as paused entries, rather than automatically resubmitting all old URLs. Review the migrated queue.
4. Reinstall or reload the [browser companion](extension/README.md) and pair it with the token in Settings.

The old hydownload.session and JSON files stay in place for rollback. They may contain previously saved cookies and private links. Keep them private, retire them when rollback is no longer needed and revoke any credentials you believe were exposed. Older versions do not understand the new database. To roll back, quit v4 and restore the original profile and matching download files together.

The worker stores transfer snapshots, file paths, status, archive records, preferences and recent events in SQLite. Bounded numeric metrics and server profiles use separate atomic JSON caches. The pairing token is a separate local file. Cookies and authorization headers stay in memory during new transfers. URLs with query parameters or credentials are excluded from replay. Ordinary URLs and filenames may still contain private information, including access codes embedded in paths. Protect your profile accordingly.

Interrupted private transfers can require a fresh link. HyDownload can request a strong ETag and size for signed HTTP links. It refuses to combine partial bytes with a replacement it cannot match. If the server provides no usable validator or needs new cookies, start a fresh download in a different folder and retain the old partial file until you verify the replacement.

## Running from source

Use Python 3.12 or 3.13. Install aria2 and 7-Zip on PATH. On macOS the Homebrew packages are aria2 and sevenzip. On Windows install the corresponding 64-bit tools.

~~~sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-dev.txt
python main.py --smoke-test
python main.py
~~~

On Windows, use the Python launcher to create the environment and activate .venv\\Scripts\\Activate.ps1 in PowerShell. For runtime only, install requirements.txt.

## Verification and packaging

~~~sh
python -m pytest -q
node --test tests/extension.test.cjs
ruff check .
mypy --follow-imports=silent hydownload/backend.py hydownload/storage hydownload/archives hydownload/downloads hydownload/browser hydownload/performance download_controller.py engine_manager.py
~~~

The integration tests use disposable profiles, a local HTTP server, a local torrent tracker and a controlled peer. Tests that need missing native dependencies are skipped. See [benchmark instructions](benchmarks/README.md).

- On Apple Silicon macOS, run ./bundle_app.sh. The output is dist-v4/HyDownload.app. Test its Contents/MacOS/HyDownload executable with --smoke-test. Local builds use an ad-hoc signature and are not notarized.
- On Windows, run .\\build_windows.ps1. The executable is dist-v4\\HyDownload\\HyDownload.exe. Keep the full directory together.
- The GitHub workflow builds both platforms, runs packaged smoke tests and creates draft releases only for version tags. Check signing, platform compatibility, [project terms](LICENSE) and [third-party licensing](THIRD_PARTY.md) before publishing.

## Code map

| Area | Entry points |
| --- | --- |
| Desktop and single instance | main.py, main_ui.py, ui_components.py, styles.qss, hydownload/ui |
| Worker and display models | hydownload/backend.py, queue_manager.py |
| Engine and performance | engine_manager.py, download_controller.py, hydownload/performance |
| Queue journal and recovery | hydownload/storage, hydownload/downloads, app_state.py |
| Archives | repack_manager.py, hydownload/archives |
| Browser | browser_interceptor.py, hydownload/browser, extension |
| System services | platform_service.py, clipboard_monitor.py |
