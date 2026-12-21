// Multi-machine routing (docs/MULTI-MACHINE.md). Pure: the Mailbox reads the rows, this decides. Plain TS, so
// test/routing.test.mjs loads it in Node.

// A runner seen within this long is live (it polls every poll_secs, 30 by default, busy or not).
export const LIVE_MS = 90_000;
// Silent this long: marked down once; its unstarted sessions are freed, the rest orphaned, its running turns failed.
export const DOWN_MS = 180_000;
// A pending turn older than this may go to any eligible runner, not only the best (an idle runner polls every 30 s).
export const STEAL_MS = 45_000;
// A runner that released a new session's turn is skipped for that session this long, so another runner gets it.
export const AVOID_MS = 120_000;
export const DEFAULT_RUNNER = "default";

export function multiOn(v: string | undefined): boolean {
  return /^(1|true|on|yes)$/i.test((v ?? "").trim());
}

// A runner id from the body, else the header, else "default". Short and plain, so it is safe in logs and reports.
export function runnerId(...candidates: unknown[]): string {
  for (const c of candidates) {
    if (typeof c !== "string") continue;
    const id = c.trim().replace(/[^A-Za-z0-9._-]/g, "").slice(0, 60);
    if (id) return id;
  }
  return DEFAULT_RUNNER;
}

export interface RunnerInfo {
  id: string;
  host: string;
  sha: string;
  free_pct: number | null;
  min_free_pct: number | null;
  workspaces: string[] | null;  // null: an older runner that does not say; it is taken to serve every workspace
  turns: boolean;               // its own answer on the last poll: may it take a turn, and a work turn
  work_turns: boolean;
  busy: number;
  max: number;
  work_busy: number;
  work_max: number;
  instance?: string;            // a nonce per runner process: two live processes with one id alternate it
  flips?: number[];             // when the instance changed, within LIVE_MS (Mailbox bookkeeping)
  duplicate_reported?: number;
}

const num = (v: unknown, d: number) => (typeof v === "number" && Number.isFinite(v) ? v : d);
const numOrNull = (v: unknown) => (typeof v === "number" && Number.isFinite(v) ? v : null);
const str = (v: unknown, n: number) => (typeof v === "string" ? v.slice(0, n) : "");

// The registry row a POST work body makes: { turns, work_turns, slots, runner: {host, sha, free_pct, ...} }.
export function infoFrom(id: string, host: string, body: Record<string, unknown>): RunnerInfo {
  const r = (body.runner && typeof body.runner === "object" ? body.runner : {}) as Record<string, unknown>;
  const s = (body.slots && typeof body.slots === "object" ? body.slots : {}) as Record<string, unknown>;
  const ws = Array.isArray(r.workspaces)
    ? r.workspaces.filter((w): w is string => typeof w === "string").slice(0, 100).map((w) => w.slice(0, 200))
    : null;
  return {
    id, host: str(r.host, 80) || host.slice(0, 80), sha: str(r.sha, 40),
    free_pct: numOrNull(r.free_pct), min_free_pct: numOrNull(r.min_free_pct), workspaces: ws,
    turns: body.turns !== false, work_turns: body.turns !== false && body.work_turns !== false,
    busy: num(s.busy, 0), max: Math.max(num(s.max, 1), 1), work_busy: num(s.work_busy, 0), work_max: num(s.work_max, 1),
    instance: str(r.instance, 64),
  };
}

export const serves = (r: RunnerInfo, workspace: string) => !r.workspaces || r.workspaces.includes(workspace);

// Could r take this turn now, by what it last told us?
export function eligible(r: RunnerInfo, workspace: string, work: boolean): boolean {
  if (!serves(r, workspace) || !r.turns || r.busy >= r.max) return false;
  if (!work) return true;
  if (!r.work_turns || r.work_busy >= r.work_max) return false;
  return r.free_pct === null || r.min_free_pct === null || r.free_pct >= r.min_free_pct;
}

// Least busy first, then most free memory, then id.
export function better(a: RunnerInfo, b: RunnerInfo): number {
  return a.busy / a.max - b.busy / b.max || (b.free_pct ?? -1) - (a.free_pct ?? -1) || (a.id < b.id ? -1 : a.id > b.id ? 1 : 0);
}

export interface Route { runner: string | null; orphaned_at: string | null; avoid: string | null; avoid_until: number | null }
export interface Pending { workspace: string; mode: string; turns: number; pending_since: number }

// May runner `me` (which just checked in and said yes to this kind of turn) take this pending turn?
// `others` are the other live runners. `home` (MULTI_RUNNER_HOME) owns sessions with history from before routing.
export function mayTake(me: RunnerInfo, others: RunnerInfo[], p: Pending, route: Route | null, now: number, home = ""): boolean {
  if (route?.runner) return route.runner === me.id;  // sticky: the conversation lives on that runner
  if (p.turns > 0) return !home || me.id === home;     // history but no binding: a session from before routing
  const avoid = route?.avoid && now < (route.avoid_until ?? 0) ? route.avoid : null;  // it released this one
  if (avoid === me.id) return false;
  others = others.filter((r) => r.id !== avoid);
  const live = [me, ...others];
  if (!live.some((r) => serves(r, p.workspace))) return true;  // nobody has the folder: as before, the runner says so
  if (!serves(me, p.workspace)) return false;
  if (now - p.pending_since >= STEAL_MS) return true;         // the best one did not come for it: anyone eligible may
  const work = p.mode === "work";
  const best = [me, ...others.filter((r) => eligible(r, p.workspace, work))].sort(better)[0];
  return best.id === me.id;
}

// Optional per-runner tokens: RUNNER_TOKENS is a secret holding JSON {"<runner_id>": "<sha256 hex of its token>"}.
// The runner a token belongs to, or null. Hashes only, so the secret never holds a usable token.
export async function runnerForToken(token: string, tokens: string | undefined): Promise<string | null> {
  if (!token || !tokens) return null;
  let map: Record<string, unknown>;
  try { map = JSON.parse(tokens); } catch { return null; }
  if (!map || typeof map !== "object") return null;
  const hex = [...new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(token)))]
    .map((b) => b.toString(16).padStart(2, "0")).join("");
  let found: string | null = null;
  for (const [id, want] of Object.entries(map)) {
    if (typeof want !== "string" || want.length !== hex.length) continue;
    let diff = 0;
    for (let i = 0; i < hex.length; i++) diff |= hex.charCodeAt(i) ^ want.toLowerCase().charCodeAt(i);  // every entry, every char
    if (diff === 0 && found === null) found = runnerId(id);
  }
  return found;
}
