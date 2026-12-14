// popup.js — Connection check, pairing token, and preference toggle

document.addEventListener("DOMContentLoaded", async () => {
  const badge = document.getElementById("status-badge");
  const toggle = document.getElementById("toggle-enabled");
  const tokenInput = document.getElementById("pairing-token");
  const saveBtn = document.getElementById("save-token");

  async function checkStatus(token) {
    try {
      const headers = token ? { "X-HyDownload-Token": token } : {};
      const res = await fetch("http://127.0.0.1:6801/ping", { headers });
      if (res.ok) {
        const data = await res.json();
        if (data.authenticated) {
          badge.textContent = "Paired";
          badge.className = "badge online";
        } else {
          badge.textContent = "Token Needed";
          badge.className = "badge offline";
        }
      } else {
        badge.textContent = "Offline";
        badge.className = "badge offline";
      }
    } catch (e) {
      badge.textContent = "Offline";
      badge.className = "badge offline";
    }
  }

  chrome.storage.local.get(["enabled", "pairingToken"], (res) => {
    toggle.checked = res.enabled !== false;
    tokenInput.value = res.pairingToken || "";
    checkStatus(tokenInput.value.trim());
  });

  toggle.addEventListener("change", () => {
    chrome.storage.local.set({ enabled: toggle.checked });
  });

  saveBtn.addEventListener("click", () => {
    const token = tokenInput.value.trim();
    chrome.storage.local.set({ pairingToken: token }, () => {
      checkStatus(token);
    });
  });
});
