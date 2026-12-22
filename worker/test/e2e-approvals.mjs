// End-to-end check of signed approvals against `wrangler dev` (local storage only).
// Two runs, each against a fresh `npm run dev` with WORKSPACES=default,... in .dev.vars:
//   signing on:  npm run approval:testkey, start dev, then
//                APPROVAL_PUBKEY=<printed public key> node test/e2e-approvals.mjs
//                (also saves one minted token to ../test-artifacts/worker_minted_token.json for the Mac's verifier)
//   signing off: npm run approval:testkey -- --remove, restart dev, then APPROVALS=off node test/e2e-approvals.mjs
import { createHash, randomBytes, webcrypto } from "node:crypto";
import { mkdirSync, writeFileSync } from "node:fs";

process.env.NODE_TLS_REJECT_UNAUTHORIZED = "0";
const BASE = process.env.BRIDGE_URL ?? "https://localhost:8787";
const PASS = process.env.BRIDGE_PASS ?? "dev-only-passphrase";
const TOKEN = process.env.BRIDGE_TOKEN ?? "dev-only-bridge-token";
const ON = process.env.APPROVALS !== "off";
const PUBKEY = process.env.APPROVAL_PUBKEY ?? "";
const REDIRECT = "http://127.0.0.1:53682/callback";
let failures = 0;
const check = (label, ok, detail = "") => {
  console.log(`${ok ? "✔ PASS" : "✖ FAIL"}  ${label}${ok || !detail ? "" : `  -> ${detail}`}`);
  if (!ok) failures++;
};
if (ON && !PUBKEY) { console.error("APPROVAL_PUBKEY is required when signing is on"); process.exit(2); }

// ---- sign in as Claude (PKCE) ----
const reg = await fetch(`${BASE}/register`, {
  method: "POST", headers: { "Content-Type": "application/json" },
  body: JSON.stringify({ client_name: "e2e approvals", redirect_uris: [REDIRECT], token_endpoint_auth_method: "none",
    grant_types: ["authorization_code"], response_types: ["code"] }),
}).then((r) => r.json());
const verifier = randomBytes(32).toString("base64url");
const challenge = createHash("sha256").update(verifier).digest("base64url");
const q = new URLSearchParams({ response_type: "code", client_id: reg.client_id, redirect_uri: REDIRECT, code_challenge: challenge,
  code_challenge_method: "S256", state: "s", scope: "mailbox", resource: `${BASE}/mcp` });
const page = await fetch(`${BASE}/authorize?${q}`, { redirect: "manual" });
const handle = ((await page.text()).match(/name="handle" value="([^"]+)"/) ?? [])[1];
const cookie = (page.headers.getSetCookie?.() ?? []).map((c) => c.split(";")[0]).join("; ");
const signin = await fetch(`${BASE}/authorize`, { method: "POST", redirect: "manual",
  headers: { "Content-Type": "application/x-www-form-urlencoded", Cookie: cookie, Origin: BASE },
  body: new URLSearchParams({ handle, decision: "approve", passphrase: PASS }) });
const code = new URL(signin.headers.get("location")).searchParams.get("code");
const tok = await fetch(`${BASE}/token`, { method: "POST", headers: { "Content-Type": "application/x-www-form-urlencoded" },
  body: new URLSearchParams({ grant_type: "authorization_code", code, redirect_uri: REDIRECT, client_id: reg.client_id,
    code_verifier: verifier, resource: `${BASE}/mcp` }) }).then((r) => r.json());
check("signed in", Boolean(tok.access_token));

let rpcId = 0;
// Returns the parsed result plus the raw text Duet would see, to prove the token never reaches it.
const tool = async (name, args = {}) => {
  const r = await fetch(`${BASE}/mcp`, { method: "POST",
    headers: { Authorization: `Bearer ${tok.access_token}`, "Content-Type": "application/json", Accept: "application/json" },
    body: JSON.stringify({ jsonrpc: "2.0", id: ++rpcId, method: "tools/call", params: { name, arguments: args } }) }).then((x) => x.json());
  const raw = r.result?.content?.[0]?.text ?? "";
  let data; try { data = JSON.parse(raw); } catch { data = raw; }
  return { error: r.result?.isError === true, data, raw };
};
const mac = (method, path, body) => fetch(`${BASE}/bridge/${path}`, { method,
  headers: { Authorization: `Bearer ${TOKEN}`, "Content-Type": "application/json", "X-Bridge-Host": "e2e-mac" },
  body: body ? JSON.stringify(body) : undefined }).then((r) => r.json());
