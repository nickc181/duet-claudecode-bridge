// Multi-machine routing: the pure choice (src/routing.ts) and the real Mailbox driven through test/do-harness.mjs.
// Run: node --test test/routing.test.mjs
import { test, mock, beforeEach, afterEach } from "node:test";
import assert from "node:assert/strict";
import { makeBox, quiet } from "./do-harness.mjs";
import { DOWN_MS, LIVE_MS, STEAL_MS, infoFrom, mayTake, multiOn, runnerId } from "../src/routing.ts";

quiet();
const T0 = Date.parse("2026-12-21T12:00:00Z");
beforeEach(() => mock.timers.enable({ apis: ["Date"], now: T0 }));
afterEach(() => mock.timers.reset());
const tick = (ms) => mock.timers.tick(ms);

// A POST work body as the runner sends it.
const body = (id, { busy = 0, max = 3, work_busy = 0, work_max = 2, free = 50, ws = ["example", "docs"], turns, work_turns } = {}) => ({
  turns: turns ?? busy < max, jobs: turns ?? busy < max, work_turns: work_turns ?? (busy < max && work_busy < work_max),
  slots: { busy, max, work_busy, work_max, sessions: [] },
  runner: { id, host: `${id}.local`, sha: "abc1234", free_pct: free, min_free_pct: 15, workspaces: ws },
});
const info = (id, o) => infoFrom(id, `${id}.local`, body(id, o));
const pend = (o = {}) => ({ workspace: "example", mode: "read", turns: 0, pending_since: T0, ...o });

// ---- pure ----

test("multiOn and runnerId", () => {
  for (const v of ["1", "true", "on", "YES"]) assert.equal(multiOn(v), true);
  for (const v of [undefined, "", "0", "false", "off"]) assert.equal(multiOn(v), false);
  assert.equal(runnerId(undefined, null), "default");
  assert.equal(runnerId("", "runner-b"), "runner-b");
  assert.equal(runnerId("mac 1 a; DROP", "x"), "mac1aDROP");
});

test("infoFrom: an older runner with no runner block serves every workspace", () => {
  const i = infoFrom("default", "mac", { turns: true });
  assert.equal(i.workspaces, null);
  assert.deepEqual([i.busy, i.max], [0, 1]);
});

test("best: least busy wins, then most free memory, then id", () => {
  const a = info("a", { busy: 2 }), b = info("b", { busy: 0 });
  assert.equal(mayTake(a, [b], pend(), null, T0), false);
  assert.equal(mayTake(b, [a], pend(), null, T0), true);
  const c = info("c", { free: 70 }), d = info("d", { free: 30 });
  assert.equal(mayTake(d, [c], pend(), null, T0), false);
  assert.equal(mayTake(c, [d], pend(), null, T0), true);
  assert.equal(mayTake(info("e"), [info("f")], pend(), null, T0), true);   // a tie goes to the lower id
  assert.equal(mayTake(info("f"), [info("e")], pend(), null, T0), false);
});

test("a runner that cannot take the kind of turn is not 'better'", () => {
  const busyWork = info("b", { work_busy: 2 });  // idle for reads, no work slot
  assert.equal(mayTake(info("a", { busy: 1 }), [busyWork], pend({ mode: "work" }), null, T0), true);
  assert.equal(mayTake(info("a", { busy: 1 }), [busyWork], pend({ mode: "read" }), null, T0), false);
  const lowMem = info("b", { free: 10 });        // below its own 15 % floor: no work turn
  assert.equal(mayTake(info("a", { busy: 1 }), [lowMem], pend({ mode: "work" }), null, T0), true);
});

test("anti-starvation: after STEAL_MS any eligible runner may take it", () => {
  const a = info("a", { busy: 2 }), b = info("b");
  assert.equal(mayTake(a, [b], pend({ pending_since: T0 - STEAL_MS + 1 }), null, T0), false);
  assert.equal(mayTake(a, [b], pend({ pending_since: T0 - STEAL_MS }), null, T0), true);
});

test("workspaces: only a runner that serves it; nobody serves it means anyone (as before)", () => {
  const a = info("a", { ws: ["docs"] }), b = info("b", { busy: 2, ws: ["example"] });
  assert.equal(mayTake(a, [b], pend({ pending_since: T0 - 10 * STEAL_MS }), null, T0), false);
  assert.equal(mayTake(b, [a], pend(), null, T0), true);
  assert.equal(mayTake(a, [b], pend({ workspace: "gamma" }), null, T0), true);
});

