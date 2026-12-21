// Unit tests for per-reader read state (src/readers.ts), on node:sqlite with the mailbox's own table shapes.
// Run: node --test test/readers.test.mjs   (Node 24 loads the .ts file directly)
import { test } from "node:test";
import assert from "node:assert/strict";
import { DatabaseSync } from "node:sqlite";
import { migrateReaders, readerId, readMessages, unreadByReader, pruneReaders } from "../src/readers.ts";

// The subset of Cloudflare's SqlStorage the module uses.
function sqlOf(db) {
  return {
    exec(q, ...b) {
      if (!b.length && q.trim().split(";").filter((s) => s.trim()).length > 1) { db.exec(q); return { toArray: () => [], one: () => ({}) }; }
      const st = db.prepare(q);
      const rows = /^\s*(SELECT|WITH)/i.test(q) ? st.all(...b) : (st.run(...b), []);
      return { toArray: () => rows.map((r) => ({ ...r })), one: () => ({ ...rows[0] }) };
    },
  };
}

let seq = 0;
function setup() {
  const db = new DatabaseSync(":memory:");
  db.exec(`
    CREATE TABLE sessions (id TEXT PRIMARY KEY, name TEXT NOT NULL);
    CREATE TABLE messages (id TEXT PRIMARY KEY, session_id TEXT, dir TEXT NOT NULL, body TEXT NOT NULL,
      created_at TEXT NOT NULL, taken_at TEXT, read_at TEXT);
    CREATE TABLE reports (id TEXT PRIMARY KEY, title TEXT NOT NULL, body TEXT NOT NULL);
    INSERT INTO sessions VALUES ('ses-1', 'docs EXIT-CRITERIA');`);
  const sql = sqlOf(db);
  migrateReaders(sql);
  const reports = [];
  const redeliver = (title, body) => {
    const id = `rep-${++seq}`;
    db.prepare("INSERT INTO reports VALUES (?,?,?)").run(id, title, body);
    reports.push({ id, title, body });
    return id;
  };
  const add = (id, { session = "ses-1", dir = "to_duet", read_at = null } = {}) =>
    db.prepare("INSERT INTO messages VALUES (?,?,?,?,?,NULL,?)").run(id, session, dir, `body of ${id}`, `2026-12-05T00:00:0${id.slice(-1)}Z`, read_at);
  const read = (o = {}) => readMessages(sql, { reader: "duet", sessionId: null, unreadOnly: true, markRead: true, limit: 20, ...o }, redeliver);
  return { db, sql, reports, add, read };
}

const ids = (rows) => rows.map((r) => r.id);

test("readerId: default is duet, ids are normalised, junk is refused", () => {
  assert.equal(readerId(undefined), "duet");
  assert.equal(readerId(""), "duet");
  assert.equal(readerId("  "), "duet");
  assert.equal(readerId(" Chat "), "chat");
  assert.throws(() => readerId("a b"), /reader/);
  assert.throws(() => readerId(5), /reader/);
  assert.throws(() => readerId("x".repeat(41)), /reader/);
});

test("backward compat: no reader reads and marks exactly like the old global read for duet", () => {
  const t = setup();
  t.add("m1"); t.add("m2"); t.add("c1", { dir: "to_code" });
  assert.deepEqual(ids(t.read()), ["m1", "m2"]);                       // oldest first, to_duet only
  const rows = t.db.prepare("SELECT id, read_at FROM messages WHERE dir='to_duet'").all();
  assert.ok(rows.every((r) => r.read_at), "messages.read_at is set, as before");
  assert.deepEqual(t.read(), []);
  assert.equal(t.db.prepare("SELECT COUNT(*) AS n FROM message_reads").get().n, 0, "duet writes no per-reader rows");
  assert.equal(t.reports.length, 0);
});

test("session_id filter still applies", () => {
  const t = setup();
  t.add("m1"); t.add("m2", { session: null });
  assert.deepEqual(ids(t.read({ sessionId: "ses-1" })), ["m1"]);
  assert.deepEqual(ids(t.read()), ["m2"]);
});

test("mark_read false peeks for any reader and changes nothing", () => {
  const t = setup();
  t.add("m1");
  assert.deepEqual(ids(t.read({ markRead: false })), ["m1"]);
  assert.deepEqual(ids(t.read({ reader: "chat", markRead: false })), ["m1"]);
  assert.deepEqual(ids(t.read({ reader: "chat", markRead: false })), ["m1"]);
  assert.equal(t.db.prepare("SELECT read_at FROM messages").get().read_at, null);
  assert.equal(t.db.prepare("SELECT COUNT(*) AS n FROM message_reads").get().n, 0);
  assert.equal(t.reports.length, 0);
});

