// The mailbox: one SQLite Durable Object holds every session, message and check-in.
// One instance ("main") serves the whole bridge, so reads and claims never disagree.
// Lite: read-only headless sessions and notes from Code. No jobs, reports, work mode or live windows.
import { DurableObject } from "cloudflare:workers";

// A session is one background Claude Code conversation the Mac runs for Duet, read-only, one turn per batch of messages.
export interface Session {
  id: string;
  name: string;
  workspace: string;
  status: "open" | "busy" | "ended";
  claude_id: string | null;
  turns: number;
  created_at: string;
  last_seen: string;
  busy_since: string | null;
}

export interface Message {
  id: string;
  session_id: string | null;
  dir: "to_code" | "to_duet";
  body: string;
  created_at: string;
  taken_at: string | null;
  read_at: string | null;
}

// Tool results stay well under Claude Code's 25k-token cap.
export const MAX_TEXT = 60_000;
// A turn that runs longer than this without a finish is given up.
const STALE_RUNNING_MS = 2 * 60 * 60 * 1000;
// Duet may hold a call open this long while it waits for Code to answer.
export const MAX_WAIT_MS = 45_000;
// Sign-in lockout: this many wrong passphrases inside the window locks sign-in.
const AUTH_FAIL_LIMIT = 5;
const AUTH_WINDOW_MS = 15 * 60 * 1000;
// Read messages, repeat keys and ended sessions are kept this long.
const KEEP_MS = 30 * 24 * 60 * 60 * 1000;
const PRUNE_EVERY_MS = 60 * 60 * 1000;

// Texts from the owner's iPhone (the optional /phone door). Every text goes after 14 days, handled or not.
const TEXT_KEEP_MS = 14 * 24 * 60 * 60 * 1000;
const TEXT_DAILY_CAP = 500;
const TEXT_REPEAT_MS = 2 * 60 * 1000; // one text can fire the phone automation twice
const TEXT_BODY_MAX = 2000;
// A short-code sender (bank, 2FA, delivery) keeps no body: a one-time code has no reason to sit on a server.
const SHORT_CODE = /^\+?\d{3,6}$/;

export interface PhoneText {
  id: string;
  sender: string;
  body: string;
  fields: string;
  received_at: string;
  handled_at: string | null;
}

const now = () => new Date().toISOString();
const clip = (s: string) => (s.length > MAX_TEXT ? s.slice(0, MAX_TEXT) + "\n[truncated]" : s);

function newId(prefix: string): string {
  const rand = crypto.getRandomValues(new Uint8Array(3));
  const hex = [...rand].map((b) => b.toString(16).padStart(2, "0")).join("");
  return `${prefix}-${Date.now().toString(36)}-${hex}`;
}

export class Mailbox extends DurableObject {
  private sql: SqlStorage;
  // Duet calls that are waiting for Code to answer. In memory only: a restart just ends the wait early.
  private waiters = new Set<() => void>();

  constructor(ctx: DurableObjectState, env: unknown) {
    super(ctx, env as never);
    this.sql = ctx.storage.sql;
    this.sql.exec(`
      CREATE TABLE IF NOT EXISTS sessions (
        id TEXT PRIMARY KEY, name TEXT NOT NULL, workspace TEXT NOT NULL, status TEXT NOT NULL, claude_id TEXT,
        turns INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, last_seen TEXT NOT NULL, busy_since TEXT);
      CREATE TABLE IF NOT EXISTS messages (
        id TEXT PRIMARY KEY, session_id TEXT, dir TEXT NOT NULL, body TEXT NOT NULL,
        created_at TEXT NOT NULL, taken_at TEXT, read_at TEXT);
      CREATE INDEX IF NOT EXISTS messages_open ON messages (dir, session_id, taken_at, read_at);
      -- Each Mac poll looks for open or unread messages by direction. Without these, it reads every message kept
      -- for 30 days (2026-12-16: 90% of the free 5M rows_read a day). test/read-plan.mjs checks the plan.
      CREATE INDEX IF NOT EXISTS messages_to_code ON messages (dir, taken_at, created_at);
      CREATE INDEX IF NOT EXISTS messages_to_duet ON messages (dir, read_at, created_at);
      CREATE INDEX IF NOT EXISTS sessions_status ON sessions (status);
      CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
      CREATE TABLE IF NOT EXISTS auth_fail (at INTEGER NOT NULL);
      CREATE TABLE IF NOT EXISTS requests (id TEXT PRIMARY KEY, result_id TEXT NOT NULL, created_at TEXT NOT NULL);
      CREATE TABLE IF NOT EXISTS texts (
        id TEXT PRIMARY KEY, sender TEXT NOT NULL, body TEXT NOT NULL, fields TEXT NOT NULL,
        received_at TEXT NOT NULL, handled_at TEXT);
      CREATE INDEX IF NOT EXISTS texts_open ON texts (handled_at, received_at);
    `);
  }

