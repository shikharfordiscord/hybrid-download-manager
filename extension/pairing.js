// Authenticate both sides without sending the long-term pairing key.
const base = "http://127.0.0.1:6801";
async function isPaired(token) {
  if (!token) return false;
  const nonce = crypto.randomUUID().replaceAll("-", "");
  const bytes = new TextEncoder();
  const key = await crypto.subtle.importKey("raw", bytes.encode(token),
    {name:"HMAC", hash:"SHA-256"}, false, ["sign","verify"]);
  async function sign(message) {
    const raw = new Uint8Array(await crypto.subtle.sign("HMAC", key, bytes.encode(message)));
    return Array.from(raw, n=>n.toString(16).padStart(2,"0")).join("");
  }
  const r = await fetch(base + "/proof/" + nonce, {
    headers: {"X-HyDownload-Proof":await sign("client:"+nonce)},
    cache:"no-store", redirect:"error", signal:AbortSignal.timeout(1500)
  });
  if (!r.ok) return false;
  const {proof,session} = await r.json();
  if (![proof,session].every(s=>typeof s==="string" && /^[0-9a-f]{64}$/.test(s))) return false;
  const mac = new Uint8Array(proof.match(/../g).map(s=>parseInt(s,16)));
  if (!await crypto.subtle.verify("HMAC",key,mac,bytes.encode("server:"+nonce+":"+session))) return false;
  return sign("session:"+session);
}
