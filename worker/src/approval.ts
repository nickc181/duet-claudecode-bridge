// Signed approvals (token spec v1, shared with the Mac runner).
// Duet may attach the user's own approval for one action to start_session or send_message. The Worker checks every
// field, then signs a short-lived token over it with Ed25519. The Mac verifies the token with its trusted public key
// before it treats the approval as the user's.
//   token   = b64url(payload_bytes) + "." + b64url(sig), no padding
//   sig     = Ed25519 over ASCII "duet-approval-v1." + b64url(payload_bytes)
//   payload = UTF-8 JSON {v, kid, ws, sid, mid, src, ch, act, qh, scope, iat, exp, nonce}
// Secrets: APPROVAL_SIGNING_KEY (Ed25519 private key, PKCS8 DER in base64/base64url/PEM, or a JWK with "d") and the
// var APPROVAL_KID. Without both, a call that carries an approval is refused and nothing is queued.
// The token goes to the Mac only, as approval_token / approval_quote on the claimed message. Duet sees {kid, nonce, exp}.
// Plain TypeScript with no Worker imports, so the unit tests can load this file in Node.

export const SIG_PREFIX = "duet-approval-v1.";
export const TTL_S = 1800;
const SRC_RE = /^[A-Za-z]{1,20}_[A-Za-z0-9]{10,80}$/;  // a message id, e.g. msg_01ABCDEF2345
const MAX_ACT = 500;
const MAX_QUOTE = 4000;
const MAX_SCOPE = 10;
const MAX_RULE = 300;
const MAX_CHANNEL = 100;
// Limits the Mac's verifier enforces on the fields the bridge fills in itself.
const MAX_KID = 64;
const MAX_WS = 100;
const MAX_ID = 200;
// A scope rule is Tool(arg): a tool name, then a non-empty argument in parentheses that end the rule.
const RULE_RE = /^[A-Za-z][A-Za-z0-9_]*\(.+\)$/;
const KEYS = ["source_message_id", "action", "quote", "scope", "channel"];

export class ApprovalError extends Error {}

export interface ApprovalInput {
  source_message_id: string;
  action: string;
  quote: string;
  scope: string[];
  channel: string | null;
}

export interface ApprovalPayload {
  v: 1; kid: string; ws: string; sid: string; mid: string; src: string; ch: string | null;
  act: string; qh: string; scope: string[]; iat: number; exp: number; nonce: string;
}

// Lengths count Unicode code points, as the Mac's Python len() does.
const len = (s: string) => [...s].length;
const CONTROL = /[\u0000-\u001f\u007f]/;

function text(v: unknown, key: string, max: number): string {
  if (typeof v !== "string") throw new ApprovalError(`approval.${key} must be text.`);
  if (!v.trim()) throw new ApprovalError(`approval.${key} must not be empty.`);
  if (len(v) > max) throw new ApprovalError(`approval.${key} is longer than ${max} characters.`);
  return v;
}

// Check Duet's approval object. Nothing is trimmed or rewritten: the quote is the user's verbatim words.
export function parseApproval(raw: unknown): ApprovalInput {
  if (raw === null || typeof raw !== "object" || Array.isArray(raw)) throw new ApprovalError("approval must be an object.");
  const a = raw as Record<string, unknown>;
  const extra = Object.keys(a).filter((k) => !KEYS.includes(k));
  if (extra.length) throw new ApprovalError(`approval has unknown field(s): ${extra.join(", ")}.`);
  if (typeof a.source_message_id !== "string" || !SRC_RE.test(a.source_message_id)) {
    throw new ApprovalError("approval.source_message_id must be a message id: 1 to 20 letters, an underscore, then 10 to 80 letters or digits.");
  }
  const action = text(a.action, "action", MAX_ACT);
  const quote = text(a.quote, "quote", MAX_QUOTE);
  let scope: string[] = [];
  if (a.scope !== undefined && a.scope !== null) {
    if (!Array.isArray(a.scope)) throw new ApprovalError("approval.scope must be a list of rule strings.");
    if (a.scope.length > MAX_SCOPE) throw new ApprovalError(`approval.scope has more than ${MAX_SCOPE} rules.`);
    scope = a.scope.map((r, i) => {
      const rule = text(r, `scope[${i}]`, MAX_RULE);
      if (rule.includes("*")) throw new ApprovalError(`approval.scope[${i}] contains '*'; name the exact command instead.`);
      if (CONTROL.test(rule)) throw new ApprovalError(`approval.scope[${i}] contains a line break or control character.`);
      if (!RULE_RE.test(rule)) throw new ApprovalError(`approval.scope[${i}] must look like Tool(argument), for example Bash(git push -u origin feat/x).`);
      return rule;
    });
  }
  let channel: string | null = null;
  // The channel is signed as the Mac compares it: without a leading '#', lowercased.
  if (a.channel !== undefined && a.channel !== null) {
    channel = text(a.channel, "channel", Infinity).replace(/^#/, "").toLowerCase();
    if (!channel.trim()) throw new ApprovalError("approval.channel must not be empty.");
    if (len(channel) > MAX_CHANNEL) throw new ApprovalError(`approval.channel is longer than ${MAX_CHANNEL} characters.`);
  }
  return { source_message_id: a.source_message_id, action, quote, scope, channel };
}

export const b64url = (bytes: Uint8Array): string => {
  let bin = "";
  for (const b of bytes) bin += String.fromCharCode(b);
  return btoa(bin).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
};

export const fromB64url = (s: string): Uint8Array => {
  const std = s.replace(/-/g, "+").replace(/_/g, "/");
  const bin = atob(std + "=".repeat((4 - (std.length % 4)) % 4));
  return Uint8Array.from(bin, (c) => c.charCodeAt(0));
};

async function sha256hex(s: string): Promise<string> {
  const d = new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(s)));
  return [...d].map((b) => b.toString(16).padStart(2, "0")).join("");
}

