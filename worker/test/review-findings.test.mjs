// Review of feat/multi-machine: failing tests that show bugs. node --test test/review-findings.test.mjs
import { test, mock, beforeEach, afterEach } from "node:test";
import assert from "node:assert/strict";
import { makeBox, quiet } from "./do-harness.mjs";
import { DOWN_MS, STEAL_MS } from "../src/routing.ts";

quiet();
const T0 = Date.parse("2026-12-21T12:00:00Z");
beforeEach(() => mock.timers.enable({ apis: ["Date"], now: T0 }));
afterEach(() => mock.timers.reset());
const tick = (ms) => mock.timers.tick(ms);
const body = (id, { busy = 0, max = 3, turns } = {}) => ({
  turns: turns ?? busy < max, jobs: turns ?? busy < max, work_turns: busy < max,
  slots: { busy, max, work_busy: 0, work_max: 2, sessions: [] },
  runner: { id, host: `${id}.local`, sha: "abc", free_pct: 50, min_free_pct: 15, workspaces: ["example"] },
});
const on = () => makeBox({ MULTI_RUNNER: "1" });
const start = (box, name = "s") => box.startHeadless(name, "example", "read", "hi " + name).session;
const work = (box, id, o) => box.workRouted(id, `${id}.local`, body(id, o));

test("BUG 1: a 3-min Worker/network outage fails a turn its runner is still running, then drops the real reply", async () => {
  const { box } = await on();
  const s = start(box);
  work(box, "runner-a"); work(box, "runner-b");               // both registered; runner-a holds s
  box.finishTurnRouted("runner-a", s.id, true, "first", true);
  box.sendToCode(s.id, "second question");
  assert.equal(work(box, "runner-a").turn.session.id, s.id); // turn 2 running on runner-a
  tick(DOWN_MS + 1);                                        // nobody reached the Worker for 3 min
  work(box, "runner-b");                                      // first poll after: sweeps runner-a down, fails its turn
  work(box, "runner-a");                                      // runner-a polls 1 s later; its turn never stopped
  box.finishTurnRouted("runner-a", s.id, true, "THE REAL ANSWER", true);
  const said = box.readForDuet(s.id, true, 50, undefined, false).map((m) => m.body).join("\n");
  assert.match(said, /THE REAL ANSWER/, "the turn finished fine on runner-a, but its reply was dropped");
});

test("BUG 1b: after a false 'down', the old turn's late finish answers the NEXT turn and the next reply is lost", async () => {
  const { box } = await on();
  const s = start(box);
  work(box, "runner-a");
  box.finishTurnRouted("runner-a", s.id, true, "first", true);
  box.sendToCode(s.id, "q2");
  work(box, "runner-a");                                      // q2 running on runner-a
  tick(DOWN_MS + 1);
  work(box, "runner-b");                                      // runner-a declared down, q2 'failed'
  box.sendToCode(s.id, "q3");
  assert.equal(work(box, "runner-a").turn.messages[0].body, "q3"); // runner-a back, claims q3 (runner parks it: same session)
  box.finishTurnRouted("runner-a", s.id, true, "answer to q2", true);  // old turn ends: accepted as q3's answer
  box.finishTurnRouted("runner-a", s.id, true, "answer to q3", true);  // q3 runs after, its reply dropped
  const said = box.readForDuet(s.id, true, 50, undefined, false).map((m) => m.body).join("\n");
  assert.match(said, /answer to q3/);
});

test("BUG 2: a kill-switched runner (OFF file) checks in with turns:true and starves the other runner for 45 s", async () => {
  const { box } = await on();
  // mac/duet-bridge.py OFF branch posts work_body(...) unchanged: turns = busy < width = true when idle
  box.checkinRouted("mac-1-off", "x", body("mac-1-off"));
  start(box);
  assert.ok(work(box, "runner-b", { busy: 1 }).turn, "mac-1-off will never claim, yet runner-b must wait STEAL_MS");
});

test("BUG 3: 50 queued messages for sessions bound elsewhere hide every other pending session (LIMIT 50 rows, not sessions)", async () => {
  const { box } = await on();
  const held = start(box, "held");
  work(box, "runner-b");
  box.finishTurnRouted("runner-b", held.id, true, "ok", true);
  for (let i = 0; i < 50; i++) { tick(1); box.sendToCode(held.id, `follow-up ${i}`); }
  work(box, "runner-b", { busy: 3 });                         // runner-b full: it holds 'held', cannot take it now
  tick(1);
  const fresh = start(box, "fresh");
  tick(10 * STEAL_MS);
  const got = work(box, "runner-a");
  assert.equal(got.turn?.session.id, fresh.id, "an idle runner-a never sees the new session");
});
