# Alpha 3 build inventory

This table covers the isolated Python build environment on the Mac, including development tools. The release check compared installed file hashes with each package's local RECORD entries where SHA-256 was available. The PyPI version JSON responses returned no active advisory identifiers for these versions. No file hash discrepancies were reported. The check does not independently authenticate authors or verify the upstream packages against a separate trust root.

| Distribution | Version |
|---|---|
| PyQt6 | 6.12.2 |
| PyQt6-Qt6 | 6.12.1 |
| PyQt6_sip | 13.13.2 |
| Pygments | 2.21.1 |
| altgraph | 0.17.5 |
| aria2p | 0.12.1 |
| certifi | 2026.11.20 |
| charset-normalizer | 3.5.3 |
| idna | 3.22 |
| iniconfig | 2.3.1 |
| loguru | 0.8.0 |
| macholib | 1.16.4 |
| mypy | 1.15.0 |
| mypy_extensions | 1.2.0 |
| packaging | 26.4 |
| pip | 26.2.1 |
| platformdirs | 4.16.0 |
| pluggy | 1.7.0 |
| pyinstaller | 6.22.3 |
| pyinstaller-hooks-contrib | 2026.11 |
| pytest | 9.2.0 |
| pytest-qt | 4.4.0 |
| requests | 2.34.2 |
| ruff | 0.11.2 |
| setuptools | 84.2.1 |
| typing_extensions | 4.16.0 |
| urllib3 | 2.8.1 |
| websocket-client | 1.9.2 |

The runtime imports outside the standard library and project are PyQt6, aria2p and certifi. The app also bundles Homebrew aria2 1.37.0 revision 3 and 7-Zip 26.06. The Mac build verifies ad-hoc signing, relocation and startup of the bundled executables. Native libraries, their full dependency trees, Chromium and Windows require separate advisory and vendor provenance review.