const claim = () => mac("POST", "work", { turns: true, jobs: false });
const finish = (sid) => mac("POST", `turns/${sid}/finish`, { ok: true, reply: "done", started: true });
const sessionCount = async () => (await mac("GET", "sessions?all=1")).sessions.length;
const waiting = async (sid) => (await tool("list_sessions")).data.find((s) => s.id === sid)?.waiting_for_code;

const OLD_SHAPE = ["id", "session_id", "dir", "body", "created_at", "taken_at", "read_at"];
const QUOTE = "Yes — push feat/x and open the PR. 👍\n";
const APPROVAL = {
  source_message_id: "cmsg_E2eTest0123456789", action: "push branch feat/x and open a PR",
  quote: QUOTE, scope: ["Bash(git push -u origin feat/x)", "Bash(gh pr create)"], channel: "#General",
};
const decode = (t) => JSON.parse(Buffer.from(t.split(".")[0], "base64url").toString("utf8"));

async function verifies(token) {
  const [body, sig] = token.split(".");
  const key = await webcrypto.subtle.importKey("raw", Buffer.from(PUBKEY, "base64url"), { name: "Ed25519" }, false, ["verify"]);
  return webcrypto.subtle.verify({ name: "Ed25519" }, key, Buffer.from(sig, "base64url"), new TextEncoder().encode(`duet-approval-v1.${body}`));
}

// ---- unchanged without an approval (both runs) ----
const plain = await tool("start_session", { name: "e2e plain", message: "no approval here" });
const psid = plain.data?.session?.id;
check("start_session without approval works and says nothing about approvals", Boolean(psid) && !("approval" in plain.data), plain.raw);
const pt = await claim();
const pm = pt.turn?.messages?.[0];
check("a claimed message without approval keeps exactly its old fields",
  pt.turn?.session?.id === psid && JSON.stringify(Object.keys(pm ?? {})) === JSON.stringify(OLD_SHAPE), JSON.stringify(pt));
await finish(psid);
const ps = await tool("send_message", { session_id: psid, text: "still plain" });
check("send_message without approval works and says nothing about approvals", Boolean(ps.data?.sent) && !("approval" in ps.data), ps.raw);
const pt2 = await claim();
check("its claim has the old shape too", JSON.stringify(Object.keys(pt2.turn?.messages?.[0] ?? {})) === JSON.stringify(OLD_SHAPE), JSON.stringify(pt2));
await finish(psid);
const pn = await tool("send_message", { session_id: psid, text: "approval null", approval: null });
check("approval: null is treated as no approval", Boolean(pn.data?.sent) && !pn.error, pn.raw);
await claim(); await finish(psid);

