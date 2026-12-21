// Per-runner tokens (RUNNER_TOKENS): a runner's id comes from its token, never from the body or header.
// Drives the real handleBridge (src/bridge.ts) over the real Mailbox (test/do-harness.mjs).
// Run: node --test test/runner-tokens.test.mjs
import { test } from "node:test";
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { makeBox, quiet } from "./do-harness.mjs";
import { runnerForToken } from "../src/routing.ts";

quiet();
// Workers has crypto.subtle.timingSafeEqual; Node does not.
crypto.subtle.timingSafeEqual ??= (a, b) => Buffer.from(a).equals(Buffer.from(b));
const { handleBridge } = await import("../src/bridge.ts");

const sha = (t) => createHash("sha256").update(t).digest("hex");
const TOKENS = JSON.stringify({ "runner-a": sha("token-a"), "runner-b": sha("token-b").toUpperCase() });

async function setup(extra = {}) {
  const { box } = await makeBox({ MULTI_RUNNER: "1" });
  const env = { BRIDGE_TOKEN: "shared", MULTI_RUNNER: "1", ...extra,
    MAILBOX: { idFromName: () => "main", get: () => new Proxy(box, { get: (t, k) => (typeof t[k] === "function" ? async (...a) => t[k](...a) : t[k]) }) } };
  const post = (token, path, body, headers = {}) => handleBridge(new Request(`https://w/bridge/${path}`, {
    method: "POST", body: JSON.stringify(body),
    headers: { Authorization: `Bearer ${token}`, "Content-Type": "application/json", ...headers } }), env);
  return { box, post };
}
const work = (id) => ({ turns: true, jobs: true, work_turns: true, slots: { busy: 0, max: 2, work_busy: 0, work_max: 1 },
  runner: { id, workspaces: ["example"] } });

test("runnerForToken: hash lookup, case-insensitive hex, junk is null", async () => {
  assert.equal(await runnerForToken("token-a", TOKENS), "runner-a");
  assert.equal(await runnerForToken("token-b", TOKENS), "runner-b");
  assert.equal(await runnerForToken("nope", TOKENS), null);
  assert.equal(await runnerForToken("token-a", undefined), null);
  assert.equal(await runnerForToken("token-a", "{not json"), null);
});

test("with RUNNER_TOKENS the token decides the id; body and header cannot claim another", async () => {
  const { box, post } = await setup({ RUNNER_TOKENS: TOKENS });
  const r = await post("token-a", "work", work("runner-b"), { "X-Bridge-Runner": "runner-b" });
  assert.equal(r.status, 200);
  assert.deepEqual(box.status().runners.map((x) => x.id), ["runner-a"]);
  await post("shared", "work", work("runner-b"));  // the shared token still works, as runner "default"
  assert.deepEqual(box.status().runners.map((x) => x.id), ["default", "runner-a"]);
  assert.equal((await post("bad", "work", work("x"))).status, 401);
});

test("a finish names its runner by token: another runner's token cannot finish the turn", async () => {
  const { box, post } = await setup({ RUNNER_TOKENS: TOKENS });
  const s = box.startHeadless("s", "example", "read", "hi").session;
  const got = await (await post("token-a", "work", work("runner-a"))).json();
  assert.equal(got.turn.session.id, s.id);
  await post("token-b", `turns/${s.id}/finish`, { ok: true, reply: "spoofed", started: true, turn_id: got.turn.turn_id },
    { "X-Bridge-Runner": "runner-a" });
  assert.equal(box.getSession(s.id).status, "busy");
  await post("token-a", `turns/${s.id}/finish`, { ok: true, reply: "real", started: true, turn_id: got.turn.turn_id });
  assert.equal(box.getSession(s.id).status, "open");
});

test("without RUNNER_TOKENS: today's shared token, id from the body", async () => {
  const { box, post } = await setup();
  assert.equal((await post("token-a", "work", work("runner-a"))).status, 401);
  await post("shared", "work", work("runner-b"));
  assert.deepEqual(box.status().runners.map((x) => x.id), ["runner-b"]);
});
