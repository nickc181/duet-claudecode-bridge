// Flag-off parity: with MULTI_RUNNER unset, the Mailbox answers a scripted day of bridge calls exactly as the
// Mailbox before multi-machine routing did (src/*.ts at PARITY_BASE, read with git show). Same clock, same ids.
// Run: node --test test/routing-parity.test.mjs
import { test, mock } from "node:test";
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdtempSync, mkdirSync, readdirSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { pathToFileURL } from "node:url";
import { makeBox, quiet } from "./do-harness.mjs";

quiet();
const BASE = process.env.PARITY_BASE ?? "0a305ec";
const here = new URL("..", import.meta.url).pathname;

function baseCopy() {
  const dir = mkdtempSync(join(tmpdir(), "mailbox-base-"));
  mkdirSync(join(dir, "src"));
  for (const f of readdirSync(join(here, "src")).filter((f) => f.endsWith(".ts"))) {
    try {
      writeFileSync(join(dir, "src", f), execFileSync("git", ["-C", here, "show", `${BASE}:worker/src/${f}`]));
    } catch { /* a file new since the base (routing.ts) */ }
  }
  return pathToFileURL(join(dir, "src", "mailbox.ts")).href;
}

// Deterministic randomness and time for one run.
function freeze() {
  let n = 0;
  mock.method(crypto, "getRandomValues", (a) => { a.fill(++n % 256); return a; });
  mock.method(crypto, "randomUUID", () => `00000000-0000-4000-8000-${String(++n).padStart(12, "0")}`);
  mock.timers.enable({ apis: ["Date"], now: Date.parse("2026-12-21T12:00:00Z") });
}
function thaw() { mock.restoreAll(); mock.timers.reset(); }

// A day of calls in the order bridge.ts makes them with the flag off.
function script(box) {
  const out = [];
  const t = (ms) => mock.timers.tick(ms);
  const poll = (body) => {  // POST work, unrouted
    box.poll("mac-1", body.slots);
    const command = box.claimCommand();
    if (command) return { command };
    const turn = body.turns === false ? null : box.claimTurn(body.work_turns !== false);
    if (turn) return { turn };
    const job = body.jobs === false ? null : box.claimJob();
    return job ? { job } : {};
  };
  const slots = { busy: 0, max: 3, work_busy: 0, work_max: 2, sessions: [] };
  const s1 = box.startHeadless("one", "example", "work", "first", "rid-1"); out.push(s1);
  t(1000);
  const s2 = box.startHeadless("two", "docs", "read", "second"); out.push(s2);
  out.push(box.startHeadless("one", "example", "work", "first", "rid-1"));  // a repeat
  out.push(box.addJob("job", "do it", "example"));
  t(1000);
  out.push(poll({ turns: true, jobs: true, work_turns: false, slots }));
  out.push(poll({ turns: true, jobs: true, slots }));
  out.push(poll({ turns: true, jobs: true, slots }));
  out.push(poll({ turns: true, jobs: true, slots }));
  out.push(box.addCommand("open_on_mac", s1.session.id));
  out.push(poll({ turns: true, jobs: true, slots }));
  t(30_000);
  out.push(box.finishTurn(s1.session.id, true, "answer one", true));
  out.push(box.finishTurn(s2.session.id, false, "no", false));
  out.push(box.finishTurn(s2.session.id, false, "repeat", false));
  out.push(box.sendToCode(s1.session.id, "more"));
  out.push(poll({ turns: false, jobs: true, slots }));
  out.push(poll({ turns: true, jobs: true, slots }));
  t(3 * 60 * 60 * 1000);  // past the 2-hour stale limit
  out.push(poll({ turns: true, jobs: true, slots }));
  out.push(box.readForDuet(null, true, 50));
  out.push(box.addReport("r", "b", "me"), box.readReports(true, 10, true));
  out.push(box.endSession(s2.session.id));
  out.push(box.listSessions(true, 50), box.listJobs("all", 50));
  out.push(box.status());
  return out;
}

test(`flag off answers exactly as ${BASE} did`, async () => {
  const { Mailbox: Old } = await import(baseCopy());
  const runs = [];
  for (const make of [
    async () => (await makeBox({})).box,
    async () => (await makeBox({ MULTI_RUNNER: "0", MULTI_RUNNER_HOME: "mac-1" })).box,
    async () => {
      const { box } = await makeBox({});
      return new Old(box.ctx, {});
    },
  ]) {
    freeze();
    try {
      const box = await make();
      const out = script(box);
      out.push(await box.exportAll());
      runs.push(JSON.stringify(out));
    } finally { thaw(); }
  }
  assert.equal(runs[0], runs[2], "unset MULTI_RUNNER");
  assert.equal(runs[1], runs[2], "MULTI_RUNNER=0");
});
