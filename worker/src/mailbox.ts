// The mailbox: one SQLite Durable Object holds every job, report, session, message and check-in.
// One instance ("main") serves the whole bridge, so reads and claims never disagree.
// Live Code windows hold a WebSocket here. The socket hibernates while idle, so it costs nothing.
import { DurableObject } from "cloudflare:workers";
import { DUET, migrateReaders, pruneReaders, readMessages, unreadByReader } from "./readers";

export type JobStatus = "queued" | "running" | "done" | "failed" | "cancelled";

export interface Job {
  id: string;
  title: string;
  instructions: string;
  workspace: string;
  status: JobStatus;
  created_at: string;
  started_at: string | null;
  finished_at: string | null;
  result: string | null;
}

// A session is one Claude Code conversation that Duet can talk to.
//   live      a window the user opened with mac/duet-code; it hears Duet at once over its WebSocket
//   headless  a background `claude -p` conversation the Mac runs, one turn per batch of messages
export type SessionKind = "live" | "headless";
export type SessionMode = "read" | "work";

export interface Session {
  id: string;
  kind: SessionKind;
  name: string;
  workspace: string;
  mode: SessionMode;
  focus: string;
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
  // A signed approval (src/approval.ts) rides only on a to_code message, for the Mac. Absent on every other message.
  approval_token?: string;
  approval_quote?: string;
}

// A to_code message's own id, signed approval and verbatim quote, made before it is stored (src/mcp.ts).
export interface Signed { id: string; token: string; quote: string }

export interface Command {
  id: string;
  kind: "open_on_mac";
  session_id: string;
  created_at: string;
}

export interface Report {
  id: string;
  title: string;
  body: string;
  sender: string;
  created_at: string;
  read_at: string | null;
}

// Tool results stay well under Claude Code's 25k-token cap.
export const MAX_TEXT = 60_000;
// A job or turn that runs longer than this without a finish is marked failed.
const STALE_RUNNING_MS = 2 * 60 * 60 * 1000;
// Duet may hold a call open this long while it waits for Code to answer.
export const MAX_WAIT_MS = 45_000;
// A window pings every 30 seconds. A socket silent for longer than this is a dead window's leftover.
const FRESH_MS = 90_000;
// A live session with no fresh socket for this long is ended. Long enough for a night's sleep of the Mac.
const LIVE_GONE_MS = 12 * 60 * 60 * 1000;
// Sign-in lockout: this many wrong passphrases inside the window locks sign-in.
const AUTH_FAIL_LIMIT = 5;
const AUTH_WINDOW_MS = 15 * 60 * 1000;
// Finished jobs, read reports and messages, taken commands and ended sessions are kept this long.
const KEEP_MS = 30 * 24 * 60 * 60 * 1000;
const PRUNE_EVERY_MS = 60 * 60 * 1000;

const now = () => new Date().toISOString();
const clip = (s: string) => (s.length > MAX_TEXT ? s.slice(0, MAX_TEXT) + "\n[truncated]" : s);

export function newId(prefix: string): string {
  const rand = crypto.getRandomValues(new Uint8Array(3));
  const hex = [...rand].map((b) => b.toString(16).padStart(2, "0")).join("");
  return `${prefix}-${Date.now().toString(36)}-${hex}`;
}

// A stored message without the approval columns when it has no approval, so every unsigned message keeps its old shape.
function bare<T extends Partial<Message>>(m: T): T {
  if (!m) return m;
  const { approval_token, approval_quote, ...rest } = m;
  return (approval_token ? { ...rest, approval_token, approval_quote } : rest) as T;
}

export class Mailbox extends DurableObject {
  private sql: SqlStorage;
  // Duet calls that are waiting for Code to answer. In memory only: a restart just ends the wait early.
  private waiters = new Set<() => void>();

