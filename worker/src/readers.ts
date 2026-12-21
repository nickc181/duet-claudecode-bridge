// Per-reader read state for messages from Code to Duet (to_duet).
// Several clients hold the connector (Duet, the user's claude.ai chat, Cowork, scheduled tasks). Before this, one
// global read_at meant whoever called read_messages first hid the message from everyone else (a chat
// could drain to_duet messages Duet never saw).
//   reader "duet"   keeps using messages.read_at, so the prune, bridge_status and every older caller are unchanged.
//                   That is also the migration: a message read under the old global flag is read for duet only.
//   any other       a row in message_reads (message_id, reader). It never touches messages.read_at.
// Safety net: when another reader marks a to_duet message read before duet has, the bridge posts it once as a
// report titled "REDELIVERY: <session name> — consumed by <reader>". redeliveries remembers it, so never twice.
// Only erasable TypeScript here, so test/readers.test.mjs can load this file in plain Node.

export const DUET = "duet";

export interface Sql {
  exec(query: string, ...bindings: unknown[]): { toArray(): Record<string, unknown>[]; one(): Record<string, unknown> };
}

export interface ReadMessage {
  id: string;
  session_id: string | null;
  dir: string;
  body: string;
  created_at: string;
  taken_at: string | null;
  read_at: string | null;
}

export interface ReadOptions {
  reader: string;
  sessionId: string | null;
  unreadOnly: boolean;
  markRead: boolean;
  limit: number;
}

export type Redeliver = (title: string, body: string) => string;

const now = () => new Date().toISOString();

// Idempotent: runs in the Mailbox constructor on every start. No existing row is rewritten.
export function migrateReaders(sql: Sql): void {
  sql.exec(`
    CREATE TABLE IF NOT EXISTS message_reads (
      message_id TEXT NOT NULL, reader TEXT NOT NULL, read_at TEXT NOT NULL, PRIMARY KEY (message_id, reader));
    CREATE TABLE IF NOT EXISTS redeliveries (
      message_id TEXT PRIMARY KEY, reader TEXT NOT NULL, report_id TEXT NOT NULL, created_at TEXT NOT NULL);
  `);
}

// A reader id: lower-case letters, digits, - and _, up to 40. Empty means duet, so older callers keep working.
export function readerId(raw: unknown): string {
  if (raw === undefined || raw === null || raw === "") return DUET;
  if (typeof raw !== "string") throw new Error("'reader' must be text.");
  const r = raw.trim().toLowerCase();
  if (!r) return DUET;
  if (!/^[a-z0-9_-]{1,40}$/.test(r)) throw new Error("'reader' must be 1-40 letters, digits, - or _.");
  return r;
}

// One reader's view of to_duet messages. read_at in each row is that reader's own read time.
export function readMessages(sql: Sql, o: ReadOptions, redeliver: Redeliver): ReadMessage[] {
  const duet = o.reader === DUET;
  const readAt = duet ? "m.read_at" : "(SELECT r.read_at FROM message_reads r WHERE r.message_id=m.id AND r.reader=?)";
  const where = ["m.dir='to_duet'"];
  const binds: unknown[] = duet ? [] : [o.reader];
  if (o.sessionId) { where.push("m.session_id=?"); binds.push(o.sessionId); }
  if (o.unreadOnly) {
    if (duet) where.push("m.read_at IS NULL");
    else { where.push("NOT EXISTS (SELECT 1 FROM message_reads r WHERE r.message_id=m.id AND r.reader=?)"); binds.push(o.reader); }
  }
  // Unread oldest first (a queue); everything newest first (a history), as read_reports does.
  const order = o.unreadOnly ? "m.created_at" : "m.created_at DESC";
  const rows = sql.exec(
    `SELECT m.id, m.session_id, m.dir, m.body, m.created_at, m.taken_at, ${readAt} AS read_at
     FROM messages m WHERE ${where.join(" AND ")} ORDER BY ${order} LIMIT ?`, ...binds, o.limit,
  ).toArray() as unknown as ReadMessage[];
  if (o.markRead) {
    const at = now();
    for (const m of rows) {
      if (m.read_at) continue;
      if (duet) sql.exec("UPDATE messages SET read_at=? WHERE id=? AND read_at IS NULL", at, m.id);
      else {
        sql.exec("INSERT OR IGNORE INTO message_reads (message_id,reader,read_at) VALUES (?,?,?)", m.id, o.reader, at);
        redeliverIfUnseen(sql, m.id, o.reader, redeliver);
      }
    }
  }
  return rows;
}

// The safety net. A Durable Object runs one call at a time, so check-then-insert cannot race.
export function redeliverIfUnseen(sql: Sql, messageId: string, reader: string, redeliver: Redeliver): boolean {
  if (reader === DUET) return false;
  const m = sql.exec(
    `SELECT m.id, m.body, m.created_at, m.read_at, m.session_id, s.name FROM messages m
     LEFT JOIN sessions s ON s.id = m.session_id WHERE m.id=? AND m.dir='to_duet'`, messageId).toArray()[0];
  if (!m || m.read_at) return false;
  if (sql.exec("SELECT 1 FROM redeliveries WHERE message_id=?", messageId).toArray().length) return false;
  const name = m.name ? String(m.name) : "general inbox";
  const reportId = redeliver(
    `REDELIVERY: ${name} — consumed by ${reader}`,
    `Reader "${reader}" marked this message read before Duet saw it. Duet still has it as unread; this report is ` +
    `the durable copy.\n\nmessage: ${m.id}\nsession: ${m.session_id ?? "(none)"}\nsent: ${m.created_at}\n\n${m.body}`,
  );
  sql.exec("INSERT INTO redeliveries (message_id,reader,report_id,created_at) VALUES (?,?,?,?)", messageId, reader, reportId, now());
  return true;
}

// Unread to_duet messages per reader: duet always, plus every reader that has read at least once.
export function unreadByReader(sql: Sql): Record<string, number> {
  const out: Record<string, number> = {
    [DUET]: Number(sql.exec("SELECT COUNT(*) AS n FROM messages WHERE dir='to_duet' AND read_at IS NULL").one().n),
  };
  const total = Number(sql.exec("SELECT COUNT(*) AS n FROM messages WHERE dir='to_duet'").one().n);
  for (const r of sql.exec(
    `SELECT r.reader, COUNT(*) AS n FROM message_reads r JOIN messages m ON m.id=r.message_id
     WHERE m.dir='to_duet' GROUP BY r.reader`).toArray()) {
    out[String(r.reader)] = total - Number(r.n);
  }
  return out;
}

// After the mailbox prunes old messages, drop read rows that point at nothing. Redeliveries go with their message.
export function pruneReaders(sql: Sql): void {
  sql.exec("DELETE FROM message_reads WHERE message_id NOT IN (SELECT id FROM messages)");
  sql.exec("DELETE FROM redeliveries WHERE message_id NOT IN (SELECT id FROM messages)");
}
