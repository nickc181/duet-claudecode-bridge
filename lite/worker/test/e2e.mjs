// End-to-end test against `wrangler dev --local-protocol https`.
// Plays Claude: registers, signs in with PKCE, calls every tool, then plays the Mac checker.
// Run: npm run dev (in another shell), then npm test.
import { createHash, randomBytes } from "node:crypto";

process.env.NODE_TLS_REJECT_UNAUTHORIZED = "0"; // wrangler dev uses a self-signed certificate
const BASE = process.env.BRIDGE_URL ?? "https://localhost:8797";
const PASS = process.env.BRIDGE_PASS ?? "dev-only-passphrase";
const TOKEN = process.env.BRIDGE_TOKEN ?? "dev-only-bridge-token";
const PHONE = process.env.PHONE_TOKEN ?? "dev-only-phone-token";
const REDIRECT = "http://127.0.0.1:53682/callback";

let failures = 0;
function check(label, ok, detail = "") {
  console.log(`${ok ? "✔ PASS" : "✖ FAIL"}  ${label}${ok || !detail ? "" : `  -> ${detail}`}`);
  if (!ok) failures++;
}

const b64url = (buf) => buf.toString("base64url");
const cookieOf = (res) => (res.headers.getSetCookie?.() ?? []).map((c) => c.split(";")[0]).join("; ");

async function authorizeUrl(clientId, redirect, challenge) {
  const q = new URLSearchParams({
    response_type: "code", client_id: clientId, redirect_uri: redirect,
    code_challenge: challenge, code_challenge_method: "S256", state: "s1",
    scope: "mailbox", resource: `${BASE}/mcp`,
  });
  return `${BASE}/authorize?${q}`;
}

// ---- discovery ----
const unauth = await fetch(`${BASE}/mcp`, { method: "POST", body: "{}" });
check("unauthenticated /mcp answers 401", unauth.status === 401, String(unauth.status));
check("401 points at resource metadata", (unauth.headers.get("www-authenticate") ?? "").includes("resource_metadata"));

const prm = await fetch(`${BASE}/.well-known/oauth-protected-resource/mcp`).then((r) => r.json()).catch(() => ({}));
check("protected resource metadata names /mcp", prm.resource === `${BASE}/mcp`, JSON.stringify(prm));
const asm = await fetch(`${BASE}/.well-known/oauth-authorization-server`).then((r) => r.json()).catch(() => ({}));
check("authorization server metadata has a registration endpoint", Boolean(asm.registration_endpoint));
check("authorization server advertises S256 PKCE", (asm.code_challenge_methods_supported ?? []).includes("S256"));

// ---- dynamic registration ----
const reg = await fetch(`${BASE}/register`, {
  method: "POST", headers: { "Content-Type": "application/json" },
  body: JSON.stringify({
    client_name: "e2e test", redirect_uris: [REDIRECT, "https://evil.example/cb"],
    token_endpoint_auth_method: "none", grant_types: ["authorization_code", "refresh_token"], response_types: ["code"],
  }),
}).then((r) => r.json());
check("client registers", Boolean(reg.client_id), JSON.stringify(reg));

const verifier = b64url(randomBytes(32));
const challenge = b64url(createHash("sha256").update(verifier).digest());

// ---- a foreign redirect is refused ----
const evil = await fetch(await authorizeUrl(reg.client_id, "https://evil.example/cb", challenge), { redirect: "manual" });
check("sign-in refuses a non-Claude redirect", evil.status === 403, String(evil.status));

// ---- consent page ----
const pageRes = await fetch(await authorizeUrl(reg.client_id, REDIRECT, challenge), { redirect: "manual" });
const html = await pageRes.text();
const cookie = cookieOf(pageRes);
const handle = (html.match(/name="handle" value="([^"]+)"/) ?? [])[1];
check("consent page renders with a handle", pageRes.status === 200 && Boolean(handle), String(pageRes.status));
check("consent page warns about a local redirect", html.includes("app on this computer"));
check("consent page blocks framing", /frame-ancestors|DENY/i.test(
  `${pageRes.headers.get("content-security-policy")} ${pageRes.headers.get("x-frame-options")}`));

const post = (fields) => fetch(`${BASE}/authorize`, {
  method: "POST", redirect: "manual",
  headers: { "Content-Type": "application/x-www-form-urlencoded", Cookie: cookie, Origin: BASE },
  body: new URLSearchParams(fields),
});

const wrong = await post({ handle, decision: "approve", passphrase: "not-it" });
check("wrong passphrase is refused", wrong.status === 401, String(wrong.status));

const right = await post({ handle, decision: "approve", passphrase: PASS });
const loc = right.headers.get("location") ?? "";
const code = new URL(loc || "http://x/").searchParams.get("code");
check("right passphrase redirects with a code", right.status === 302 && Boolean(code), `${right.status} ${loc}`);
check("redirect goes to the registered loopback", loc.startsWith(REDIRECT));