  constructor(ctx: DurableObjectState, env: unknown) {
    super(ctx, env as never);
    this.sql = ctx.storage.sql;
    // Windows ping every 30 seconds. Cloudflare answers this itself, so the ping does not wake the mailbox.
    ctx.setWebSocketAutoResponse(new WebSocketRequestResponsePair("ping", "pong"));
    this.sql.exec(`
      CREATE TABLE IF NOT EXISTS jobs (
        id TEXT PRIMARY KEY, title TEXT NOT NULL, instructions TEXT NOT NULL,
        workspace TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL,
        started_at TEXT, finished_at TEXT, result TEXT);
      CREATE TABLE IF NOT EXISTS reports (
        id TEXT PRIMARY KEY, title TEXT NOT NULL, body TEXT NOT NULL,
        sender TEXT NOT NULL, created_at TEXT NOT NULL, read_at TEXT);
      CREATE TABLE IF NOT EXISTS sessions (
        id TEXT PRIMARY KEY, kind TEXT NOT NULL, name TEXT NOT NULL, workspace TEXT NOT NULL,
        mode TEXT NOT NULL, focus TEXT NOT NULL DEFAULT '', status TEXT NOT NULL, claude_id TEXT,
        turns INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, last_seen TEXT NOT NULL, busy_since TEXT);
      CREATE TABLE IF NOT EXISTS messages (
        id TEXT PRIMARY KEY, session_id TEXT, dir TEXT NOT NULL, body TEXT NOT NULL,
        created_at TEXT NOT NULL, taken_at TEXT, read_at TEXT);
      CREATE INDEX IF NOT EXISTS messages_open ON messages (dir, session_id, taken_at, read_at);
      -- Each Mac poll looks for open or unread messages by direction. Without these, it reads every message kept
      -- for 30 days (2026-12-16: 90% of the free 5M rows_read a day). test/read-plan.mjs checks the plan.
      CREATE INDEX IF NOT EXISTS messages_to_code ON messages (dir, taken_at, created_at);
      CREATE INDEX IF NOT EXISTS messages_to_duet ON messages (dir, read_at, created_at);
      CREATE TABLE IF NOT EXISTS commands (
        id TEXT PRIMARY KEY, kind TEXT NOT NULL, session_id TEXT NOT NULL,
        created_at TEXT NOT NULL, taken_at TEXT);
      CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
      CREATE TABLE IF NOT EXISTS auth_fail (at INTEGER NOT NULL);
      CREATE INDEX IF NOT EXISTS jobs_status ON jobs (status, created_at);
      CREATE INDEX IF NOT EXISTS sessions_status ON sessions (status, kind);
      CREATE INDEX IF NOT EXISTS commands_open ON commands (taken_at, created_at);
      CREATE TABLE IF NOT EXISTS requests (id TEXT PRIMARY KEY, result_id TEXT NOT NULL, created_at TEXT NOT NULL);
    `);
    migrateReaders(this.sql);
    // Signed approvals: two nullable columns on messages; old rows keep NULL.
    const cols = this.sql.exec("SELECT name FROM pragma_table_info('messages')").toArray().map((r) => String(r.name));
    if (!cols.includes("approval_token")) this.sql.exec("ALTER TABLE messages ADD COLUMN approval_token TEXT");
    if (!cols.includes("approval_quote")) this.sql.exec("ALTER TABLE messages ADD COLUMN approval_quote TEXT");
  }

