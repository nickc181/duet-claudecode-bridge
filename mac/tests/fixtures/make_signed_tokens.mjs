// Writes signed_tokens.json: approval tokens (token spec v1, see docs/SIGNED-APPROVALS.md) signed with a
// THROWAWAY Ed25519 key made fresh on every run with WebCrypto, the same API the Worker uses. Only the public key is
// written; the private key never leaves this process. kid "test-throwaway": the runner refuses it unless
// DUET_BRIDGE_TEST=1. Doubles as the WebCrypto <-> Python (ed25519_verify.py) cross-check.
//
// Run (node 24): node mac/tests/fixtures/make_signed_tokens.mjs
import { writeFileSync } from "node:fs";
import { createHash } from "node:crypto";

const NOW = 1797811200; // fixed clock for the tests (2026-12-21T00:00:00Z)
const KID = "test-throwaway";
const QUOTE = "Yes, go ahead: push feat/x and open the PR.";
const SANDBOXED_QUOTE = "Yes, run that migration.";

const b64u = (buf) => Buffer.from(buf).toString("base64url");
const sha256hex = (s) => createHash("sha256").update(Buffer.from(s, "utf8")).digest("hex");
const nonce = () => b64u(crypto.getRandomValues(new Uint8Array(16)));

const keys = await crypto.subtle.generateKey({ name: "Ed25519" }, true, ["sign", "verify"]);
const publicKey = b64u(await crypto.subtle.exportKey("raw", keys.publicKey));

async function sign(payloadPart, prefix = "duet-approval-v1.") {
  const sig = await crypto.subtle.sign({ name: "Ed25519" }, keys.privateKey, Buffer.from(prefix + payloadPart, "ascii"));
  return b64u(sig);
}

async function token(payload, opts = {}) {
  const part = b64u(Buffer.from(JSON.stringify(payload), "utf8"));
  const sig = await sign(part, opts.prefix);
  return `${part}.${sig}`;
}

const EX = { ws: "example", sid: "ses-test-example", mid: "msg-test-1", quote: QUOTE };
const SBX = { ws: "sandboxed", sid: "ses-test-sandboxed", mid: "msg-test-2", quote: SANDBOXED_QUOTE };

function payload(ctx, over = {}) {
  return {
    v: 1, kid: KID, ws: ctx.ws, sid: ctx.sid, mid: ctx.mid, src: "cmsg_0123456789abcdefXYZ",
    ch: ctx.ws === "sandboxed" ? "team-approvals" : null, act: "push feat/x and open a PR",
    qh: sha256hex(ctx.quote), scope: [], iat: NOW - 10, exp: NOW - 10 + 1800, nonce: nonce(), ...over,
  };
}

const cases = [];
async function add(name, ctx, expect, over = {}, opts = {}) {
  let t = await token(payload(ctx, over), opts);
  if (opts.mutate) t = opts.mutate(t);
  cases.push({ name, token: t, expect, ctx });
}

await add("ok", EX, "ok");
await add("ok_scope", EX, "ok", { scope: ["Bash(gh release create v1.0.0)", "Edit(/tmp/approved-file.txt)"] });
await add("ok_sandboxed", SBX, "ok", { act: "run the migration" });
await add("ok_sandboxed_scope", SBX, "ok", { scope: ["Bash(make migrate-dev)"] });
await add("bad_signature_flipped_bit", EX, "bad signature", {}, {
  mutate: (t) => { const [a, s] = t.split("."); const b = Buffer.from(s, "base64url"); b[5] ^= 1; return `${a}.${b64u(b)}`; },
});
await add("bad_signature_tampered_payload", EX, "bad signature", {}, {
  mutate: (t) => {
    const [a, s] = t.split(".");
    const p = JSON.parse(Buffer.from(a, "base64url").toString("utf8"));
    p.act = "delete everything";
    return `${b64u(Buffer.from(JSON.stringify(p), "utf8"))}.${s}`;
  },
});
await add("bad_signature_no_domain_prefix", EX, "bad signature", {}, { prefix: "" });
await add("kid_unknown", EX, "kid unknown", { kid: "some-other-key" });
await add("version", EX, "version", { v: 2 });
await add("lifetime", EX, "lifetime over 1800 s", { iat: NOW - 10, exp: NOW - 10 + 1801 });
await add("expired", EX, "expired", { iat: NOW - 4000, exp: NOW - 4000 + 1800 });
await add("future", EX, "issued in the future", { iat: NOW + 120, exp: NOW + 120 + 600 });
await add("channel", SBX, "channel not allowed", { ch: "general" });
await add("channel_null_where_required", SBX, "channel not allowed", { ch: null });
await add("scope_wildcard", EX, "scope wildcard", { scope: ["Bash(git push origin *)"] });
await add("scope_denied", SBX, "scope denied", { scope: ["Bash(make migrate-dev)", "Bash(npx wrangler deploy)"] });
await add("scope_denied_default", EX, "scope denied", { scope: ["Bash(git push origin main)"] });
await add("format_src", EX, "format", { src: "cmsg_short" });
await add("format_src_prefix", EX, "format", { src: "msg_0123456789abcdefXYZ" });
await add("format_scope_count", EX, "format", { scope: Array.from({ length: 11 }, (_, i) => `Bash(echo ${i})`) });
await add("format_scope_bare_tool", EX, "format", { scope: ["Bash"] });
await add("format_act_long", EX, "format", { act: "x".repeat(501) });
await add("format_extra_key", EX, "format", { extra: 1 });
await add("format_qh", EX, "format", { qh: "ABC" });
await add("format_nonce", EX, "format", { nonce: b64u(new Uint8Array(8)) });
await add("format_iat_float", EX, "format", { iat: NOW + 0.5 });
cases.push({ name: "format_not_a_token", token: "no-dot-here", expect: "format", ctx: EX });
cases.push({ name: "format_padding", token: (await token(payload(EX))).replace(".", "=."), expect: "format", ctx: EX });

writeFileSync(new URL("./signed_tokens.json", import.meta.url), JSON.stringify({
  note: "Generated by make_signed_tokens.mjs with a throwaway key (private half discarded). Test only.",
  kid: KID, public_key: publicKey, now: NOW, cases,
}, null, 1) + "\n");
console.log(`wrote ${cases.length} cases, kid ${KID}`);
