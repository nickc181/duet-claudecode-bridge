// Multi-machine routing end to end: a LOCAL Worker (wrangler dev, never the live URL) and two real runner processes
// (mac/duet-bridge.py serve, runner_id runner-a and runner-b, own state dirs) with mac/tests/e2e/claude-stub.py in place
// of claude, so no model turn runs.
//   wrangler dev --ip 127.0.0.1 --port 18787 [--var MULTI_RUNNER:1] --var WORKSPACES:example,docs ...
//   node test/e2e-multi.mjs on|off <scratch dir>
// Every process it starts is stopped before it exits.
import { createHash, randomBytes } from "node:crypto";
import { spawn } from "node:child_process";
import { mkdirSync, readdirSync, readFileSync, writeFileSync, existsSync } from "node:fs";
import { join, resolve } from "node:path";

const MODE = process.argv[2] ?? "on";
const DIR = resolve(process.argv[3] ?? "/tmp/duet-e2e-multi");
const BASE = process.env.BRIDGE_URL ?? "http://127.0.0.1:18787";
if (!/^http:\/\/127\.0\.0\.1:/.test(BASE)) throw new Error("local Worker only");
const PASS = "dev-only-passphrase", TOKEN = "dev-only-bridge-token", REDIRECT = "http://127.0.0.1:53682/callback";
const MAC = new URL("../../mac/", import.meta.url).pathname;
const sleep = (s) => new Promise((r) => setTimeout(r, s * 1000));
const t0 = Date.now();
const say = (m) => console.log(`[${((Date.now() - t0) / 1000).toFixed(0).padStart(4)}s] ${m}`);
let failures = 0;
const check = (label, ok, detail = "") => {
  console.log(`${ok ? "✔ PASS" : "✖ FAIL"}  ${label}${ok || !detail ? "" : `  -> ${detail}`}`);
  if (!ok) failures++;
};

// ---- sign in as Duet (OAuth + PKCE, as test/e2e.mjs) ----
const b64url = (b) => b.toString("base64url");
const reg = await fetch(`${BASE}/register`, { method: "POST", headers: { "Content-Type": "application/json" },
  body: JSON.stringify({ client_name: "e2e multi", redirect_uris: [REDIRECT], token_endpoint_auth_method: "none",
    grant_types: ["authorization_code"], response_types: ["code"] }) }).then((r) => r.json());
const verifier = b64url(randomBytes(32));
const q = new URLSearchParams({ response_type: "code", client_id: reg.client_id, redirect_uri: REDIRECT, state: "s",
  code_challenge: b64url(createHash("sha256").update(verifier).digest()), code_challenge_method: "S256",
  scope: "mailbox", resource: `${BASE}/mcp` });
const page = await fetch(`${BASE}/authorize?${q}`, { redirect: "manual" });
const handle = ((await page.text()).match(/name="handle" value="([^"]+)"/) ?? [])[1];
const cookie = (page.headers.getSetCookie?.() ?? []).map((c) => c.split(";")[0]).join("; ");
const ok = await fetch(`${BASE}/authorize`, { method: "POST", redirect: "manual",
  headers: { "Content-Type": "application/x-www-form-urlencoded", Cookie: cookie, Origin: BASE },
  body: new URLSearchParams({ handle, decision: "approve", passphrase: PASS }) });
const code = new URL(ok.headers.get("location") ?? "http://x/").searchParams.get("code");
const tok = await fetch(`${BASE}/token`, { method: "POST", headers: { "Content-Type": "application/x-www-form-urlencoded" },
  body: new URLSearchParams({ grant_type: "authorization_code", code, redirect_uri: REDIRECT, client_id: reg.client_id,
    code_verifier: verifier, resource: `${BASE}/mcp` }) }).then((r) => r.json());