test("unread_only false returns read and unread, newest first, with this reader's read_at", () => {
  const t = setup();
  t.add("m1"); t.add("m2");
  t.read({ limit: 1 });                                                  // duet reads m1
  const all = t.read({ unreadOnly: false, markRead: false });
  assert.deepEqual(ids(all), ["m2", "m1"]);
  assert.ok(all[1].read_at && !all[0].read_at);
  const chat = t.read({ reader: "chat", unreadOnly: false, markRead: false });
  assert.ok(chat.every((r) => r.read_at === null), "chat has read nothing");
});

test("migration: old global read state counts as read for duet only, and re-running it changes nothing", () => {
  const t = setup();
  t.add("m1", { read_at: "2026-12-04T10:00:00Z" });                      // read under the old global flag
  t.add("m2");
  migrateReaders(t.sql); migrateReaders(t.sql);                          // idempotent
  assert.deepEqual(ids(t.read({ markRead: false })), ["m2"], "duet: m1 already read");
  assert.deepEqual(ids(t.read({ reader: "chat", markRead: false })), ["m1", "m2"], "chat: both unread");
  assert.equal(t.db.prepare("SELECT read_at FROM messages WHERE id='m1'").get().read_at, "2026-12-04T10:00:00Z");
});

test("adversarial: chat drains the queue (peek and mark) and duet still sees every message", () => {
  const t = setup();
  t.add("m1"); t.add("m2"); t.add("m3", { session: null });
  assert.equal(t.read({ reader: "chat", markRead: false }).length, 3);
  assert.equal(t.read({ reader: "chat" }).length, 3);                    // marks read for chat
  assert.deepEqual(t.read({ reader: "chat" }), [], "chat's own cursor moved");
  assert.equal(t.db.prepare("SELECT COUNT(*) AS n FROM messages WHERE read_at IS NULL").get().n, 3);
  assert.deepEqual(unreadByReader(t.sql), { duet: 3, chat: 0 });
  assert.deepEqual(ids(t.read()), ["m1", "m2", "m3"], "duet gets all three");
  assert.deepEqual(unreadByReader(t.sql), { duet: 0, chat: 0 });
});

test("failure case: a to_duet message consumed by a non-duet reader gives exactly one REDELIVERY, ever", () => {
  const t = setup();
  t.add("m1"); t.add("m2", { session: null });
  t.read({ reader: "chat" });
  assert.equal(t.reports.length, 2);
  assert.equal(t.reports[0].title, "REDELIVERY: docs EXIT-CRITERIA — consumed by chat");
  assert.equal(t.reports[1].title, "REDELIVERY: general inbox — consumed by chat");
  assert.match(t.reports[0].body, /body of m1/);
  // A second reader, a re-read with unread_only false, and a fresh migration: still no second report.
  t.read({ reader: "cowork" });
  t.db.prepare("DELETE FROM message_reads").run();
  t.read({ reader: "chat" });
  migrateReaders(t.sql);
  t.read({ reader: "chat", unreadOnly: false });
  assert.equal(t.reports.length, 2);
  assert.equal(t.db.prepare("SELECT COUNT(*) AS n FROM redeliveries").get().n, 2);
});

test("no REDELIVERY when duet read first, for to_code rows, or for duet itself", () => {
  const t = setup();
  t.add("m1"); t.add("c1", { dir: "to_code" });
  t.read();                                                              // duet first
  t.read({ reader: "chat" });
  assert.equal(t.reports.length, 0);
});

test("bridge_status count: unread_messages is duet's, unaffected by other readers", () => {
  const t = setup();
  t.add("m1"); t.add("m2"); t.add("m3", { read_at: "2026-12-04T10:00:00Z" });
  assert.deepEqual(unreadByReader(t.sql), { duet: 2 });
  t.read({ reader: "chat", limit: 1 });
  assert.deepEqual(unreadByReader(t.sql), { duet: 2, chat: 2 });
});

test("prune drops read rows and redeliveries whose message is gone", () => {
  const t = setup();
  t.add("m1");
  t.read({ reader: "chat" });
  t.db.prepare("DELETE FROM messages").run();
  pruneReaders(t.sql);
  assert.equal(t.db.prepare("SELECT COUNT(*) AS n FROM message_reads").get().n, 0);
  assert.equal(t.db.prepare("SELECT COUNT(*) AS n FROM redeliveries").get().n, 0);
});
