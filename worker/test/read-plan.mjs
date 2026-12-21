// Cloudflare counts every row a query reads. The Mac polls every few seconds, so each poll query must use an
// index that skips old, finished messages. Without one, a poll reads every message kept for 30 days
// (2026-12-16: 90% of the free 5M rows_read a day). This check builds the mailbox schema in plain SQLite
// and fails if a hot query falls back to a scan of all messages in one direction.
import { readFileSync } from "node:fs";
import { DatabaseSync } from "node:sqlite";

const src = readFileSync(new URL("../src/mailbox.ts", import.meta.url), "utf8");
const schema = src.match(/this\.sql\.exec\(`\s*(CREATE TABLE[\s\S]*?)`\)/)?.[1];
if (!schema) throw new Error("schema block not found in src/mailbox.ts");
const db = new DatabaseSync(":memory:");
db.exec(schema);

const hot = {
  "claim a turn": `SELECT s.id FROM sessions s JOIN messages m ON m.session_id = s.id
    WHERE s.status='open' AND m.dir='to_code' AND m.taken_at IS NULL
    ORDER BY m.created_at LIMIT 1`,
  "read all unread": "SELECT * FROM messages WHERE dir='to_duet' AND read_at IS NULL ORDER BY created_at LIMIT 5",
  "read one session": "SELECT * FROM messages WHERE dir='to_duet' AND read_at IS NULL AND session_id='x' ORDER BY created_at LIMIT 5",
  "count unread": "SELECT COUNT(*) AS n FROM messages WHERE dir='to_duet' AND read_at IS NULL",
};

let failed = 0;
for (const [name, sql] of Object.entries(hot)) {
  const plan = db.prepare(`EXPLAIN QUERY PLAN ${sql}`).all().map((r) => r.detail).join(" | ");
  const ok = /\b(messages|m) USING (COVERING )?INDEX \w+ \(dir=\? AND (taken_at|read_at)=\?/.test(plan);
  console.log(`${ok ? "✔ PASS" : "✖ FAIL"}  ${name}: ${plan}`);
  if (!ok) failed++;
}
process.exit(failed ? 1 : 0);
