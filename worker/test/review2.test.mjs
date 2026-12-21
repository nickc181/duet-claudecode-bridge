// Review of multi-machine routing, second pass: a finish without turn_id and a one-shot claim. node --test test/review2.test.mjs
import { test, mock, beforeEach, afterEach } from "node:test";
import assert from "node:assert/strict";
import { makeBox, quiet } from "./do-harness.mjs";
import { DOWN_MS } from "../src/routing.ts";
quiet();
const T0 = Date.parse("2026-12-21T12:00:00Z");
beforeEach(() => mock.timers.enable({ apis: ["Date"], now: T0 }));
afterEach(() => mock.timers.reset());
const tick = (ms) => mock.timers.tick(ms);
const body = (id) => ({ turns: true, jobs: true, work_turns: true, slots: { busy: 0, max: 3, work_busy: 0, work_max: 2 },
  runner: { id, free_pct: 50, min_free_pct: 15, workspaces: ["example"] } });
const on = () => makeBox({ MULTI_RUNNER: "1" });
const work = (box, id) => box.workRouted(id, id, body(id));

test("old runner (no turn_id): lost turn whose process died; the NEXT turn's finish is taken as the lost answer", async () => {
  const { box } = await on();
  const s = box.startHeadless("s", "example", "read", "q1").session;
  work(box, "a"); work(box, "b");
  box.finishTurnRouted("a", s.id, true, "a1", true);
  box.sendToCode(s.id, "q2"); work(box, "a");           // q2 running on a
  tick(DOWN_MS + 1); work(box, "b");                      // a down, q2 claim lost
  box.sendToCode(s.id, "q3"); work(box, "a");             // a back (rebooted: q2 process gone), claims q3
  box.finishTurnRouted("a", s.id, true, "answer to q3", true);   // no turn_id
  assert.equal(box.getSession(s.id).status, "open", "q3's finish was matched to the lost q2 claim; session stays busy");
});

test("one-shot POST claim from a down runner clears down_at without the 'back' handling", async () => {
  const { box } = await on();
  const s = box.startHeadless("s", "example", "read", "q1").session;
  work(box, "a"); box.finishTurnRouted("a", s.id, true, "x", true);
  work(box, "b"); tick(DOWN_MS + 1); work(box, "b");     // a down, s orphaned
  box.readReports(true, 50, true);
  box.touchRunner("a", "a");
  assert.equal(box.readReports(true, 50, true).length, 1, "no 'Runner a is back' report");
});