test("sticky, avoid and home", () => {
  const a = info("a"), b = info("b", { busy: 2 });
  const bound = { runner: "b", orphaned_at: null, avoid: null, avoid_until: null };
  assert.equal(mayTake(a, [b], pend(), bound, T0), false);
  assert.equal(mayTake(b, [a], pend(), bound, T0), true);
  const avoid = { runner: null, orphaned_at: null, avoid: "a", avoid_until: T0 + 1 };
  assert.equal(mayTake(a, [b], pend(), avoid, T0), false);
  assert.equal(mayTake(a, [b], pend(), avoid, T0 + 1), true);
  assert.equal(mayTake(a, [b], pend({ turns: 3 }), null, T0, "b"), false);  // history from before routing: home only
  assert.equal(mayTake(b, [a], pend({ turns: 3 }), null, T0, "b"), true);
  assert.equal(mayTake(a, [b], pend({ turns: 3 }), null, T0, ""), true);   // no home set: anyone, as before
});

// ---- the Mailbox, routed ----

const on = () => makeBox({ MULTI_RUNNER: "1" });
const start = (box, name = "s", mode = "read", ws = "example") => box.startHeadless(name, ws, mode, "hi " + name).session;
const work = (box, id, o) => box.workRouted(id, `${id}.local`, body(id, o));

test("new sessions go to the less busy runner and stay there", async () => {
  const { box } = await on();
  work(box, "runner-a", { busy: 2 });
  work(box, "runner-b", { busy: 0 });
  const s = start(box, "one");
  assert.deepEqual(work(box, "runner-a", { busy: 2 }), { routed: true });
  const got = work(box, "runner-b");
  assert.equal(got.turn.session.id, s.id);
  box.finishTurnRouted("runner-b", s.id, true, "done", true);
  box.sendToCode(s.id, "second");
  tick(10 * STEAL_MS);  // even long after, and with runner-a idle, the next turn waits for runner-b
  assert.deepEqual(work(box, "runner-a"), { routed: true });
  assert.equal(work(box, "runner-b", { busy: 2 }).turn.session.id, s.id);
});

test("the claim counts at once: two new sessions spread over two idle runners", async () => {
  const { box } = await on();
  work(box, "runner-a");
  work(box, "runner-b");
  const s1 = start(box, "one");
  tick(1);
  const s2 = start(box, "two");
  assert.equal(work(box, "runner-a").turn.session.id, s1.id);
  assert.equal(box.status().runners[0].slots.busy, 1, "runner-a's busy was bumped by its claim, before its next check-in");
  assert.deepEqual(work(box, "runner-a", { busy: 1 }), { routed: true });
  assert.equal(work(box, "runner-b").turn.session.id, s2.id);
});

test("anti-starvation through the Mailbox", async () => {
  const { box } = await on();
  work(box, "runner-b");
  start(box);
  assert.deepEqual(work(box, "runner-a", { busy: 2 }), { routed: true });
  tick(STEAL_MS);
  assert.ok(work(box, "runner-a", { busy: 2 }).turn);
});

test("a stale runner stops counting as better after LIVE_MS", async () => {
  const { box } = await on();
  work(box, "runner-b");
  tick(LIVE_MS + 1);
  start(box);
  assert.ok(work(box, "runner-a", { busy: 2 }).turn);
});

