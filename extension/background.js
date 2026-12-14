// background.js — Intercepts downloads and forwards to hydownload managers (127.0.0.1:6801)

const DEFAULT_SERVER_URL = "http://127.0.0.1:6801/add";
const DEFAULT_EXTENSIONS = [
  "zip", "rar", "7z", "tar", "gz", "bz2", "xz",
  "iso", "dmg", "pkg", "exe", "msi", "bin",
  "part", "001", "002", "003", "r00", "r01"
];

chrome.runtime.onInstalled.addListener(() => {
  chrome.storage.local.get(["enabled", "extensions", "minSizeMB"], (res) => {
    const defaults = {};
    if (res.enabled === undefined) defaults.enabled = true;
    if (res.extensions === undefined) defaults.extensions = DEFAULT_EXTENSIONS;
    if (res.minSizeMB === undefined) defaults.minSizeMB = 10;
    if (Object.keys(defaults).length > 0) {
      chrome.storage.local.set(defaults);
    }
  });
});

chrome.downloads.onDeterminingFilename.addListener((item, suggest) => {
  chrome.storage.local.get(["enabled", "extensions", "minSizeMB", "pairingToken"], async (res) => {
    try {
      const isEnabled = res.enabled !== false;
      const pairingToken = (res.pairingToken || "").trim();
      if (!isEnabled || !pairingToken) {
        suggest();
        return;
      }

      const filename = item.filename || "";
      const ext = filename.includes(".") ? filename.split(".").pop().toLowerCase() : "";
      const extensions = res.extensions || DEFAULT_EXTENSIONS;
      const isMatchedExt = extensions.includes(ext);
      const isMultipart =
        /\.part\d+\.(rar|7z|zip|exe)$/i.test(filename) ||
        /\.(r\d{2,3}|z\d{2,3}|\d{3,4})$/i.test(filename);

      if (!isMatchedExt && !isMultipart) {
        suggest();
        return;
      }

      // Enforce minSizeMB when fileSize is known (multipart archives always bypass minSizeMB)
      const minSizeMB = typeof res.minSizeMB === "number" ? res.minSizeMB : 10;
      const minSizeBytes = minSizeMB * 1024 * 1024;
      if (!isMultipart && item.fileSize > 0 && item.fileSize < minSizeBytes) {
        suggest();
        return;
      }

      // Use finalUrl (post-redirect) so cookies are only fetched for the final destination
      const targetUrl = item.finalUrl || item.url;
      if (!targetUrl || !/^https?:\/\//i.test(targetUrl)) {
        suggest();
        return;
      }

      let cookieHeader = "";
      try {
        const cookies = await chrome.cookies.getAll({ url: targetUrl });
        cookieHeader = cookies.map(c => `${c.name}=${c.value}`).join("; ");
      } catch (e) {
        console.warn("Could not retrieve cookies for finalUrl:", e);
      }

      const response = await fetch(DEFAULT_SERVER_URL, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-HyDownload-Token": pairingToken
        },
        body: JSON.stringify({
          url: targetUrl,
          filename: filename,
          referrer: item.referrer || "",
          fileSize: item.fileSize || 0,
          cookies: cookieHeader
        })
      });

      if (response.ok) {
        chrome.downloads.cancel(item.id, () => {
          void chrome.runtime.lastError;
          suggest();
        });
      } else {
        console.warn(`[hydownload managers] Desktop app returned ${response.status}; falling back to browser.`);
        suggest();
      }
    } catch (err) {
      console.warn(`[hydownload managers] Desktop app unreachable; falling back to browser.`, err);
      suggest();
    }
  });

  return true;
});