  // The Mac asks for work every poll_secs. Without the indexes above and this trim, every ask read every old row
  // (it used most of the free plan's 5M rows_read a day). Finished rows older than KEEP_MS go; open or unread rows stay.
  // Cloudflare restarts the mailbox between most polls, so the last prune time lives in meta, not only in memory.
  // With memory alone, every poll pruned and read every kept row (about 1,100 rows a poll on a busy mailbox).
  private lastPrune = 0;
  private prune(): void {
    if (Date.now() - this.lastPrune < PRUNE_EVERY_MS) return;
    const saved = this.sql.exec("SELECT value FROM meta WHERE key='pruned'").toArray()[0];
    this.lastPrune = saved ? Number(saved.value) : 0;
    if (Date.now() - this.lastPrune < PRUNE_EVERY_MS) return;
    this.lastPrune = Date.now();
    this.sql.exec("INSERT OR REPLACE INTO meta (key,value) VALUES ('pruned',?)", String(this.lastPrune));
    const cutoff = new Date(Date.now() - KEEP_MS).toISOString();
    this.sql.exec("DELETE FROM jobs WHERE status IN ('done','failed','cancelled') AND created_at < ?", cutoff);
    this.sql.exec("DELETE FROM reports WHERE read_at IS NOT NULL AND created_at < ?", cutoff);
    this.sql.exec(
      `DELETE FROM messages WHERE created_at < ? AND
       ((dir='to_code' AND taken_at IS NOT NULL) OR (dir='to_duet' AND read_at IS NOT NULL))`, cutoff);
    this.sql.exec("DELETE FROM commands WHERE taken_at IS NOT NULL AND created_at < ?", cutoff);
    this.sql.exec("DELETE FROM requests WHERE created_at < ?", cutoff);
    pruneReaders(this.sql);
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

  // ---- jobs ----

  addJob(title: string, instructions: string, workspace: string, requestId = ""): Job & { repeat?: true } {
    const key = requestId ? `job:${requestId}` : null;
    const prior = this.earlier(key);
    const old = prior ? this.getJob(prior) : null;
    if (old) return { ...old, repeat: true };
    const job: Job = {
      id: newId("job"), title: clip(title).slice(0, 200), instructions: clip(instructions),
      workspace, status: "queued", created_at: now(), started_at: null, finished_at: null, result: null,
    };
    this.sql.exec(
      "INSERT INTO jobs (id,title,instructions,workspace,status,created_at) VALUES (?,?,?,?,?,?)",
      job.id, job.title, job.instructions, job.workspace, job.status, job.created_at,
    );
    this.remember(key, job.id);
    return job;
  }

  getJob(id: string): Job | null {
    return (this.sql.exec("SELECT * FROM jobs WHERE id = ?", id).toArray()[0] as unknown as Job) ?? null;
  }

  listJobs(status: JobStatus | "all", limit: number): Job[] {
    this.expireStale();
    const rows = status === "all"
      ? this.sql.exec("SELECT * FROM jobs ORDER BY created_at DESC LIMIT ?", limit)
      : this.sql.exec("SELECT * FROM jobs WHERE status = ? ORDER BY created_at DESC LIMIT ?", status, limit);
    return rows.toArray() as unknown as Job[];
  }

  cancelJob(id: string): Job | null {
    this.sql.exec(
      "UPDATE jobs SET status='cancelled', finished_at=? WHERE id=? AND status='queued'", now(), id);
    return this.getJob(id);
  }

  // The Mac takes the oldest queued job. One SQL statement, so two checkers cannot take the same job.
  // The check-in is recorded by the caller (POST work / POST claim), so it keeps the runner's slots.
  claimJob(): Job | null {
    this.expireStale();
    const row = this.sql.exec(
      `UPDATE jobs SET status='running', started_at=?
       WHERE id = (SELECT id FROM jobs WHERE status='queued' ORDER BY created_at LIMIT 1)
       RETURNING *`, now()).toArray()[0];
    return (row as unknown as Job) ?? null;
  }

  finishJob(id: string, ok: boolean, result: string): Job | null {
    this.sql.exec(
      "UPDATE jobs SET status=?, finished_at=?, result=? WHERE id=? AND status='running'",
      ok ? "done" : "failed", now(), clip(result), id);
    return this.getJob(id);
  }

  private expireStale(): void {
    const cutoff = new Date(Date.now() - STALE_RUNNING_MS).toISOString();
    this.sql.exec(
      `UPDATE jobs SET status='failed', finished_at=?, result='The Mac did not finish this job within 2 hours.'
       WHERE status='running' AND started_at < ?`, now(), cutoff);
  }

  // ---- reports ----

  addReport(title: string, body: string, sender: string): Report {
    const r: Report = {
      id: newId("rep"), title: clip(title).slice(0, 200), body: clip(body),
      sender: sender.slice(0, 60) || "claude", created_at: now(), read_at: null,
    };
    this.sql.exec(
      "INSERT INTO reports (id,title,body,sender,created_at) VALUES (?,?,?,?,?)",
      r.id, r.title, r.body, r.sender, r.created_at);
    return r;
  }

  readReports(unreadOnly: boolean, limit: number, markRead: boolean): Report[] {
    const rows = (unreadOnly
      ? this.sql.exec("SELECT * FROM reports WHERE read_at IS NULL ORDER BY created_at LIMIT ?", limit)
      : this.sql.exec("SELECT * FROM reports ORDER BY created_at DESC LIMIT ?", limit)
    ).toArray() as unknown as Report[];
    if (markRead) {
      const at = now();
      for (const r of rows) {
        if (!r.read_at) this.sql.exec("UPDATE reports SET read_at=? WHERE id=?", at, r.id);
      }
    }
    return rows;
  }

  // ---- sessions ----

  getSession(id: string): Session | null {
    return (this.sql.exec("SELECT * FROM sessions WHERE id = ?", id).toArray()[0] as unknown as Session) ?? null;
  }

  // A live window says hello. With a known id (a window opened by open_on_mac, or a reconnect), it takes over
  // that session. An ended session stays ended: the window gets a new one.
  registerLive(id: string | null, name: string, workspace: string, focus: string): Session {
    const existing = id ? this.getSession(id) : null;
    if (existing && existing.status !== "ended") {
      this.sql.exec(
        "UPDATE sessions SET kind='live', status='open', busy_since=NULL, last_seen=?, name=?, focus=? WHERE id=?",
        now(), name.slice(0, 80) || existing.name, focus.slice(0, 300) || existing.focus, existing.id);
      return this.getSession(existing.id)!;
    }
    const s: Session = {
      id: newId("ses"), kind: "live", name: name.slice(0, 80) || "Code window", workspace: workspace.slice(0, 200),
      mode: "work", focus: focus.slice(0, 300), status: "open", claude_id: null, turns: 0,
      created_at: now(), last_seen: now(), busy_since: null,
    };
    this.insertSession(s);
    return s;
  }

  // sessionId and signed are given when the first message carries an approval: the token names both ids.
  startHeadless(name: string, workspace: string, mode: SessionMode, firstMessage: string, requestId = "",
    sessionId?: string, signed?: Signed):
    { session: Session; message: Message; repeat?: true } {
    const key = requestId ? `ses:${requestId}` : null;
    const prior = this.earlier(key);
    const old = prior ? this.getSession(prior) : null;
    if (old) {
      const first = this.sql.exec(
        "SELECT * FROM messages WHERE session_id=? AND dir='to_code' ORDER BY created_at LIMIT 1", old.id).toArray()[0] as unknown as Message;
      return { session: old, message: bare(first), repeat: true };
    }
    const s: Session = {
      id: sessionId || newId("ses"), kind: "headless", name: name.slice(0, 80) || "Duet session", workspace,
      mode, focus: "", status: "open", claude_id: crypto.randomUUID(), turns: 0,
      created_at: now(), last_seen: now(), busy_since: null,
    };
    this.insertSession(s);
    this.remember(key, s.id);
    return { session: s, message: this.sendToCode(s.id, firstMessage, "", signed) };
  }

  private insertSession(s: Session): void {
    this.sql.exec(
      `INSERT INTO sessions (id,kind,name,workspace,mode,focus,status,claude_id,turns,created_at,last_seen)
       VALUES (?,?,?,?,?,?,?,?,?,?,?)`,
      s.id, s.kind, s.name, s.workspace, s.mode, s.focus, s.status, s.claude_id, s.turns, s.created_at, s.last_seen);
  }

  setFocus(id: string, focus: string): Session | null {
    this.sql.exec("UPDATE sessions SET focus=?, last_seen=? WHERE id=?", focus.slice(0, 300), now(), id);
    return this.getSession(id);
  }

  endSession(id: string): Session | null {
    this.sql.exec("UPDATE sessions SET status='ended' WHERE id=?", id);
    // Undelivered messages to an ended session would never be read.
    this.sql.exec("UPDATE messages SET taken_at=? WHERE session_id=? AND dir='to_code' AND taken_at IS NULL", now(), id);
    for (const ws of this.ctx.getWebSockets(id)) {
      try { ws.close(1000, "session ended"); } catch { /* already closed */ }
    }
    return this.getSession(id);
  }

  // `connected` is the truth for a live window: it is true only while a socket is open and still pinging.
  listSessions(includeEnded: boolean, limit: number) {
    this.expireBusy();
    // A window that crashed never says goodbye. A fresh socket keeps last_seen current; with none for 12 hours, end it.
    const goneBefore = new Date(Date.now() - LIVE_GONE_MS).toISOString();
    for (const r of this.sql.exec("SELECT id, last_seen FROM sessions WHERE kind='live' AND status!='ended'").toArray()) {
      const id = String(r.id);
      if (this.freshSockets(id).length) this.sql.exec("UPDATE sessions SET last_seen=? WHERE id=?", now(), id);
      else if (String(r.last_seen) < goneBefore) this.endSession(id);
    }
    const rows = (includeEnded
      ? this.sql.exec("SELECT * FROM sessions ORDER BY last_seen DESC LIMIT ?", limit)
      : this.sql.exec("SELECT * FROM sessions WHERE status != 'ended' ORDER BY last_seen DESC LIMIT ?", limit)
    ).toArray() as unknown as Session[];
    return rows.map((s) => ({
      ...s,
      connected: s.kind === "live" ? this.freshSockets(s.id).length > 0 : null,
      waiting_for_code: Number(this.sql.exec(
        "SELECT COUNT(*) AS n FROM messages WHERE session_id=? AND dir='to_code' AND taken_at IS NULL", s.id).one().n),
    }));
  }

  // ---- messages ----

  sendToCode(sessionId: string, body: string, requestId = "", signed?: Signed): Message & { repeat?: true } {
    const key = requestId ? `msg:${sessionId}:${requestId}` : null;
    const prior = this.earlier(key);
    const old = prior ? this.getMessage(prior) : null;
    if (old) return { ...bare(old), repeat: true };
    const m = this.insertMessage(sessionId, "to_code", body, signed);
    this.remember(key, m.id);
    this.sql.exec("UPDATE sessions SET last_seen=? WHERE id=?", now(), sessionId);
    this.pushToWindow(sessionId);
    return m;
  }

  sendToDuet(sessionId: string | null, body: string): Message {
    const m = this.insertMessage(sessionId, "to_duet", body);
    if (sessionId) this.sql.exec("UPDATE sessions SET last_seen=? WHERE id=?", now(), sessionId);
    for (const wake of [...this.waiters]) wake();
    return m;
  }

  private insertMessage(sessionId: string | null, dir: Message["dir"], body: string, signed?: Signed): Message {
    const m: Message = {
      id: signed?.id || newId("msg"), session_id: sessionId, dir, body: clip(body), created_at: now(), taken_at: null, read_at: null,
      ...(signed ? { approval_token: signed.token, approval_quote: signed.quote } : {}),
    };
    this.sql.exec(
      "INSERT INTO messages (id,session_id,dir,body,created_at,approval_token,approval_quote) VALUES (?,?,?,?,?,?,?)",
      m.id, m.session_id, m.dir, m.body, m.created_at, signed?.token ?? null, signed?.quote ?? null);
    return m;
  }

  // Messages from Code to Duet, as one reader sees them (src/readers.ts). sessionId null means every session plus the
  // general inbox. reader "duet" with unreadOnly is exactly the old behaviour.
  readForDuet(sessionId: string | null, markRead: boolean, limit: number, reader = DUET, unreadOnly = true): Message[] {
    return readMessages(this.sql, { reader, sessionId, unreadOnly, markRead, limit },
      (title, body) => this.addReport(title, body, "duet-bridge").id) as unknown as Message[];
  }

  // Hold Duet's call until Code answers or the time runs out, then read.
  async waitForDuet(sessionId: string | null, ms: number, markRead: boolean, limit: number,
    reader = DUET, unreadOnly = true): Promise<Message[]> {
    const deadline = Date.now() + Math.min(Math.max(ms, 0), MAX_WAIT_MS);
    for (;;) {
      const rows = this.readForDuet(sessionId, markRead, limit, reader, unreadOnly);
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
  // allowWork=false (the Mac's work slots are full) skips work-mode sessions; read turns are still handed out.
  claimTurn(allowWork = true): { session: Session; messages: Message[] } | null {
    this.prune();
    this.expireBusy();
    const row = this.sql.exec(
      `UPDATE sessions SET status='busy', busy_since=?, last_seen=?
       WHERE id = (
         SELECT s.id FROM sessions s JOIN messages m ON m.session_id = s.id
         WHERE s.kind='headless' AND s.status='open' AND m.dir='to_code' AND m.taken_at IS NULL
           AND (? OR s.mode != 'work')
         ORDER BY m.created_at LIMIT 1)
       RETURNING *`, now(), now(), allowWork ? 1 : 0).toArray()[0] as unknown as Session | undefined;
    if (!row) return null;
    const messages = this.sql.exec(
      "UPDATE messages SET taken_at=? WHERE session_id=? AND dir='to_code' AND taken_at IS NULL RETURNING *",
      now(), row.id).toArray().map((r) => bare(r as unknown as Message));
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

  expireBusy(): void {
    const cutoff = new Date(Date.now() - STALE_RUNNING_MS).toISOString();
    const stuck = this.sql.exec(
      "UPDATE sessions SET status='open', busy_since=NULL WHERE status='busy' AND busy_since < ? RETURNING id", cutoff).toArray();
    for (const r of stuck) this.sendToDuet(String(r.id), "The Mac did not finish this turn within 2 hours.");
  }

  // ---- commands for the Mac ----

  addCommand(kind: Command["kind"], sessionId: string): Command {
    const c: Command = { id: newId("cmd"), kind, session_id: sessionId, created_at: now() };
    this.sql.exec("INSERT INTO commands (id,kind,session_id,created_at) VALUES (?,?,?,?)", c.id, c.kind, c.session_id, c.created_at);
    return c;
  }

  claimCommand(): (Command & { session: Session | null }) | null {
    const row = this.sql.exec(
      `UPDATE commands SET taken_at=? WHERE id = (SELECT id FROM commands WHERE taken_at IS NULL ORDER BY created_at LIMIT 1)
       RETURNING id, kind, session_id, created_at`, now()).toArray()[0] as unknown as Command | undefined;
    return row ? { ...row, session: this.getSession(row.session_id) } : null;
  }

  // ---- live windows (WebSocket) ----

  // The Worker checks the bearer token before it forwards the upgrade here.
  async fetch(request: Request): Promise<Response> {
    if (request.headers.get("Upgrade") !== "websocket") return new Response("expected a WebSocket", { status: 426 });
    const sessionId = new URL(request.url).searchParams.get("session") ?? "";
    const s = this.getSession(sessionId);
    if (!s || s.kind !== "live" || s.status === "ended") return new Response("no such live session", { status: 404 });
    const pair = new WebSocketPair();
    this.ctx.acceptWebSocket(pair[1], [sessionId]);
    pair[1].serializeAttachment({ heard: Date.now() });
    this.sql.exec("UPDATE sessions SET last_seen=? WHERE id=?", now(), sessionId);
    this.pushToWindow(sessionId, pair[1]);
    return new Response(null, { status: 101, webSocket: pair[0] });
  }

  // The sockets that heard from their window in the last 90 seconds. Cloudflare answers the pings without waking
  // the mailbox, so the last ping time comes from Cloudflare; the last real frame comes from the attachment.
  // A silent socket is closed, so a dead window stops counting as connected.
  private freshSockets(tag?: string): WebSocket[] {
    const fresh: WebSocket[] = [];
    for (const ws of tag ? this.ctx.getWebSockets(tag) : this.ctx.getWebSockets()) {
      const pinged = this.ctx.getWebSocketAutoResponseTimestamp(ws)?.getTime() ?? 0;
      const heard = Number((ws.deserializeAttachment() as { heard?: number } | null)?.heard ?? 0);
      if (Date.now() - Math.max(pinged, heard) < FRESH_MS) fresh.push(ws);
      else try { ws.close(1000, "silent too long"); } catch { /* already closed */ }
    }
    return fresh;
  }

  // Send every undelivered message. The window acks each one; anything not acked is sent again on reconnect.
  private pushToWindow(sessionId: string, only?: WebSocket): void {
    const sockets = only ? [only] : this.freshSockets(sessionId);
    if (!sockets.length) return;
    const rows = this.sql.exec(
      "SELECT id, body, created_at, approval_token, approval_quote FROM messages WHERE session_id=? AND dir='to_code' AND taken_at IS NULL ORDER BY created_at",
      sessionId).toArray();
    for (const r of rows) {
      const frame = JSON.stringify({ type: "message", ...bare(r as unknown as Message) });
      for (const ws of sockets) {
        try { ws.send(frame); } catch { /* a closing socket; the message stays queued */ }
      }
    }
  }

  async webSocketMessage(ws: WebSocket, data: string | ArrayBuffer): Promise<void> {
    const [sessionId] = this.ctx.getTags(ws);
    ws.serializeAttachment({ heard: Date.now() });
    let msg: { type?: string; id?: string };
    try { msg = JSON.parse(typeof data === "string" ? data : new TextDecoder().decode(data)); } catch { return; }
    if (msg.type === "ack" && typeof msg.id === "string") {
      this.sql.exec(
        "UPDATE messages SET taken_at=? WHERE id=? AND session_id=? AND taken_at IS NULL", now(), msg.id, sessionId);
    }
    this.sql.exec("UPDATE sessions SET last_seen=? WHERE id=?", now(), sessionId);
  }

  // "window closed" is the channel's goodbye. It goes on the open line, so it arrives even when the window
  // dies before the channel can make its end call. Any other close (a network drop) keeps the session for a reconnect.
  async webSocketClose(ws: WebSocket, code: number, reason: string): Promise<void> {
    try { ws.close(code === 1005 || code === 1006 ? 1000 : code, "closing"); } catch { /* already closed */ }
    const [sessionId] = this.ctx.getTags(ws);
    if (reason === "window closed" && sessionId) this.endSession(sessionId);
  }

  // ---- status ----

  // Every poll from the Mac, busy or not, so a Mac whose slots are all full still shows as alive.
  // slots is the runner's own summary ({busy, max, work_busy, work_max, sessions}); an older runner sends none.
  checkIn(host: string, slots?: unknown): void {
    const keep = slots !== null && typeof slots === "object" && JSON.stringify(slots).length <= 4000;  // never store junk
    this.sql.exec(
      "INSERT INTO meta (key,value) VALUES ('checkin',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
      JSON.stringify({ at: now(), host: host.slice(0, 80), ...(keep ? { slots } : {}) }));
  }

  // One round trip per poll: the check-in, then free sessions whose turn the Mac never finished.
  poll(host: string, slots?: unknown): void {
    this.checkIn(host, slots);
    this.expireBusy();
  }

  status() {
    this.expireStale();
    const counts: Record<string, number> = {};
    for (const r of this.sql.exec("SELECT status, COUNT(*) AS n FROM jobs GROUP BY status").toArray()) {
      counts[String(r.status)] = Number(r.n);
    }
    const unread = Number(this.sql.exec("SELECT COUNT(*) AS n FROM reports WHERE read_at IS NULL").one().n);
    // unread_messages is Duet's count, as before; the breakdown shows every reader that has read anything.
    const byReader = unreadByReader(this.sql);
    const raw = this.sql.exec("SELECT value FROM meta WHERE key='checkin'").toArray()[0];
    const checkin = raw ? JSON.parse(String(raw.value)) : null;
    return {
      jobs: counts, unread_reports: unread, unread_messages: byReader[DUET], unread_messages_by_reader: byReader,
      live_windows: this.freshSockets().length, last_mac_checkin: checkin,
    };
  }

  // ---- backup ----

  // Every table, read only, plus a point-in-time-recovery bookmark for this moment (restorable for 30 days).
  async exportAll() {
    const tables: Record<string, unknown[]> = {};
    for (const t of this.sql.exec("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE '\\_%' ESCAPE '\\'").toArray()) {
      tables[String(t.name)] = this.sql.exec(`SELECT * FROM "${String(t.name)}" ORDER BY rowid`).toArray();
    }
    const counts = Object.fromEntries(Object.entries(tables).map(([k, v]) => [k, v.length]));
    return { at: now(), bookmark: await this.ctx.storage.getCurrentBookmark(), counts, tables };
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