test("failover: unstarted sessions are freed, sessions with history orphaned, running turns wait (not failed), one report", async () => {
  const { box } = await on();
  work(box, "runner-a", { busy: 2 });
  const fresh = start(box, "fresh"), hist = start(box, "hist"), running = start(box, "running");
  for (let i = 0; i < 3; i++) work(box, "runner-b");
  box.finishTurnRouted("runner-b", fresh.id, false, "could not start", false);   // turns stays 0
  box.finishTurnRouted("runner-b", hist.id, true, "answer", true);               // turns 1
  box.sendToCode(fresh.id, "again");
  box.sendToCode(hist.id, "again");
  // runner-b goes silent; runner-a keeps polling
  tick(DOWN_MS / 2);
  assert.deepEqual(work(box, "runner-a"), { routed: true }, "runner-b is still bound and not yet down");
  tick(DOWN_MS / 2 + 1);
  const got = work(box, "runner-a");
  assert.equal(got.turn.session.id, fresh.id, "the unstarted session moved");
  assert.deepEqual(work(box, "runner-a"), { routed: true }, "the session with history did not move");
  assert.equal(box.getSession(running.id).status, "open");
  box.sendToCode(running.id, "while it is away");
  assert.deepEqual(work(box, "runner-a"), { routed: true }, "the running one stays with runner-b (its turn may still be running)");
  const said = box.readForDuet(null, true, 50).map((m) => `${m.session_id}: ${m.body}`).join("\n");
  assert.doesNotMatch(said, new RegExp(`${running.id}: Claude Code could not finish`));
  assert.match(said, new RegExp(`${running.id}: Runner runner-b went silent while it ran this turn`));
  assert.match(said, new RegExp(`${hist.id}: This session's runner runner-b is offline`));
  const rep = box.readReports(true, 10, true);
  assert.equal(rep.length, 1);
  assert.equal(rep[0].title, "Runner runner-b is offline");
  assert.match(rep[0].body, /orphaned, waits for runner-b/);
  assert.match(rep[0].body, new RegExp(`${fresh.id} \\(fresh\\): no turn had run, so it is free for another runner`));
  assert.match(rep[0].body, new RegExp(`${running.id} \\(running\\): its turn was running; waits for runner-b`));
  const st = box.status();
  assert.deepEqual(st.runners.map((r) => [r.id, r.live, r.down]), [["runner-a", true, false], ["runner-b", false, true]]);
  // a late finish from runner-b for the session runner-a now holds is ignored
  box.finishTurnRouted("runner-b", fresh.id, true, "late", true);
  assert.equal(box.getSession(fresh.id).status, "busy");
  // runner-b comes back: the turn it kept running delivers its answer, then its sessions continue there
  const back = work(box, "runner-b");
  assert.ok([hist.id, running.id].includes(back.turn.session.id));
  box.finishTurnRouted("runner-b", running.id, true, "the running answer", true);
  assert.match(box.readForDuet(running.id, true, 50).map((m) => m.body).join("\n"), /Runner runner-b is back; this is the answer[\s\S]*the running answer/);
  assert.equal(box.readReports(true, 10, true)[0].title, "Runner runner-b is back");
});

test("a turn lost with its runner fails only at the 2-hour limit, and a session with no history is then freed", async () => {
  const { box } = await on();
  work(box, "runner-a", { busy: 2 });
  const s = start(box);
  work(box, "runner-b");
  tick(DOWN_MS + 1);
  work(box, "runner-a", { busy: 2 });
  box.sendToCode(s.id, "again");
  assert.deepEqual(work(box, "runner-a"), { routed: true }, "still bound while its turn may run");
  tick(2 * 60 * 60 * 1000);
  const got = work(box, "runner-a");
  assert.equal(got.turn?.session.id, s.id);
  assert.match(box.readForDuet(s.id, true, 50).map((m) => m.body).join("\n"), /did not come back within 2 hours/);
});

test("finish by turn id: a stale turn id never finishes the current turn", async () => {
  const { box } = await on();
  const s = start(box);
  const t1 = work(box, "runner-a").turn;
  assert.match(t1.turn_id, /^turn-/);
  box.finishTurnRouted("runner-a", s.id, true, "one", true, t1.turn_id);
  box.sendToCode(s.id, "two");
  const t2 = work(box, "runner-a").turn;
  box.finishTurnRouted("runner-a", s.id, true, "stale", true, t1.turn_id);
  assert.equal(box.getSession(s.id).status, "busy");
  box.finishTurnRouted("runner-a", s.id, true, "two done", true, t2.turn_id);
  assert.equal(box.getSession(s.id).status, "open");
});

test("jobs go to the less busy runner; a down runner's running job is left to finish (2-hour limit)", async () => {
  const { box } = await on();
  work(box, "runner-a", { busy: 1 });
  work(box, "runner-b");
  box.addJob("t", "do", "example");
  assert.deepEqual(work(box, "runner-a", { busy: 1 }), { routed: true });
  const j = work(box, "runner-b").job;
  assert.ok(j);
  assert.equal(box.finishJobRouted("runner-a", j.id, true, "not mine").status, "running");
  tick(DOWN_MS + 1);
  work(box, "runner-a");
  assert.equal(box.getJob(j.id).status, "running");
  assert.match(box.readReports(true, 10, true)[0].body, /still counted as running/);
  assert.equal(box.finishJobRouted("runner-b", j.id, true, "done late").status, "done");
});