  // The Mac asks for work every poll_secs. Without the indexes above and this trim, every ask read every old row
  // (2026-11-05: 90% of the free 5M rows_read a day). Finished rows older than KEEP_MS go; open or unread rows stay.
  // Cloudflare restarts the mailbox between most polls, so the last prune time lives in meta, not only in memory.
  // With memory alone, every poll pruned and read every kept row (2026-12-16: about 1,100 rows a poll).
  private lastPrune = 0;
  private prune(): void {
    if (Date.now() - this.lastPrune < PRUNE_EVERY_MS) return;
    const saved = this.sql.exec("SELECT value FROM meta WHERE key='pruned'").toArray()[0];
    this.lastPrune = saved ? Number(saved.value) : 0;
    if (Date.now() - this.lastPrune < PRUNE_EVERY_MS) return;
    this.lastPrune = Date.now();
    this.sql.exec("INSERT OR REPLACE INTO meta (key,value) VALUES ('pruned',?)", String(this.lastPrune));
    const cutoff = new Date(Date.now() - KEEP_MS).toISOString();
    this.sql.exec(
      `DELETE FROM messages WHERE created_at < ? AND
       ((dir='to_code' AND taken_at IS NOT NULL) OR (dir='to_duet' AND read_at IS NOT NULL))`, cutoff);
    this.sql.exec("DELETE FROM requests WHERE created_at < ?", cutoff);
    this.sql.exec("DELETE FROM texts WHERE received_at < ?", new Date(Date.now() - TEXT_KEEP_MS).toISOString());
    this.sql.exec(
      `DELETE FROM sessions WHERE status='ended' AND last_seen < ?
       AND id NOT IN (SELECT session_id FROM messages WHERE session_id IS NOT NULL)`, cutoff);
  }

  // ---- repeat guard ----

  // Duet may send the same call again after a dropped connection. A repeated request_id gets the first result
  // back, so the Mac never runs the same task twice. Each check and insert is one synchronous step, so no race.
  private earlier(key: string | null): string | null {
    if (!key) return null;
    const r = this.sql.exec("SELECT result_id FROM requests WHERE id=?", key).toArray()[0];
    return r ? String(r.result_id) : null;
  }

  private remember(key: string | null, resultId: string): void {
    if (key) this.sql.exec("INSERT OR REPLACE INTO requests (id,result_id,created_at) VALUES (?,?,?)", key, resultId, now());
  }

  getMessage(id: string): Message | null {
    return (this.sql.exec("SELECT * FROM messages WHERE id = ?", id).toArray()[0] as unknown as Message) ?? null;
  }

  // ---- sessions ----

  getSession(id: string): Session | null {
    return (this.sql.exec("SELECT * FROM sessions WHERE id = ?", id).toArray()[0] as unknown as Session) ?? null;
  }