if (!tok.access_token) throw new Error("sign-in failed");
let rid = 0;
async function tool(name, args = {}) {
  const r = await fetch(`${BASE}/mcp`, { method: "POST", headers: { Authorization: `Bearer ${tok.access_token}`,
    "Content-Type": "application/json", Accept: "application/json, text/event-stream" },
    body: JSON.stringify({ jsonrpc: "2.0", id: ++rid, method: "tools/call", params: { name, arguments: args } }) }).then((x) => x.json());
  const t = r.result?.content?.[0]?.text ?? "";
  try { return JSON.parse(t); } catch { return t; }
}
const bridge = (path) => fetch(`${BASE}/bridge/${path}`, { headers: { Authorization: `Bearer ${TOKEN}` } }).then((r) => r.json());

// ---- runners ----
mkdirSync(DIR, { recursive: true });
writeFileSync(join(DIR, "token"), TOKEN + "\n");
for (const w of ["example", "docs"]) mkdirSync(join(DIR, "ws", w), { recursive: true });
const procs = {};
function startRunner(id, workspaces) {
  const home = join(DIR, id);
  mkdirSync(home, { recursive: true });
  writeFileSync(join(home, "config.toml"), [
    `url = "${BASE}"`, `token_file = "${join(DIR, "token")}"`, `runner_id = "${id}"`, `state_dir = "${join(home, "state")}"`,
    "poll_secs = 2", "max_parallel = 2", "timeout_secs = 900", "[workspaces]",
    ...workspaces.map((w) => `${w} = "${join(DIR, "ws", w)}"`), ""].join("\n"));
  const p = spawn("python3", [join(MAC, "duet-bridge.py"), "serve"], { stdio: "ignore", env: { ...process.env,
    DUET_BRIDGE_CONFIG: join(home, "config.toml"), DUET_BRIDGE_CLAUDE: join(MAC, "tests/e2e/claude-stub.py"),
    DUET_BRIDGE_PROJECTS: join(home, "projects"), STUB_STATE: join(home, "stub"), STUB_NAME: id,
    DUET_BRIDGE_LOCK_DIR: join(DIR, "locks"), DUET_BRIDGE_APPROVALS_LOG: join(home, "approvals.jsonl"), DUET_BRIDGE_NONCE_STORE: join(home, "nonces.jsonl") } });
  procs[id] = p;
  say(`started runner ${id} (pid ${p.pid})`);
}
// The runner and every stub turn it left running (they run in their own process groups).
function killRunner(id) {
  try { procs[id]?.kill("SIGKILL"); } catch { /* gone */ }
  const stub = join(DIR, id, "stub");
  for (const f of existsSync(stub) ? readdirSync(stub).filter((f) => f.endsWith(".json")) : []) {
    const pid = JSON.parse(readFileSync(join(stub, f), "utf8")).pid;
    if (pid) try { process.kill(pid, "SIGKILL"); } catch { /* gone */ }
  }
  delete procs[id];
  say(`killed runner ${id} and its stub turns`);
}
const cleanup = () => { for (const id of Object.keys(procs)) killRunner(id); };
process.on("exit", cleanup);
process.on("SIGINT", () => process.exit(130));

async function until(what, fn, secs) {
  for (let i = 0; i < secs; i++) {
    const v = await fn();
    if (v) return v;
    await sleep(1);
  }
  say(`timed out waiting for ${what}`);
  return null;
}
// Everything Duet reads in the session until a stub answer arrives (bridge notices may come first; they are consumed).
async function reply(sid, secs = 90) {
  let all = "";
  return until(`a reply in ${sid}`, async () => {
    const m = await tool("read_messages", { session_id: sid, wait_seconds: 20 });
    if (Array.isArray(m)) all += m.map((x) => x.body).join("\n---\n") + "\n";
    return /stub answer from/.test(all) ? all.trim() : null;
  }, secs / 20 + 1);
}
const by = (text) => (String(text).match(/stub answer from (\S+?),/) ?? [])[1];
const conv = (text) => (String(text).match(/conversation (\w+)/) ?? [])[1];
const start = async (name, ws, msg) => (await tool("start_session", { name, workspace: ws, message: msg })).session.id;