test("release: a new session's turn goes back and another runner takes it", async () => {
  const { box } = await on();
  work(box, "runner-a", { busy: 1 });
  const s = start(box);
  const t = work(box, "runner-b").turn;
  box.releaseTurnRouted("runner-b", s.id, t.messages.map((m) => m.id));
  assert.equal(box.getSession(s.id).status, "open");
  assert.deepEqual(work(box, "runner-b"), { routed: true }, "runner-b skips what it released");
  assert.equal(work(box, "runner-a", { busy: 1 }).turn.messages[0].body, "hi s");
});

test("open_on_mac goes to the runner that holds the session", async () => {
  const { box } = await on();
  work(box, "runner-a", { busy: 2 });
  const s = start(box);
  work(box, "runner-b");
  box.addCommand("open_on_mac", s.id);
  assert.equal(work(box, "runner-a").command, undefined);
  assert.equal(work(box, "runner-b").command.session_id, s.id);
});

test("legacy sessions with history go only to MULTI_RUNNER_HOME", async () => {
  const { box } = await makeBox({ MULTI_RUNNER: "1", MULTI_RUNNER_HOME: "runner-a" });
  const s = start(box);
  box.sql.exec("UPDATE sessions SET turns=2 WHERE id=?", s.id);
  assert.deepEqual(work(box, "runner-b"), { routed: true });
  assert.equal(work(box, "runner-a", { busy: 2 }).turn.session.id, s.id);
});

test("one runner, flag on: the same claims as without routing", async () => {
  const { box } = await on();
  const s1 = start(box, "one", "work"), s2 = start(box, "two");
  box.addJob("t", "do", "example");
  assert.equal(work(box, "default", { work_turns: false }).turn.session.id, s2.id, "work slots full: the read turn");
  assert.equal(work(box, "default").turn.session.id, s1.id);
  assert.ok(work(box, "default").job);
  const st = box.status();
  assert.equal(st.runners.length, 1);
  assert.equal(st.last_mac_checkin.host, "default.local");
});

test("POST checkin (kill switch) never counts as able; POST claim keeps the last real check-in", async () => {
  const { box } = await on();
  work(box, "runner-a", { busy: 1 });
  box.checkinRouted("mac-1-off", "x", body("mac-1-off"));
  start(box);
  assert.ok(work(box, "runner-a", { busy: 1 }).turn, "mac-1-off is not waited for");
  box.touchRunner("runner-a", "a");
  const a = box.status().runners.find((r) => r.id === "runner-a");
  assert.deepEqual([a.workspaces, a.slots.max], [["example", "docs"], 3]);
});

test("job candidates: the oldest of each workspace, so one workspace's backlog cannot hide another's", async () => {
  const { box } = await on();
  work(box, "runner-a", { ws: ["docs"] });
  for (let i = 0; i < 30; i++) { tick(1); box.addJob(`m${i}`, "x", "example"); }
  work(box, "runner-b", { busy: 3, ws: ["example"] });   // the only runner for example, full
  tick(1);
  const l = box.addJob("lin", "x", "docs");
  assert.equal(work(box, "runner-a", { ws: ["docs"] }).job?.id, l.id);
});

test("two live processes with one id are flagged; a restart is not", async () => {
  const { box } = await on();
  const w = (inst) => box.workRouted("runner-a", "a", { ...body("runner-a"), runner: { ...body("runner-a").runner, instance: inst } });
  w("p1"); tick(1000); w("p2"); tick(30_000); w("p2");      // a restart: one change
  assert.equal(box.status().runners[0].duplicate, false);
  assert.equal(box.readReports(true, 10, true).length, 0);
  tick(1000); w("p1"); tick(1000); w("p2");                 // two processes alternating
  assert.equal(box.status().runners[0].duplicate, true);
  assert.match(box.readReports(true, 10, true)[0].title, /Two runners use the id runner-a/);
});

test("flag off: no routing tables and no runners in status", async () => {
  const { box, db } = await makeBox({});
  const names = db.prepare("SELECT name FROM sqlite_master WHERE type='table'").all().map((r) => r.name);
  assert.ok(!names.includes("runners") && !names.includes("routes"));
  assert.equal("runners" in box.status(), false);
});