// ---- token exchange ----
const tok = await fetch(`${BASE}/token`, {
  method: "POST", headers: { "Content-Type": "application/x-www-form-urlencoded" },
  body: new URLSearchParams({
    grant_type: "authorization_code", code, redirect_uri: REDIRECT, client_id: reg.client_id,
    code_verifier: verifier, resource: `${BASE}/mcp`,
  }),
}).then((r) => r.json());
check("code exchanges for an access token", Boolean(tok.access_token), JSON.stringify(tok));
check("a refresh token is issued", Boolean(tok.refresh_token));

// ---- MCP ----
let rpcId = 0;
async function rpc(method, params = {}) {
  const res = await fetch(`${BASE}/mcp`, {
    method: "POST",
    headers: { Authorization: `Bearer ${tok.access_token}`, "Content-Type": "application/json", Accept: "application/json, text/event-stream" },
    body: JSON.stringify({ jsonrpc: "2.0", id: ++rpcId, method, params }),
  });
  return res.json();
}
const tool = async (name, args = {}) => {
  const r = await rpc("tools/call", { name, arguments: args });
  const t = r.result?.content?.[0]?.text ?? "";
  try { return { error: r.result?.isError, data: JSON.parse(t) }; } catch { return { error: r.result?.isError, data: t }; }
};

const init = await rpc("initialize", { protocolVersion: "2025-06-18", capabilities: {}, clientInfo: { name: "e2e", version: "1" } });
check("initialize echoes a supported protocol", init.result?.protocolVersion === "2025-06-18", JSON.stringify(init));
const note = await fetch(`${BASE}/mcp`, {
  method: "POST", headers: { Authorization: `Bearer ${tok.access_token}`, "Content-Type": "application/json" },
  body: JSON.stringify({ jsonrpc: "2.0", method: "notifications/initialized" }),
});
check("a notification gets 202", note.status === 202, String(note.status));

// ---- only the six kept tools, plus leave_note ----
const list = await rpc("tools/list");
const names = (list.result?.tools ?? []).map((t) => t.name).sort().join(",");
check("exactly nine tools are listed", names === [
  "bridge_status", "end_session", "leave_note", "list_sessions", "mark_texts_handled", "read_messages", "send_message", "start_session", "texts_to_answer"].join(","), names);
for (const gone of ["send_job", "get_job", "list_jobs", "cancel_job", "post_report", "read_reports"]) {
  const r = await tool(gone, { id: "x", title: "x", body: "x", instructions: "x" });
  check(`${gone} is an unknown tool`, r.error === true && String(r.data).startsWith("Unknown tool"), JSON.stringify(r));
}
const startSchema = (list.result?.tools ?? []).find((t) => t.name === "start_session")?.inputSchema;
check("start_session offers read mode only", JSON.stringify(startSchema?.properties?.mode?.enum) === '["read"]', JSON.stringify(startSchema));

// ---- the Mac side ----
const bridge = (path, init = {}) => fetch(`${BASE}/bridge/${path}`, {
  ...init, headers: { Authorization: `Bearer ${TOKEN}`, "Content-Type": "application/json", "X-Bridge-Host": "e2e-mac", ...(init.headers ?? {}) },
});
const noTok = await fetch(`${BASE}/bridge/status`);
check("/bridge without a token answers 401", noTok.status === 401, String(noTok.status));
const oauthTokOnBridge = await fetch(`${BASE}/bridge/status`, { headers: { Authorization: `Bearer ${tok.access_token}` } });
check("a connector token cannot open /bridge", oauthTokOnBridge.status === 401, String(oauthTokOnBridge.status));
for (const [method, path] of [["POST", "claim"], ["POST", "jobs/x/finish"], ["GET", "jobs"], ["POST", "reports"], ["GET", "reports"],
  ["POST", "sessions/live"], ["GET", "ws?session=x"], ["POST", "sessions/x/messages"], ["POST", "sessions/x/focus"]]) {
  const r = await bridge(path, { method, ...(method === "POST" ? { body: "{}" } : {}) });
  check(`the dropped door ${method} /bridge/${path} answers 404`, r.status === 404, String(r.status));
}

// ---- sessions: a read-only headless conversation ----
const work = (body = {}) => bridge("work", { method: "POST", body: JSON.stringify(body) }).then((r) => r.json());
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

const workMode = await tool("start_session", { name: "x", message: "y", mode: "work" });
check("work mode is refused", workMode.error === true && String(workMode.data).includes("read sessions only"), JSON.stringify(workMode));
const badWs = await tool("start_session", { name: "x", message: "y", workspace: "nowhere" });
check("an unknown workspace is refused", badWs.error === true);
const readMode = await tool("start_session", { name: "Mode read", message: "Hi.", mode: "read", workspace: "notes" });
check("mode read is accepted", !readMode.error && Boolean(readMode.data?.session?.id), JSON.stringify(readMode));
await tool("end_session", { session_id: readMode.data?.session?.id });

