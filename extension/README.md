# HyDownload browser companion

1. If upgrading from an older unpacked version, remove its old registration first. The new extension uses a fixed ID. Open the desktop app and copy its pairing token from Settings.
2. In a Chromium browser, open the extension manager, enable developer mode and choose **Load unpacked**.
3. Select the extension directory containing manifest.json. In the macOS bundle, use Contents/Resources/extension. In a Windows build, use _internal/extension.
4. Open the extension popup, paste the token, select **Save preferences** and confirm **Paired**. Rotate the token in the app and pair again if it was exposed.

The extension checks the desktop app on 127.0.0.1 port 6801 before handing over matching downloads. It asks the browser to cancel only after the desktop app has accepted the job. Acceptance means queued. The remote server can still reject a later request.

The default threshold is 10 MB. Split volumes and files of unknown size bypass the threshold. Exclusions use exact hostnames. Private browser windows and downloads initiated by other extensions are skipped.

Cookie sharing is off by default. If an HTTPS download needs a login, optionally add the exact final host in the popup and grant the browser's permission request. Only allow sites you trust. HyDownload receives matching cookies and blocks redirects to a different origin on credentialed requests. Removing a host revokes the extension's granted access for that host. Keep downloads that require other authentication mechanisms in the browser.