// The signing key, imported once per secret value. Errors never include the secret.
let cached: { secret: string; key: Promise<CryptoKey> } | null = null;

export function importSigningKey(secret: string): Promise<CryptoKey> {
  if (cached?.secret === secret) return cached.key;
  const key = (async () => {
    const s = secret.trim();
    try {
      if (s.startsWith("{")) {
        const jwk = JSON.parse(s) as JsonWebKey;
        if (jwk.kty !== "OKP" || jwk.crv !== "Ed25519" || !jwk.d) throw new Error("not an Ed25519 private JWK");
        return await crypto.subtle.importKey("jwk", jwk, { name: "Ed25519" }, false, ["sign"]);
      }
      const der = fromB64url(s.replace(/-----[^-]+-----/g, "").replace(/\s+/g, ""));
      return await crypto.subtle.importKey("pkcs8", der, { name: "Ed25519" }, false, ["sign"]);
    } catch {
      throw new ApprovalError("Signed approvals are misconfigured on this bridge (APPROVAL_SIGNING_KEY is not an Ed25519 private key). Nothing was queued.");
    }
  })();
  cached = { secret, key };
  key.catch(() => { if (cached?.key === key) cached = null; });
  return key;
}

// The refusal when the bridge has no key or no kid, or null when signing is set up.
export function signingRefusal(env: { APPROVAL_SIGNING_KEY?: string; APPROVAL_KID?: string }): string | null {
  if (env.APPROVAL_SIGNING_KEY?.trim() && env.APPROVAL_KID?.trim()) return null;
  return "Signed approvals are not configured on this bridge (APPROVAL_SIGNING_KEY or APPROVAL_KID is missing), so a message with an approval is refused. Nothing was queued. Send it without the approval, or ask the user to set up signing.";
}

// Mint a token for a message that already has its id and its session's id.
export async function mintApproval(key: CryptoKey, kid: string, a: ApprovalInput,
  at: { ws: string; sid: string; mid: string }, nowS = Math.floor(Date.now() / 1000)): Promise<{ token: string; payload: ApprovalPayload }> {
  // Refuse here what the Mac would refuse, so the caller gets an error instead of a silent reject.
  if (!at.ws.trim()) throw new ApprovalError("This session has no workspace, so the approval cannot be signed. Nothing was queued.");
  for (const [name, v, max] of [["APPROVAL_KID", kid, MAX_KID], ["The workspace", at.ws, MAX_WS],
    ["The session id", at.sid, MAX_ID], ["The message id", at.mid, MAX_ID]] as const) {
    if (len(v) > max) throw new ApprovalError(`${name} is longer than ${max} characters, so the approval cannot be signed. Nothing was queued.`);
  }
  const payload: ApprovalPayload = {
    v: 1, kid, ws: at.ws, sid: at.sid, mid: at.mid, src: a.source_message_id, ch: a.channel,
    act: a.action, qh: await sha256hex(a.quote), scope: a.scope,
    iat: nowS, exp: nowS + TTL_S, nonce: b64url(crypto.getRandomValues(new Uint8Array(16))),
  };
  const body = b64url(new TextEncoder().encode(JSON.stringify(payload)));
  const sig = new Uint8Array(await crypto.subtle.sign({ name: "Ed25519" }, key, new TextEncoder().encode(SIG_PREFIX + body)));
  return { token: `${body}.${b64url(sig)}`, payload };
}

// What Duet is told about a token it caused: never the token itself.
export function approvalSummary(token: string): { kid: string; nonce: string; exp: number } {
  const p = JSON.parse(new TextDecoder().decode(fromB64url(token.split(".")[0]))) as ApprovalPayload;
  return { kid: p.kid, nonce: p.nonce, exp: p.exp };
}