  startHeadless(name: string, workspace: string, firstMessage: string, requestId = ""):
    { session: Session; message: Message; repeat?: true } {
    const key = requestId ? `ses:${requestId}` : null;
    const prior = this.earlier(key);
    const old = prior ? this.getSession(prior) : null;
    if (old) {
      const first = this.sql.exec(
        "SELECT * FROM messages WHERE session_id=? AND dir='to_code' ORDER BY created_at LIMIT 1", old.id).toArray()[0] as unknown as Message;
      return { session: old, message: first, repeat: true };
    }
    const s: Session = {
      id: newId("ses"), name: name.slice(0, 80) || "Duet session", workspace, status: "open",
      claude_id: crypto.randomUUID(), turns: 0, created_at: now(), last_seen: now(), busy_since: null,
    };
    this.sql.exec(
      `INSERT INTO sessions (id,name,workspace,status,claude_id,turns,created_at,last_seen) VALUES (?,?,?,?,?,?,?,?)`,
      s.id, s.name, s.workspace, s.status, s.claude_id, s.turns, s.created_at, s.last_seen);
    this.remember(key, s.id);
    return { session: s, message: this.sendToCode(s.id, firstMessage) };
  }

  endSession(id: string): Session | null {
    this.sql.exec("UPDATE sessions SET status='ended' WHERE id=?", id);
    // Undelivered messages to an ended session would never be read.
    this.sql.exec("UPDATE messages SET taken_at=? WHERE session_id=? AND dir='to_code' AND taken_at IS NULL", now(), id);
    return this.getSession(id);
  }

  listSessions(includeEnded: boolean, limit: number) {
    this.expireBusy();
    const rows = (includeEnded
      ? this.sql.exec("SELECT * FROM sessions ORDER BY last_seen DESC LIMIT ?", limit)
      : this.sql.exec("SELECT * FROM sessions WHERE status != 'ended' ORDER BY last_seen DESC LIMIT ?", limit)
    ).toArray() as unknown as Session[];
    return rows.map((s) => ({
      ...s,
      waiting_for_code: Number(this.sql.exec(
        "SELECT COUNT(*) AS n FROM messages WHERE session_id=? AND dir='to_code' AND taken_at IS NULL", s.id).one().n),
    }));
  }

  // ---- messages ----

  sendToCode(sessionId: string, body: string, requestId = ""): Message & { repeat?: true } {
    const key = requestId ? `msg:${sessionId}:${requestId}` : null;
    const prior = this.earlier(key);
    const old = prior ? this.getMessage(prior) : null;
    if (old) return { ...old, repeat: true };
    const m = this.insertMessage(sessionId, "to_code", body);
    this.remember(key, m.id);
    this.sql.exec("UPDATE sessions SET last_seen=? WHERE id=?", now(), sessionId);
    return m;
  }

  sendToDuet(sessionId: string | null, body: string): Message {
    const m = this.insertMessage(sessionId, "to_duet", body);
    if (sessionId) this.sql.exec("UPDATE sessions SET last_seen=? WHERE id=?", now(), sessionId);
    for (const wake of [...this.waiters]) wake();
    return m;
  }

  private insertMessage(sessionId: string | null, dir: Message["dir"], body: string): Message {
    const m: Message = {
      id: newId("msg"), session_id: sessionId, dir, body: clip(body), created_at: now(), taken_at: null, read_at: null,
    };
    this.sql.exec(
      "INSERT INTO messages (id,session_id,dir,body,created_at) VALUES (?,?,?,?,?)",
      m.id, m.session_id, m.dir, m.body, m.created_at);
    return m;
  }

  // Messages from Code to Duet. sessionId null means every session plus the general inbox.
  readForDuet(sessionId: string | null, markRead: boolean, limit: number): Message[] {
    const rows = (sessionId
      ? this.sql.exec("SELECT * FROM messages WHERE dir='to_duet' AND read_at IS NULL AND session_id=? ORDER BY created_at LIMIT ?", sessionId, limit)
      : this.sql.exec("SELECT * FROM messages WHERE dir='to_duet' AND read_at IS NULL ORDER BY created_at LIMIT ?", limit)
    ).toArray() as unknown as Message[];
    if (markRead) {
      const at = now();
      for (const m of rows) this.sql.exec("UPDATE messages SET read_at=? WHERE id=?", at, m.id);
    }
    return rows;
  }