try {
  startRunner("runner-a", ["example", "docs"]);
  startRunner("runner-b", ["example"]);
  if (MODE === "off") {
    await sleep(8);
    const st = await bridge("status");
    check("flag off: bridge_status has no runners list", !("runners" in st), JSON.stringify(st));
    const s1 = await start("off-1", "example", "sleep=3 one"), s2 = await start("off-2", "example", "sleep=3 two");
    const r1 = await reply(s1), r2 = await reply(s2);
    check("flag off: both sessions answered (unrouted claims, as before)", Boolean(by(r1) && by(r2)), `${r1} | ${r2}`);
    say(`flag off: answered by ${by(r1)} and ${by(r2)}`);
    const logs = ["runner-a", "runner-b"].map((id) => readFileSync(join(DIR, id, "state", "duet-bridge.log"), "utf8")).join("\n");
    check("flag off: no runner logged routing", !/routes turns between runners/.test(logs));
  } else {
    const live = await until("both runners registered", async () => {
      const st = await bridge("status");
      return (st.runners ?? []).filter((r) => r.live).length === 2 ? st : null;
    }, 30);
    check("both runners registered and live", Boolean(live), JSON.stringify((await bridge("status")).runners));
    check("registry lists each runner's workspaces", JSON.stringify(live?.runners.map((r) => [r.id, r.workspaces]))
      === JSON.stringify([["runner-a", ["docs", "example"]], ["runner-b", ["example"]]]), JSON.stringify(live?.runners));

    // 1. spread: two new sessions, the second while the first runs
    const s1 = await start("spread-1", "example", "sleep=20 one");
    await until("s1 claimed", async () => (await bridge("sessions")).sessions.find((s) => s.id === s1)?.status === "busy", 20);
    const s2 = await start("spread-2", "example", "sleep=20 two");
    const [r1, r2] = await Promise.all([reply(s1), reply(s2)]);
    say(`spread-1 answered by ${by(r1)}, spread-2 by ${by(r2)}`);
    check("new sessions spread: the second went to the other, less busy runner", by(r1) && by(r2) && by(r1) !== by(r2), `${r1} | ${r2}`);

    // 2. workspace: docs only on runner-a; it keeps runner-a busy for the sticky check
    const s3 = await start("docs-hold", "docs", "sleep=60 hold");
    await until("docs claimed", async () => (await bridge("sessions")).sessions.find((s) => s.id === s3)?.status === "busy", 20);

    // 3. sticky: runner-a is now busier, yet runner-a's own session's next turn waits for runner-a
    const onA = by(r1) === "runner-a" ? s1 : s2, firstA = by(r1) === "runner-a" ? r1 : r2;
    await tool("send_message", { session_id: onA, text: "sleep=2 follow-up" });
    const fa = await reply(onA);
    check("sticky: the follow-up ran on the same runner, in the same conversation, as turn 2",
      by(fa) === "runner-a" && conv(fa) === conv(firstA) && /turn 2/.test(fa), `${fa}`);
    const rl = await reply(s3, 120);
    check("docs (only runner-a has the folder) ran on runner-a", by(rl) === "runner-a", rl);

    // 4. a 3-minute check-in gap: runner-b is frozen (SIGSTOP: no polls, no finishes) while its stub turn keeps running
    //    and writes its answer. The Worker marks it down but must not fail the turn; when runner-b wakes, the answer lands.
    const gap = await start("gap-on-b", "example", "sleep=20 gap");
    const gb = await until("gap claimed", async () => (await bridge("sessions")).sessions.find((s) => s.id === gap)?.status === "busy", 20);
    await sleep(4);  // both runners polled since the claim: only the owner reports a busy slot
    const gapOwner = (await bridge("status")).runners.find((r) => r.slots.busy > 0)?.id;
    check("the gap session was claimed", Boolean(gb));
    procs[gapOwner].kill("SIGSTOP");
    say(`froze ${gapOwner} (SIGSTOP) for the 3-minute gap...`);
    await until(`${gapOwner} down`, async () => (await bridge("status")).runners.find((r) => r.id === gapOwner)?.down, 240);
    const gm = await tool("read_messages", { session_id: gap });
    check("gap: Duet is told the runner went silent, not that the turn failed",
      JSON.stringify(gm).includes(`Runner ${gapOwner} went silent`) && !JSON.stringify(gm).includes("could not finish"), JSON.stringify(gm));
    procs[gapOwner].kill("SIGCONT");
    say(`woke ${gapOwner} (SIGCONT)`);
    const ga = await reply(gap, 90);
    check("gap: the in-flight answer still arrived after the runner came back", by(ga) === gapOwner && /turn 1/.test(ga), ga);
    await bridge("reports");

    // 5. failover: runner-b holds a session with history (spread) and a running turn, then dies for real
    const onB = onA === s1 ? s2 : s1;
    await start("hold-a", "docs", "sleep=150 hold");       // runner-a busy, so the next new session goes to runner-b
    await sleep(5);
    const s4 = await start("long-on-b", "example", "sleep=600 long");
    const b4 = await until("s4 claimed", async () => {
      const s = (await bridge("sessions")).sessions.find((x) => x.id === s4);
      return s?.status === "busy" ? s : null;
    }, 20);
    await sleep(4);
    const s4Owner = (await bridge("status")).runners.find((r) => r.id === "runner-b")?.slots.busy ? "runner-b" : "runner-a";
    check("the long session went to the idle runner runner-b", Boolean(b4) && s4Owner === "runner-b", s4Owner);
    killRunner("runner-b");
    say("waiting for the Worker to declare runner-b down (180 s)...");
    const down = await until("runner-b down", async () => {
      const st = await bridge("status");
      return st.runners.find((r) => r.id === "runner-b")?.down ? st : null;
    }, 240);
    check("runner-b is marked down", Boolean(down));
    const reports = (await bridge("reports")).reports.filter((r) => r.title === "Runner runner-b is offline");
    const rep = reports.at(-1);
    check("the offline report lists what happened", Boolean(rep) && rep.body.includes(`${s4}`) && rep.body.includes(onB), JSON.stringify(reports));
    say(`report:\n${rep?.body}`);
    const m4 = await tool("read_messages", { session_id: s4 });
    check("the running turn is not failed; Duet is told it waits", JSON.stringify(m4).includes("Runner runner-b went silent")
      && !JSON.stringify(m4).includes("could not finish"), JSON.stringify(m4));
    const mB = await tool("read_messages", { session_id: onB });
    check("runner-b's session with history is orphaned, with a message", JSON.stringify(mB).includes("runner runner-b is offline"), JSON.stringify(mB));
    await tool("send_message", { session_id: onB, text: "sleep=2 still there?" });
    await sleep(15);
    const waiting = (await bridge("sessions")).sessions.find((s) => s.id === onB);
    check("the orphaned session's new message waits (not moved to runner-a)", waiting?.waiting_for_code === 1 && waiting.status === "open", JSON.stringify(waiting));

    // 6. runner-b comes back: its lost turn is settled as lost (its process died), its orphan continues there
    startRunner("runner-b", ["example"]);
    let r4all = "";
    await until("the lost turn's notice", async () => {
      const m = await tool("read_messages", { session_id: s4, wait_seconds: 20 });
      if (Array.isArray(m)) r4all += m.map((x) => x.body).join("\n---\n") + "\n";
      return /Runner runner-b is back; this is the answer/.test(r4all);
    }, 4);
    check("the dead turn is reported once runner-b is back (restart recovery), as its own turn",
      /Runner runner-b is back; this is the answer[\s\S]*could not finish this turn/.test(r4all), r4all);
    const rb = await reply(onB, 60);
    check("runner-b back: the orphaned session continued on runner-b, same conversation", by(rb) === "runner-b" && /turn 2/.test(rb)
      && conv(rb) === conv(onB === s1 ? r1 : r2), rb);
    check("Duet was told it is back", /Runner runner-b is back/.test(rb), rb);
    check("a 'back' report", (await bridge("reports")).reports.some((r) => r.title === "Runner runner-b is back"));
  }
} finally {
  cleanup();
}
say(failures ? `${failures} FAILED` : "all passed");
process.exit(failures ? 1 : 0);