if (!ON) {
  // ---- signing not configured: refused, nothing queued ----
  const before = await sessionCount();
  const r1 = await tool("start_session", { name: "e2e refused", message: "x", approval: APPROVAL });
  check("start_session with approval is refused when signing is not configured", r1.error && /not configured/.test(r1.raw), r1.raw);
  check("... and no session was created", (await sessionCount()) === before);
  const r2 = await tool("send_message", { session_id: psid, text: "x", approval: APPROVAL });
  check("send_message with approval is refused when signing is not configured", r2.error && /not configured/.test(r2.raw), r2.raw);
  check("... and nothing was queued", (await waiting(psid)) === 0);
} else {
  // ---- start_session with an approval ----
  const s = await tool("start_session", { name: "e2e signed", message: "Push it, the user approved.", workspace: "example", approval: APPROVAL });
  const sid = s.data?.session?.id;
  check("start_session with approval returns {kid, nonce, exp} only",
    sid && JSON.stringify(Object.keys(s.data.approval ?? {})) === '["kid","nonce","exp"]' && s.data.approval.kid === "test-throwaway", s.raw);
  const t = await claim();
  const m = t.turn?.messages?.[0] ?? {};
  check("the claimed first message carries approval_token and approval_quote",
    typeof m.approval_token === "string" && m.approval_quote === QUOTE, JSON.stringify(t));
  check("the message body is unchanged and holds no token", m.body === "Push it, the user approved." && !m.body.includes(m.approval_token ?? "\u0000"));
  check("Duet's start_session answer never contains the token", !s.raw.includes(m.approval_token ?? "\u0000") && !s.raw.includes("approval_token"));
  check("the token verifies with node WebCrypto and the test public key", await verifies(m.approval_token ?? "x.x"));
  const p = decode(m.approval_token);
  check("payload: ids, workspace and fields as minted",
    p.v === 1 && p.kid === "test-throwaway" && p.ws === "example" && p.sid === sid && p.mid === m.id
      && p.src === APPROVAL.source_message_id && p.ch === "general" /* "#General" normalized */ && p.act === APPROVAL.action
      && JSON.stringify(p.scope) === JSON.stringify(APPROVAL.scope), JSON.stringify(p));
  check("payload: qh is sha256 of the verbatim quote; exp-iat = 1800; nonce matches Duet's summary",
    p.qh === createHash("sha256").update(QUOTE, "utf8").digest("hex") && p.exp - p.iat === 1800
      && p.nonce === s.data.approval.nonce && p.exp === s.data.approval.exp, JSON.stringify(p));
  await finish(sid);

  // Save one token for the Mac session's pure-Python verifier.
  mkdirSync(new URL("../../test-artifacts/", import.meta.url), { recursive: true });
  writeFileSync(new URL("../../test-artifacts/worker_minted_token.json", import.meta.url), JSON.stringify({
    note: "Minted by the Worker under `wrangler dev` with the THROWAWAY key test-throwaway. Token spec v1. Expires 30 min after iat; verify the signature with exp checking off.",
    public_key_b64url: PUBKEY, kid: "test-throwaway", token: m.approval_token, approval_quote: m.approval_quote,
    expected_payload: p, message: { id: m.id, session_id: sid, body: m.body }, minted_at: new Date(p.iat * 1000).toISOString(),
  }, null, 2) + "\n");
  console.log("  saved test-artifacts/worker_minted_token.json");

  // ---- send_message with an approval, and its repeat ----
  const rq = `rq-${Date.now()}`;
  const s1 = await tool("send_message", { session_id: sid, text: "Second ask.", request_id: rq, approval: { ...APPROVAL, scope: undefined, channel: undefined } });
  const s2 = await tool("send_message", { session_id: sid, text: "Second ask.", request_id: rq, approval: { ...APPROVAL, scope: undefined, channel: undefined } });
  check("send_message with approval returns {kid, nonce, exp}", s1.data?.approval?.kid === "test-throwaway" && !s1.raw.includes("approval_token"), s1.raw);
  check("a repeat returns the first message and its approval summary", s2.data?.sent === s1.data?.sent && s2.data?.repeat === true
    && s2.data?.approval?.nonce === s1.data?.approval?.nonce, JSON.stringify([s1.data, s2.data]));
  const t2 = await claim();
  const m2 = t2.turn?.messages ?? [];
  const p2 = m2[0]?.approval_token ? decode(m2[0].approval_token) : {};
  check("one message was queued, with its own token naming it", m2.length === 1 && p2.mid === s1.data?.sent && p2.sid === sid
    && p2.ch === null && JSON.stringify(p2.scope) === "[]" && await verifies(m2[0].approval_token), JSON.stringify(t2));
  await finish(sid);

  // ---- every refusal queues nothing ----
  const before = await sessionCount();
  const bad = [
    ["a '*' in scope", { ...APPROVAL, scope: ["Bash(git push *)"] }, /'\*'/],
    ["a bad source_message_id", { ...APPROVAL, source_message_id: "msg_0123456789" }, /source_message_id/],
    ["a missing quote", { ...APPROVAL, quote: undefined }, /quote/],
    ["a quote over 4000 characters", { ...APPROVAL, quote: "x".repeat(4001) }, /quote is longer/],
    ["an action over 500 characters", { ...APPROVAL, action: "x".repeat(501) }, /action is longer/],
    ["11 scope rules", { ...APPROVAL, scope: Array(11).fill("Bash(ls)") }, /more than 10/],
    ["an unknown field", { ...APPROVAL, extra: 1 }, /unknown field/],
    ["a bare tool name in scope", { ...APPROVAL, scope: ["Bash"] }, /Tool\(argument\)/],
    ["an empty argument in scope", { ...APPROVAL, scope: ["Edit()"] }, /Tool\(argument\)/],
    ["a channel over 100 characters", { ...APPROVAL, channel: "c".repeat(101) }, /channel is longer than 100/],
  ];
  for (const [label, approval, re] of bad) {
    const r = await tool("send_message", { session_id: sid, text: "x", approval });
    check(`send_message refuses ${label}`, r.error && re.test(r.raw), r.raw);
  }
  const rs = await tool("start_session", { name: "e2e bad", message: "x", approval: { ...APPROVAL, scope: ["*"] } });
  check("start_session refuses a bad approval", rs.error && /'\*'/.test(rs.raw), rs.raw);
  check("no refused call queued a message or made a session", (await waiting(sid)) === 0 && (await sessionCount()) === before);

  // ---- a live window gets the token on its frame ----
  const live = await mac("POST", "sessions/live", { name: "e2e window", workspace: "/tmp", focus: "" });
  const lid = live.session?.id;
  const frames = [];
  const ws = new WebSocket(`${BASE.replace(/^http/, "ws")}/bridge/ws?session=${lid}`, { headers: { Authorization: `Bearer ${TOKEN}` } });
  await new Promise((resolve) => { ws.onopen = resolve; ws.onerror = resolve; });
  ws.onmessage = (ev) => { const f = JSON.parse(String(ev.data)); frames.push(f); ws.send(JSON.stringify({ type: "ack", id: f.id })); };
  const pw = await tool("send_message", { session_id: lid, text: "plain to window" });
  const lw = await tool("send_message", { session_id: lid, text: "signed to window", approval: APPROVAL });
  // By id: a frame can come twice (it is sent again until its ack is in), and other frames can come between.
  const frame = (sent) => frames.find((f) => f.id === sent.data?.sent);
  for (let i = 0; i < 200 && !(frame(pw) && frame(lw)); i++) await new Promise((r) => setTimeout(r, 50));
  const f1 = frame(pw), f2 = frame(lw);
  check("a live window's plain frame keeps its old fields", JSON.stringify(Object.keys(f1 ?? {})) === '["type","id","body","created_at"]', JSON.stringify(f1));
  check("a live window's signed frame carries approval_token and approval_quote",
    f2?.approval_quote === QUOTE && await verifies(f2?.approval_token ?? "x.x")
      && decode(f2.approval_token).sid === lid, JSON.stringify(f2));
  ws.close(1000, "window closed");

  // A window whose workspace is longer than the Mac accepts (100) cannot carry a signed approval.
  const wide = await mac("POST", "sessions/live", { name: "e2e wide", workspace: "/w/" + "x".repeat(150), focus: "" });
  const wr = await tool("send_message", { session_id: wide.session?.id, text: "x", approval: APPROVAL });
  check("a workspace over 100 characters is refused at mint time", wr.error && /workspace is longer than 100/.test(wr.raw), wr.raw);
  check("... and nothing was queued for it", (await waiting(wide.session?.id)) === 0);
  // A window registered without a workspace cannot carry one either: the Mac rejects an empty ws.
  const bare = await mac("POST", "sessions/live", { name: "e2e no workspace", workspace: "", focus: "" });
  const br = await tool("send_message", { session_id: bare.session?.id, text: "x", approval: APPROVAL });
  check("an empty workspace is refused at mint time", br.error && /has no workspace/.test(br.raw), br.raw);
  check("... and nothing was queued for it", (await waiting(bare.session?.id)) === 0);
}

console.log(failures ? `\n✖ ${failures} check(s) failed` : "\n✔ all checks passed");
process.exit(failures ? 1 : 0);
