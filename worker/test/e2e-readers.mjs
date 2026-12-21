// End-to-end check of per-reader read_messages against `wrangler dev` (local storage only).
// Run: npm run dev (another shell, WORKSPACES=default), then: node test/e2e-readers.mjs
// Plays the Mac (bridge token) to put real to_duet messages in the mailbox, then reads them as "chat" and as "duet".
import { createHash, randomBytes } from "node:crypto";

process.env.NODE_TLS_REJECT_UNAUTHORIZED = "0";
const BASE = process.env.BRIDGE_URL ?? "https://localhost:8787";
const PASS = process.env.BRIDGE_PASS ?? "dev-only-passphrase";
const TOKEN = process.env.BRIDGE_TOKEN ?? "dev-only-bridge-token";
const REDIRECT = "http://127.0.0.1:53682/callback";
let failures = 0;
const check = (label, ok, detail = "") => {
  console.log(`${ok ? "✔ PASS" : "✖ FAIL"}  ${label}${ok || !detail ? "" : `  -> ${detail}`}`);
  if (!ok) failures++;
};
const show = (label, v) => console.log(`  ${label}: ${JSON.stringify(v)}`);

// ---- sign in as Claude (PKCE) ----
const reg = await fetch(`${BASE}/register`, {
  method: "POST", headers: { "Content-Type": "application/json" },
  body: JSON.stringify({ client_name: "e2e readers", redirect_uris: [REDIRECT], token_endpoint_auth_method: "none",
    grant_types: ["authorization_code"], response_types: ["code"] }),
}).then((r) => r.json());
const verifier = randomBytes(32).toString("base64url");
const challenge = createHash("sha256").update(verifier).digest("base64url");
const q = new URLSearchParams({ response_type: "code", client_id: reg.client_id, redirect_uri: REDIRECT, code_challenge: challenge,
  code_challenge_method: "S256", state: "s", scope: "mailbox", resource: `${BASE}/mcp` });
const page = await fetch(`${BASE}/authorize?${q}`, { redirect: "manual" });
const handle = ((await page.text()).match(/name="handle" value="([^"]+)"/) ?? [])[1];
const cookie = (page.headers.getSetCookie?.() ?? []).map((c) => c.split(";")[0]).join("; ");
const ok = await fetch(`${BASE}/authorize`, { method: "POST", redirect: "manual",
  headers: { "Content-Type": "application/x-www-form-urlencoded", Cookie: cookie, Origin: BASE },
  body: new URLSearchParams({ handle, decision: "approve", passphrase: PASS }) });
const code = new URL(ok.headers.get("location")).searchParams.get("code");
const tok = await fetch(`${BASE}/token`, { method: "POST", headers: { "Content-Type": "application/x-www-form-urlencoded" },
  body: new URLSearchParams({ grant_type: "authorization_code", code, redirect_uri: REDIRECT, client_id: reg.client_id,
    code_verifier: verifier, resource: `${BASE}/mcp` }) }).then((r) => r.json());
check("signed in", Boolean(tok.access_token));

let rpcId = 0;
const tool = async (name, args = {}) => {
  const r = await fetch(`${BASE}/mcp`, { method: "POST",
    headers: { Authorization: `Bearer ${tok.access_token}`, "Content-Type": "application/json", Accept: "application/json" },
    body: JSON.stringify({ jsonrpc: "2.0", id: ++rpcId, method: "tools/call", params: { name, arguments: args } }) }).then((x) => x.json());
  const t = r.result?.content?.[0]?.text ?? "";
  try { return JSON.parse(t); } catch { return t; }
};
const mac = (method, path, body) => fetch(`${BASE}/bridge/${path}`, { method,
  headers: { Authorization: `Bearer ${TOKEN}`, "Content-Type": "application/json", "X-Bridge-Host": "e2e-mac" },
  body: body ? JSON.stringify(body) : undefined }).then((r) => r.json());
const ids = (rows) => (Array.isArray(rows) ? rows.map((m) => m.id) : []);

// ---- a real to_duet message: Duet starts a session, the Mac claims the turn and answers ----
const started = await tool("start_session", { name: "e2e readers session", message: "say hi", request_id: `r-${Date.now()}` });
const sid = started.session?.id;
const work = await mac("POST", "work", { turns: true, jobs: false, slots: { busy: 1, max: 2 } });
check("the Mac claims the turn", work.turn?.session?.id === sid, JSON.stringify(work));
await mac("POST", `turns/${sid}/finish`, { ok: true, reply: "Hi Duet, turn done.", started: true });
const inbox = await mac("POST", "messages", { body: "General inbox note from the Mac." });
show("to_duet messages pushed", [`session ${sid}: "Hi Duet, turn done."`, `${inbox.message?.id}: "General inbox note from the Mac."`]);

const s0 = await tool("bridge_status");
show("bridge_status before any read", { unread_messages: s0.unread_messages, by_reader: s0.unread_messages_by_reader });
check("duet has 2 unread", s0.unread_messages === 2);

// ---- chat peeks (mark_read false): nothing changes ----
const peek = await tool("read_messages", { reader: "chat", mark_read: false });
show("chat peek (mark_read:false)", peek);
check("chat peek sees both", peek.length === 2);
const r0 = await tool("read_reports", { mark_read: false });
check("a peek posts no REDELIVERY", r0 === "No reports.", JSON.stringify(r0));

// ---- chat reads and marks (mark_read true): the old bug path ----
const drained = await tool("read_messages", { reader: "chat" });
show("chat read (mark_read:true)", ids(drained));
check("chat drains both", drained.length === 2);
check("chat's own cursor moved", (await tool("read_messages", { reader: "chat" })) === "No new messages.");
const s1 = await tool("bridge_status");
show("bridge_status after chat drained", { unread_messages: s1.unread_messages, by_reader: s1.unread_messages_by_reader });
check("duet still has 2 unread", s1.unread_messages === 2 && s1.unread_messages_by_reader?.chat === 0);

// ---- Duet reads with no reader (backward compatible) ----
const duet = await tool("read_messages", {});
show("duet read (no reader)", duet.map?.((m) => ({ id: m.id, session_id: m.session_id, body: m.body })));
check("Duet still gets both messages", duet.length === 2 && duet.some((m) => m.session_id === sid));
check("then Duet has none unread", (await tool("read_messages", { reader: "duet" })) === "No new messages.");

// ---- the REDELIVERY reports: one per message, never two ----
await tool("read_messages", { reader: "chat", unread_only: false });       // re-read history: must not fire again
await tool("read_messages", { reader: "cowork" });                         // duet already read: must not fire
const reports = await tool("read_reports", { mark_read: false });
show("reports", reports.map?.((r) => ({ title: r.title, sender: r.sender })));
const red = (Array.isArray(reports) ? reports : []).filter((r) => r.title.startsWith("REDELIVERY:"));
check("exactly two REDELIVERY reports (one per message)", red.length === 2, JSON.stringify(reports));
check("titles name the session and the reader", red.some((r) => r.title === "REDELIVERY: e2e readers session — consumed by chat")
  && red.some((r) => r.title === "REDELIVERY: general inbox — consumed by chat"));
const bad = await tool("read_messages", { reader: "no spaces" });
check("a bad reader id is refused", typeof bad === "string" && bad.includes("reader"), JSON.stringify(bad));
const st = await mac("GET", "status");
show("GET /bridge/status (runner view)", { unread_messages: st.unread_messages, by_reader: st.unread_messages_by_reader });

console.log(failures ? `\n✖ ${failures} check(s) failed` : "\n✔ all reader checks passed");
process.exit(failures ? 1 : 0);
