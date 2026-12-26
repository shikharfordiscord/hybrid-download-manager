# HyDownload 4.0 alpha 3 | Mac security review

This review covers the desktop software and bundled browser companion. The comparison is with the alpha 2 source snapshot, the immediate predecessor of this build. The older installation in Applications was backed up separately. Its executable was not reverse engineered. Priority reflects potential impact and the scope of the change. This is a defensive engineering review with verified controls, not a penetration test or a guarantee that all defects have been found.

**Before.** The desktop app already had loopback RPC, a random daemon secret, user-scoped IPC, non-shell process launches, staged extraction and a separate credential transport. Remaining risks included broad extension trust, persistent browser authorization, local file permissions and reliance on the download engine for remote paths and network destinations.

**After.** The installation has stronger local access control and validates more untrusted data before use. Treat it as an evaluation build for trusted sources. The largest remaining risks are native HTTP redirects, untrusted peer traffic and native archive processing. No numerical security score is justified.

## Ranked remediation record

Source locations before and after refer to the two source archives. These entries include preventive hardening as well as confirmed configuration problems.

| Priority | Alpha 2 location and control gap | Alpha 3 disposition |
|---|---|---|
| High | engine_manager.py:366 exposed the RPC secret in process arguments | engine_manager.py:208–220,235 generates a new default secret on each start and uses a private temporary config deleted after startup. The actual daemon rejected an unauthenticated request. |
| High | download_controller.py:293–322 and engine_manager.py:323,346 depended on engine filename handling and global resume | hydownload/guard.py:22–44, download_controller.py:329–345 and hydownload/performance/relay.py:107–117,173–198 sanitize destination components, check output and control files, and choose fresh names. Direct files use the URL basename. Guarded transfers can use a sanitized server name. Tracked interrupted jobs can resume. |
| High | download_controller.py:316–322 passed torrent and magnet input to the daemon without an independent file-tree check | hydownload/downloads/metadata.py:14–182 and download_controller.py:352–367,517–536 validate a bounded in-memory copy and use a private metadata-only stage for magnets. Unsafe components, conflicting paths and links are rejected. Automatic torrent and Metalink following is disabled in engine_manager.py:346,369. |
| High, partial | download_controller.py:309, hydownload/performance/relay.py:61–71, hydownload/downloads/recovery.py:79 and hydownload/performance/policy.py:143 lacked a common public-address policy | hydownload/guard.py:47–100, download_controller.py:329–343, hydownload/performance/relay.py:38–139, hydownload/downloads/recovery.py:78 and hydownload/performance/policy.py:147 check destinations. Guarded HTTP pins the address per connection and allows up to five redirects. Ordinary direct files have only an initial destination check. See limits below. |
| High, partial | download_controller.py:316–322 accepted tracker, web-seed and bootstrap references from metadata | hydownload/downloads/metadata.py:123–182 rebuilds tracker lists, drops web seeds and bootstrap hints, and bounds parsing. HTTP trackers use the guarded transport. UDP trackers are resolved to checked public IPv4 addresses. Peer discovery remains native. |
| Medium | browser_interceptor.py:28,53,74,93 and extension/background.js:32 allowed extension schemes broadly, used a persistent key on queue requests and lacked session authorization on status | browser_interceptor.py:27,47–83,94–129,248–255, extension/manifest.json, extension/pairing.js:1–20 and extension/background.js:17–44 use the fixed Chromium extension identity, mutual proof and a new session credential per listener start. Originless local clients still require authentication. OPTIONS returns only preflight information. The extension ID is not an authentication secret. |
| Medium | app_state.py:60,97 and hydownload/storage/database.py:40–44 did not repair earlier permissions. Four legacy files were mode 0644 on this Mac | app_state.py:35–40,69,104–110, hydownload/storage/database.py:40–47 and main.py apply private file modes and atomic session writes. All six existing HyDownload state files were checked at 0600 after installation. Earlier session contents were preserved. |
| Medium, partial | hydownload/performance/relay.py:71 and download_controller.py:316–322 had no application-level size policy for metadata or transfer bodies | hydownload/guard.py:14–16, hydownload/downloads/metadata.py:14–55,75–121,158–167 and hydownload/performance/relay.py:46–139 add 8 MiB metadata, 1 MiB HTTP tracker, 10,000 torrent file, nesting and node limits. Transfer limit is 4 TiB. download_controller.py:256 checks active native jobs on polling, which is not a strict disk quota. |
| Medium, development only | requirements-dev.txt:4 used pytest 8.3.5, flagged by PyPI. See the [pytest advisory](https://github.com/advisories/GHSA-6w46-j5rx-g56g). | requirements-dev.txt:3–4 upgrades pytest and PyInstaller. requirements.txt:2–3 pins the updated Qt packages. [Build inventory and check scope](docs/dependencies.md) |
| Low, preventive | platform_service.py:201,209 and repack_manager.py:759,780 already used argument arrays but lacked explicit option terminators | platform_service.py:201,209 and repack_manager.py:763,786 add terminators. repack_manager.py:721–793 restricts extraction to a child directory and validates member names. main_ui.py:772–781 reveals common executable and installer types in Finder even for manual Open. |

## Boundaries and remaining work

- The app uses PyQt widgets. Electron, Tauri, embedded web content and cloud logins are absent. Browser companion and relay listen on IPv4 loopback. The local window socket uses a per-run credential and user access restrictions in hydownload/ui/instance.py:23–58,120. aria2 uses localhost RPC with wildcard CORS disabled. The native daemon controls its own HTTP/WebSocket origin handling. There is no independent exact-origin filter around native RPC. Keep the secret private. See the [aria2 options reference](https://aria2.github.io/manual/en/html/aria2c.html).
- Browser handoffs, signed or credentialed links, extensionless endpoints, torrent URLs and HTTP trackers use a guarded transport. It rejects non-public destinations, disables implicit proxies and blocks credentialed cross-origin redirects. HTTPS certificate checks are enabled. Ordinary file links go straight to aria2 after initial scheme, address and filename checks. Subsequent DNS lookups, redirects and exact response size are under aria2 control. Do not rely on complete private-network isolation or a hard size limit for ordinary links. Local-only loopback fixtures explicitly opt in during tests. Normal desktop downloads from LAN hosts are disabled.
- DHT and peer exchange remain enabled. BitTorrent can listen on non-loopback peer ports 6881–6999. These are separate from the control interfaces. Local peer discovery is off. The app does not request UPnP or NAT-PMP mappings. Encryption negotiation is enabled with plaintext compatibility. It does not hide your IP. No router behavior or all-peer address filtering was verified. The application cap applies after aria2 has received magnet metadata. No separate process memory ceiling was imposed on aria2. Pure v2 torrent metadata, some nonstandard paths and web seeds are unsupported.
- File checks occur before handing off to native libraries. They are not a sandbox against concurrent changes by another local process. Use a dedicated folder, avoid shared writable folders and leave optional extraction disabled for untrusted downloads. Paths and older session files may contain private information. The persistent pairing key is stored in the user's profile and the paired browser's local extension storage. Rotate it in Settings if needed.
- The application is ad-hoc signed, not notarized. Windows, live browser pairing, hostile local processes, native-library supply chain and public Internet behavior were not independently certified.

## Local verification checklist

1. Quit other copies. Open the installed app, click the menu bar icon and check the original table, sleep control and inspector. Open Settings to see pairing controls. In Terminal, use `lsof -nP -iTCP -sTCP:LISTEN | grep -Ei 'HyDownload|aria2c'`. Compare the RPC port on the sidebar and browser port 6801 with their loopback listeners. Peer ports may be public.
2. When using Chromium, remove the older unpacked companion and load the installed Contents/Resources/extension folder. Pair in Settings. Restart the app and check that the companion reconnects. The session test checks that the prior token expires.
3. Use a temporary download folder and download a harmless public sample twice. Verify that the first file is unchanged. Pause a larger file, restart and check resume. Verify that completion does not launch the downloaded file.
4. Run the tests below from the project directory with the development environment activated. They use disposable profiles, local HTTP/TLS fixtures and a controlled seeder. Check the component, collision, address, metadata, certificate, session, credentials, archive and torrent results.
5. Check the local file modes and run the packaged application self-test. The self-test uses a disposable profile and exits on completion.

```sh
python -m pytest -q
node --test tests/extension.test.cjs
python -m pip check
stat -f '%Lp %N' ~/.aria2/hydownload*
codesign --verify --deep --strict "/Applications/hydownload managers.app"
"/Applications/hydownload managers.app/Contents/MacOS/HyDownload" --smoke-test
```

## Speed decision

The baseline was the alpha 2 source archive. The same local Range server supplied 256 MiB at 24 MiB/s per connection. Every completed payload was SHA-256 verified. Forcing every ordinary download through the relay reduced median throughput at 16 connections from 367.48 to 355.99 MiB/s in five runs. That variant was discarded. The first native comparison gave 366.25 and 357.56 MiB/s with 20 ms completion sampling and some overlap with packaging. A separate seven-run comparison with one warm-up and 3 ms sampling gave 365.78 and 364.33 MiB/s. The final difference was about 0.4%, approximately one sampling interval. These local measurements cannot predict Internet performance or prove zero overhead.

[Relay trial](benchmarks/results/alpha3-relay.json) · [Initial native trial](benchmarks/results/alpha3-native.json) · [Final native comparison](benchmarks/results/alpha3-final.json)