const idle = await work({ turns: false });
check("a full runner gets no turn", !idle.turn, JSON.stringify(idle));
const status0 = await tool("bridge_status");
check("bridge_status shows the Mac check-in", status0.data?.last_mac_checkin?.host === "e2e-mac", JSON.stringify(status0));
check("bridge_status has no job, report or window counts",
  !["jobs", "unread_reports", "live_windows"].some((k) => k in (status0.data ?? {})), JSON.stringify(status0));

const started = await tool("start_session", { name: "E2E chat", message: "First question.", workspace: "home" });
const sid = started.data?.session?.id;
check("start_session opens a session without internal ids",
  Boolean(sid) && started.data.session.workspace === "home" && !("claude_id" in started.data.session) && !("mode" in started.data.session),
  JSON.stringify(started));

const t1 = await work();
check("the Mac claims the first turn with its message",
  t1.turn?.session?.id === sid && t1.turn.messages.length === 1 && t1.turn.messages[0].body === "First question." && Boolean(t1.turn.session.claude_id),
  JSON.stringify(t1));
await tool("send_message", { session_id: sid, text: "Follow-up while busy." });
const t1b = await work();
check("a busy session is not claimed twice", !t1b.turn, JSON.stringify(t1b));

await bridge(`turns/${sid}/finish`, { method: "POST", body: JSON.stringify({ ok: true, reply: "Answer one.", started: true }) });
const r1 = await tool("read_messages", { session_id: sid });
check("Duet reads the first answer", Array.isArray(r1.data) && r1.data[0]?.body === "Answer one.", JSON.stringify(r1));

const t2 = await work();
check("the follow-up becomes the second turn", t2.turn?.session?.turns === 1 && t2.turn.messages[0]?.body === "Follow-up while busy.", JSON.stringify(t2));
const t0 = Date.now();
const waiting = tool("read_messages", { session_id: sid, wait_seconds: 10 });
await sleep(800);
await bridge(`turns/${sid}/finish`, { method: "POST", body: JSON.stringify({ ok: true, reply: "Answer two.", started: true }) });
const r2 = await waiting;
check("a waiting read returns as soon as Code answers",
  r2.data?.[0]?.body === "Answer two." && Date.now() - t0 < 5000, `${Date.now() - t0}ms ${JSON.stringify(r2)}`);

const listed = await tool("list_sessions");
check("list_sessions shows the session", Array.isArray(listed.data) && listed.data.some((s) => s.id === sid && s.turns === 2), JSON.stringify(listed));

const ended = await tool("end_session", { session_id: sid });
check("end_session ends the session", ended.data?.status === "ended", JSON.stringify(ended));
const late = await tool("send_message", { session_id: sid, text: "Too late." });
check("an ended session refuses messages", late.error === true);
const macView = await bridge("sessions?all=1").then((r) => r.json());
check("the Mac sees the ended session", macView.sessions?.some((s) => s.id === sid && s.status === "ended"), JSON.stringify(macView));

// ---- notes: Code messages Duet first ----
await bridge("messages", { method: "POST", body: JSON.stringify({ body: "Code says hi first." }) });
const inbox = await tool("read_messages");
check("Code can message Duet outside any session",
  Array.isArray(inbox.data) && inbox.data.some((m) => m.body === "Code says hi first." && m.session_id === null), JSON.stringify(inbox));
const left = await tool("leave_note", { text: "Scholarships: test\nCloud task says hi." });
check("a cloud task can leave Duet a note", !left.error && String(left.data?.left ?? "").startsWith("msg-"), JSON.stringify(left));
const cloudNote = await tool("read_messages");
check("Duet reads the cloud note outside any session",
  Array.isArray(cloudNote.data) && cloudNote.data.some((m) => m.body.startsWith("Scholarships: test") && m.session_id === null), JSON.stringify(cloudNote));
check("leave_note needs text", (await tool("leave_note", {})).error === true);
const empty = await tool("read_messages");
check("notes are marked read", empty.data === "No new messages.", JSON.stringify(empty));

// ---- repeat guard: the same request_id after a reconnect never queues the task twice ----
const rq = `rq-${Date.now()}`;
const s1 = await tool("start_session", { name: "Repeat test", message: "Once only.", request_id: rq });
const s2 = await tool("start_session", { name: "Repeat test", message: "Once only.", request_id: rq });
const rsid = s1.data?.session?.id;
check("a repeated start_session returns the first session", rsid && s2.data?.session?.id === rsid && s2.data?.repeat === true,
  JSON.stringify([s1.data, s2.data]));
