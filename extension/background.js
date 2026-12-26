importScripts("pairing.js");

const match = /\.(zip|rar|7z|tar|gz|bz2|xz|iso|dmg|pkg|exe|msi|bin)$/i;
const volume = /(?:\.part\d+\.(rar|7z|zip)|\.(r\d{2,3}|z\d{2,3}|\d{3,4}))$/i;

async function sendDownload(item) {
  const settings = await chrome.storage.local.get({
    enabled: true, pairingToken: "", minSizeMB: 10, excluded: [], authorized: []
  });
  if (!settings.enabled || !settings.pairingToken || item.incognito || item.byExtensionId) return;
  const url = new URL(item.finalUrl || item.url);
  if (!["https:", "http:"].includes(url.protocol) || url.username || url.password) return;
  if (settings.excluded.includes(url.hostname) || settings.excluded.includes(new URL(item.url).hostname)) return;
  const size = item.fileSize > 0 ? item.fileSize : item.totalBytes;
  if (!volume.test(item.filename) &&
      (!match.test(item.filename) || (size > 0 && size < settings.minSizeMB * 1048576))) return;
  let session = await isPaired(settings.pairingToken);
  if (!session) return;

  const data = {url: url.href, filename: item.filename, requestId: crypto.randomUUID()};
  if (url.protocol === "https:" && settings.authorized.includes(url.hostname)) {
    const allowed = await chrome.permissions.contains({permissions: ["cookies"], origins: [url.origin+"/*"]});
    if (!allowed) return;
    const cookies = await chrome.cookies.getAll({url: url.href});
    data.cookies = cookies.map(c => c.name+"="+c.value).join("; ");
    data.allowCredentials = true;
  }
  // Retries use the same ID so a lost response cannot enqueue another transfer.
  for (let attempt=0; attempt<2; attempt++) {
    try {
      const r = await fetch(base + "/add", {
        method: "POST", redirect: "error", signal: AbortSignal.timeout(8500),
        headers: {"Content-Type":"application/json", "X-HyDownload-Token":session},
        body: JSON.stringify(data)
      });
      if (r.ok && (await r.json()).status === "queued") {
        await chrome.downloads.cancel(item.id);
      }
      return;
    } catch {
      if (attempt) return;
      session = await isPaired(settings.pairingToken);
      if (!session) return;
    }
  }
}
chrome.downloads.onDeterminingFilename.addListener((item,suggest) => {
  sendDownload(item).catch(() => {}).finally(() => suggest());
  return true;
});