  // Hold Duet's call until Code answers or the time runs out, then read.
  async waitForDuet(sessionId: string | null, ms: number, markRead: boolean, limit: number): Promise<Message[]> {
    const deadline = Date.now() + Math.min(Math.max(ms, 0), MAX_WAIT_MS);
    for (;;) {
      const rows = this.readForDuet(sessionId, markRead, limit);
      const left = deadline - Date.now();
      if (rows.length || left <= 0) return rows;
      await new Promise<void>((resolve) => {
        const wake = () => { clearTimeout(timer); this.waiters.delete(wake); resolve(); };
        const timer = setTimeout(wake, left);
        this.waiters.add(wake);
      });
    }
  }

  // ---- headless turns (the Mac runs these) ----

  // The oldest session with unanswered messages that is not already running. One statement, so no double claim.
  // Every ask is also the Mac's check-in.
  claimTurn(host: string): { session: Session; messages: Message[] } | null {
    this.checkIn(host);
    this.prune();
    this.expireBusy();
    const row = this.sql.exec(
      `UPDATE sessions SET status='busy', busy_since=?, last_seen=?
       WHERE id = (
         SELECT s.id FROM sessions s JOIN messages m ON m.session_id = s.id
         WHERE s.status='open' AND m.dir='to_code' AND m.taken_at IS NULL
         ORDER BY m.created_at LIMIT 1)
       RETURNING *`, now(), now()).toArray()[0] as unknown as Session | undefined;
    if (!row) return null;
    const messages = this.sql.exec(
      "UPDATE messages SET taken_at=? WHERE session_id=? AND dir='to_code' AND taken_at IS NULL RETURNING *",
      now(), row.id).toArray() as unknown as Message[];
    messages.sort((a, b) => a.created_at.localeCompare(b.created_at));
    return { session: row, messages };
  }

  // ok=false still counts the turn when the Mac says the conversation exists (started), so the next turn resumes it.
  finishTurn(sessionId: string, ok: boolean, reply: string, started: boolean): Session | null {
    const s = this.getSession(sessionId);
    // Busy, or ended by Duet while the turn ran: the answer still goes back. Anything else is a repeat finish.
    if (!s || !s.busy_since) return s;
    this.sql.exec(
      `UPDATE sessions SET status=CASE WHEN status='ended' THEN 'ended' ELSE 'open' END,
       busy_since=NULL, turns=turns+?, last_seen=? WHERE id=?`,
      ok || started ? 1 : 0, now(), sessionId);
    this.sendToDuet(sessionId, ok ? reply : `Claude Code could not finish this turn. ${reply}`);
    return this.getSession(sessionId);
  }

  private expireBusy(): void {
    const cutoff = new Date(Date.now() - STALE_RUNNING_MS).toISOString();
    const stuck = this.sql.exec(
      "UPDATE sessions SET status='open', busy_since=NULL WHERE status='busy' AND busy_since < ? RETURNING id", cutoff).toArray();
    for (const r of stuck) this.sendToDuet(String(r.id), "The Mac did not finish this turn within 2 hours.");
  }

  // ---- status ----

  checkIn(host: string): void {
    this.sql.exec(
      "INSERT INTO meta (key,value) VALUES ('checkin',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
      JSON.stringify({ at: now(), host: host.slice(0, 80) }));
  }

  status() {
    this.expireBusy();
    const count = (q: string) => Number(this.sql.exec(q).one().n);
    const raw = this.sql.exec("SELECT value FROM meta WHERE key='checkin'").toArray()[0];
    return {
      open_sessions: count("SELECT COUNT(*) AS n FROM sessions WHERE status='open'"),
      busy_sessions: count("SELECT COUNT(*) AS n FROM sessions WHERE status='busy'"),
      unread_messages: count("SELECT COUNT(*) AS n FROM messages WHERE dir='to_duet' AND read_at IS NULL"),
      last_mac_checkin: raw ? JSON.parse(String(raw.value)) : null,
      last_text_at: this.lastTextAt(),
      last_texts_read_at: (() => { const r = this.sql.exec("SELECT value FROM meta WHERE key='texts_read'").toArray()[0]; return r ? JSON.parse(String(r.value)) : null; })(),
    };
  }

