const el = id => document.getElementById(id);
const hosts = id => [...new Set(el(id).value.toLowerCase().split(/[\s,]+/).filter(Boolean))];
function origin(h) { return "https://" + h + "/*"; }
let previous = [];
async function check() {
  try {
    el("status").textContent = await isPaired(el("token").value.trim()) ? "Paired" : "Pairing needed";
  } catch { el("status").textContent = "Offline"; }
}
chrome.storage.local.get({enabled:true,pairingToken:"",minSizeMB:10,excluded:[],authorized:[]}).then(s=>{
  el("token").value=s.pairingToken;
  el("enabled").checked=s.enabled;
  el("size").value=s.minSizeMB;
  previous=s.authorized;
  for(const id of ["excluded","authorized"]) el(id).value=s[id].join(", ");
  check();
});
document.querySelector("form").onsubmit = async event=>{
  event.preventDefault();
  const excluded=hosts("excluded"), authorized=hosts("authorized");
  try {
    if ([...excluded,...authorized].some(h=>!/^[a-z0-9-]+(\.[a-z0-9-]+)*$/.test(h))) {
      el("status").textContent="Enter hostnames only"; return;
    }
    if (authorized.length && !await chrome.permissions.request({
      permissions:["cookies"], origins:authorized.map(origin)
    })) { el("status").textContent="Permission declined"; return; }
    const removed=previous.filter(h=>!authorized.includes(h));
    if (removed.length) await chrome.permissions.remove({
      permissions:authorized.length ? [] : ["cookies"], origins:removed.map(origin)
    });
    await chrome.storage.local.set({enabled:el("enabled").checked,pairingToken:el("token").value.trim(),
      minSizeMB:Number(el("size").value),excluded,authorized});
    previous=authorized;
    await check();
  } catch { el("status").textContent="Could not save"; }
};