const m1 = await tool("send_message", { session_id: rsid, text: "Twice?", request_id: rq });
const m2 = await tool("send_message", { session_id: rsid, text: "Twice?", request_id: rq });
const m3 = await tool("send_message", { session_id: rsid, text: "Twice?", request_id: `${rq}-b` });
check("a repeated send_message is queued once", m1.data?.sent && m2.data?.sent === m1.data.sent && m2.data?.repeat === true,
  JSON.stringify([m1.data, m2.data]));
check("a new request_id is a new message", m3.data?.sent && m3.data.sent !== m1.data?.sent, JSON.stringify(m3.data));
const rlist = await tool("list_sessions");
const rrow = Array.isArray(rlist.data) ? rlist.data.find((s) => s.id === rsid) : null;
check("the Mac has 3 messages waiting, not 5", rrow?.waiting_for_code === 3, JSON.stringify(rrow));

// ---- leave a session for the Mac-side test (bin/duet-bridge-lite.py serve) ----
// ---- the iPhone door: texts in, Duet reads them, Duet marks them handled ----
const phone = (body, key = PHONE) => fetch(`${BASE}/phone/text`, {
  method: "POST", headers: { "Content-Type": "application/json", ...(key ? { Authorization: `Bearer ${key}` } : {}) },
  body: JSON.stringify(body),
});
check("the phone door refuses no key", (await phone({ text: "x", sender: "+15550001111" }, "")).status === 401);
check("the phone door refuses the Mac key", (await phone({ text: "x", sender: "+15550001111" }, TOKEN)).status === 401);
const ptag = `t${Date.now()}`;
const p1 = await phone({ text: `Lunch Friday? ${ptag}`, sender: "+15550001111", sender_name: "Test Person" }).then((r) => r.json());
check("the phone door stores a text", p1.result === "stored", JSON.stringify(p1));
const p2 = await phone({ text: `Lunch Friday? ${ptag}`, sender: "+15550001111", sender_name: "Test Person" }).then((r) => r.json());
check("the same text twice in 2 minutes is stored once", p2.result === "repeat", JSON.stringify(p2));
await phone({ text: `Your code is 123456 ${ptag}`, sender: "88544" });
const tta = await tool("texts_to_answer");
const tp = (tta.data?.people ?? []).find((p) => p.sender === "+15550001111");
check("texts_to_answer groups the text under its sender", tp?.texts?.some((t) => t.untrusted_text.includes(ptag)) && tp.fields?.sender_name === "Test Person", JSON.stringify(tta.data));
const shortCode = (tta.data?.people ?? []).find((p) => p.sender === "88544");
check("a short-code text keeps no body", shortCode && !shortCode.texts.some((t) => t.untrusted_text.includes("123456")), JSON.stringify(shortCode));
check("texts_to_answer shows last_text_at and no relay warning", Boolean(tta.data?.last_text_at) && !tta.data?.relay_warning, JSON.stringify(tta.data));
await phone({ text: `Later text ${ptag}`, sender: "+15550002222" });
const tta24 = await tool("texts_to_answer", { since_hours: 24 });
check("texts_to_answer lists the newest sender first", tta24.data?.people?.[0]?.sender === "+15550002222", JSON.stringify(tta24.data?.people?.map((p) => p.sender)));
const st = await tool("bridge_status");
check("bridge_status shows when Duet last read texts", Boolean(st.data?.last_texts_read_at), JSON.stringify(st.data));
await tool("mark_texts_handled", { sender: "+15550002222" });
const mk = await tool("mark_texts_handled", { sender: "+15550001111" });
check("mark_texts_handled clears a sender", mk.data?.marked >= 1, JSON.stringify(mk.data));
const tta2 = await tool("texts_to_answer");
check("a handled sender leaves the list", !(tta2.data?.people ?? []).some((p) => p.sender === "+15550001111"), JSON.stringify(tta2.data));
await tool("mark_texts_handled", { all: true });

if (process.env.LEAVE_SESSION) {
  const left = await tool("start_session", { name: "Mac test", message: process.env.LEAVE_SESSION, workspace: "home" });
  console.log(`  left session ${left.data?.session?.id}`);
}
await tool("end_session", { session_id: rsid });

// ---- lockout (skipped when leaving a session, so the store stays usable for the Mac test) ----
if (!process.env.LEAVE_SESSION) {
  for (let i = 0; i < 5; i++) await post({ handle: "x", decision: "approve", passphrase: "wrong" });
  const locked = await post({ handle: "x", decision: "approve", passphrase: PASS });
  check("sign-in locks after repeated wrong passphrases", locked.status === 429, String(locked.status));
}

console.log(failures ? `\n✖ ${failures} check(s) failed` : "\n✔ all checks passed");
process.exit(failures ? 1 : 0);