  // ---- texts from the iPhone ----

  private lastTextAt(): string | null {
    const r = this.sql.exec("SELECT MAX(received_at) AS at FROM texts").one();
    return r.at ? String(r.at) : null;
  }

  // The phone sends whatever fields its shortcut can read. Keep them all (clipped); the time is the server's.
  addText(fields: Record<string, string>): { result: "stored" | "repeat" | "capped"; id?: string } {
    this.prune();
    const dayAgo = new Date(Date.now() - 24 * 60 * 60 * 1000).toISOString();
    if (Number(this.sql.exec("SELECT COUNT(*) AS n FROM texts WHERE received_at > ?", dayAgo).one().n) >= TEXT_DAILY_CAP) {
      return { result: "capped" };
    }
    const sender = (fields.sender || fields.sender_name || "").slice(0, 200);
    let body = (fields.text || fields.content || fields.body || "").slice(0, TEXT_BODY_MAX);
    if (SHORT_CODE.test(sender.replace(/[\s-]/g, ""))) body = "[automated short-code text; body not kept]";
    const since = new Date(Date.now() - TEXT_REPEAT_MS).toISOString();
    if (this.sql.exec("SELECT 1 FROM texts WHERE sender=? AND body=? AND received_at > ?", sender, body, since).toArray().length) {
      return { result: "repeat" };
    }
    const kept: Record<string, string> = {};
    for (const [k, v] of Object.entries(fields)) {
      if (!["text", "content", "body"].includes(k)) kept[k.slice(0, 40)] = v.slice(0, 300);
    }
    const id = newId("txt");
    this.sql.exec("INSERT INTO texts (id,sender,body,fields,received_at) VALUES (?,?,?,?,?)",
      id, sender, body, JSON.stringify(kept).slice(0, 2000), now());
    return { result: "stored", id };
  }

  // Newest first, so a full list never hides today's texts. sinceHours > 0 keeps only that window,
  // so an unattended daily run reads its own day even when nobody marks texts handled.
  // stamp=true (Duet's tool, not the Mac's check) records the read, so the Mac can see a routine ran.
  openTexts(limit: number, sinceHours = 0, stamp = false): { texts: PhoneText[]; last_text_at: string | null } {
    this.prune();
    const since = sinceHours > 0 ? new Date(Date.now() - sinceHours * 3600_000).toISOString() : "";
    const texts = this.sql.exec(
      "SELECT * FROM texts WHERE handled_at IS NULL AND received_at > ? ORDER BY received_at DESC LIMIT ?",
      since, limit).toArray() as unknown as PhoneText[];
    if (stamp) this.sql.exec("INSERT OR REPLACE INTO meta (key,value) VALUES ('texts_read', ?)", JSON.stringify(now()));
    return { texts, last_text_at: this.lastTextAt() };
  }

  // Mark by ids, or every open text from one sender, or (all=true) every open text.
  markTexts(ids: string[], sender: string, all: boolean): number {
    const at = now();
    if (all) return this.sql.exec("UPDATE texts SET handled_at=? WHERE handled_at IS NULL", at).rowsWritten;
    let n = 0;
    if (sender) n += this.sql.exec("UPDATE texts SET handled_at=? WHERE handled_at IS NULL AND sender=?", at, sender).rowsWritten;
    for (const id of ids) n += this.sql.exec("UPDATE texts SET handled_at=? WHERE handled_at IS NULL AND id=?", at, id).rowsWritten;
    return n;
  }

  // ---- sign-in lockout ----

  authLocked(): boolean {
    const since = Date.now() - AUTH_WINDOW_MS;
    this.sql.exec("DELETE FROM auth_fail WHERE at < ?", since);
    return Number(this.sql.exec("SELECT COUNT(*) AS n FROM auth_fail").one().n) >= AUTH_FAIL_LIMIT;
  }

  authFailed(): void {
    this.sql.exec("INSERT INTO auth_fail (at) VALUES (?)", Date.now());
  }
}
