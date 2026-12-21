// Signed approvals (src/approval.ts): field checks, key import, minting, and the tool schema.
// Run: node --test test/approval.test.mjs
import { test } from "node:test";
import assert from "node:assert/strict";
import { createHash, generateKeyPairSync, webcrypto } from "node:crypto";
import {
  ApprovalError, SIG_PREFIX, TTL_S, approvalSummary, fromB64url, importSigningKey, mintApproval, parseApproval, signingRefusal,
} from "../src/approval.ts";
import { tools } from "../src/catalog.ts";

const SRC = "msg_AbCdEf0123";
const ok = (extra = {}) => ({ source_message_id: SRC, action: "push feat/x", quote: "yes, push it", ...extra });
const refused = (raw, re) => assert.throws(() => parseApproval(raw), (e) => e instanceof ApprovalError && re.test(e.message));

function keyPair() {
  const { privateKey, publicKey } = generateKeyPairSync("ed25519");
  return {
    pkcs8: privateKey.export({ format: "der", type: "pkcs8" }),
    pem: privateKey.export({ format: "pem", type: "pkcs8" }),
    jwk: privateKey.export({ format: "jwk" }),
    raw: Buffer.from(publicKey.export({ format: "jwk" }).x, "base64url"),
  };
}

// ---- field checks ----

test("a minimal approval parses with scope [] and channel null, nothing rewritten", () => {
  const a = parseApproval(ok({ quote: "  Yes, push it.\n" }));
  assert.deepEqual(a, { source_message_id: SRC, action: "push feat/x", quote: "  Yes, push it.\n", scope: [], channel: null });
  assert.deepEqual(parseApproval(ok({ scope: null, channel: null })).scope, []);
});

test("scope and channel pass through", () => {
  const a = parseApproval(ok({ scope: ["Bash(git push -u origin feat/x)"], channel: "general" }));
  assert.deepEqual(a.scope, ["Bash(git push -u origin feat/x)"]);
  assert.equal(a.channel, "general");
});

test("approval must be an object with only known fields", () => {
  for (const raw of [null, "yes", 1, [], true]) refused(raw, /must be an object/);
  refused(ok({ ttl: 60 }), /unknown field\(s\): ttl/);
});

test("source_message_id must match ^[A-Za-z]{1,20}_[A-Za-z0-9]{10,80}$", () => {
  const { source_message_id, ...rest } = ok();
  refused(rest, /source_message_id/);
  for (const bad of ["AbCdEf0123", "_AbCdEf0123", "a".repeat(21) + "_AbCdEf0123", "msg_short", "msg_" + "a".repeat(81),
    "msg_AbCdEf-0123", " msg_AbCdEf0123", "msg-AbCdEf0123", 12]) {
    refused(ok({ source_message_id: bad }), /source_message_id/);
  }
  parseApproval(ok({ source_message_id: "msg_" + "a".repeat(10) }));
  parseApproval(ok({ source_message_id: "msg_" + "Z".repeat(80) }));
  parseApproval(ok({ source_message_id: "a".repeat(20) + "_AbCdEf0123" }));
});

test("action is required text up to 500 characters", () => {
  const { action, ...rest } = ok();
  refused(rest, /action must be text/);
  refused(ok({ action: "" }), /action must not be empty/);
  refused(ok({ action: "   " }), /action must not be empty/);
  refused(ok({ action: 5 }), /action must be text/);
  refused(ok({ action: "x".repeat(501) }), /action is longer than 500/);
  parseApproval(ok({ action: "x".repeat(500) }));
});

test("quote is required text up to 4000 characters, counted as code points", () => {
  const { quote, ...rest } = ok();
  refused(rest, /quote must be text/);
  refused(ok({ quote: "" }), /quote must not be empty/);
  refused(ok({ quote: "x".repeat(4001) }), /quote is longer than 4000/);
  parseApproval(ok({ quote: "x".repeat(4000) }));
  parseApproval(ok({ quote: "👍".repeat(4000) }));  // 8000 UTF-16 units, 4000 code points
  refused(ok({ quote: "👍".repeat(4001) }), /quote is longer than 4000/);
});

test("scope: a list of 0-10 rules, each 1-300 characters, no '*', no line breaks", () => {
  refused(ok({ scope: "Bash(ls)" }), /scope must be a list/);
  refused(ok({ scope: Array(11).fill("Bash(ls)") }), /more than 10 rules/);
  parseApproval(ok({ scope: Array(10).fill("Bash(ls)") }));
  refused(ok({ scope: [""] }), /scope\[0\] must not be empty/);
  refused(ok({ scope: [7] }), /scope\[0\] must be text/);
  refused(ok({ scope: ["Bash(ls)", `Bash(${"x".repeat(295)})`] }), /scope\[1\] is longer than 300/);
  parseApproval(ok({ scope: [`Bash(${"x".repeat(294)})`] }));
  refused(ok({ scope: ["Bash(git push *)"] }), /scope\[0\] contains '\*'/);
  refused(ok({ scope: ["*"] }), /contains '\*'/);
  refused(ok({ scope: ["Bash(ls)\nBash(rm -rf /)"] }), /line break or control/);
});

test("scope rules must look like Tool(arg); bare tool names and malformed rules are refused", () => {
  const good = ["Bash(git push -u origin feat/x)", "Edit(src/a.ts)", "mcp__duet__send_to_duet(x)", "Read(f(x))", "WebFetch(domain:example.com)"];
  assert.deepEqual(parseApproval(ok({ scope: good })).scope, good);
  for (const bad of ["Bash", "Edit", "Bash()", "Bash(ls", "Bash(ls) ", " Bash(ls)", "Bash (ls)", "1Bash(ls)", "_Bash(ls)",
    "Ba-sh(ls)", "Bash(ls) && rm", "(ls)", "Bash[ls]"]) {
    refused(ok({ scope: [bad] }), /must look like Tool\(argument\)/);
  }
});

test("channel, when given, drops one leading '#', is lowercased, and is 1-100 characters", () => {
  assert.equal(parseApproval(ok({ channel: "#General" })).channel, "general");
  assert.equal(parseApproval(ok({ channel: "Ops-Alerts" })).channel, "ops-alerts");
  assert.equal(parseApproval(ok({ channel: "##x" })).channel, "#x");
  assert.equal(parseApproval(ok({ channel: "#" + "C".repeat(100) })).channel, "c".repeat(100));
  refused(ok({ channel: "" }), /channel must not be empty/);
  refused(ok({ channel: "#" }), /channel must not be empty/);
  refused(ok({ channel: 3 }), /channel must be text/);
  refused(ok({ channel: "c".repeat(101) }), /channel is longer than 100/);
  refused(ok({ channel: "#" + "c".repeat(101) }), /channel is longer than 100/);
});

// ---- configuration ----

test("signing is refused unless both the key and the kid are set", () => {
  assert.match(signingRefusal({}), /not configured/);
  assert.match(signingRefusal({ APPROVAL_SIGNING_KEY: "k" }), /not configured/);
  assert.match(signingRefusal({ APPROVAL_KID: "kid" }), /not configured/);
  assert.match(signingRefusal({ APPROVAL_SIGNING_KEY: " ", APPROVAL_KID: "kid" }), /not configured/);
  assert.equal(signingRefusal({ APPROVAL_SIGNING_KEY: "k", APPROVAL_KID: "kid" }), null);
});

test("the key imports from PKCS8 base64, base64url, PEM and JWK", async () => {
  const k = keyPair();
  for (const secret of [k.pkcs8.toString("base64"), k.pkcs8.toString("base64url"), k.pem, JSON.stringify(k.jwk)]) {
    const key = await importSigningKey(secret);
    assert.equal(key.algorithm.name, "Ed25519");
    assert.equal(key.extractable, false);
  }
});

test("a bad key is refused without echoing it", async () => {
  const secret = "not-a-key-SECRETVALUE";
  await assert.rejects(importSigningKey(secret), (e) => e instanceof ApprovalError && /misconfigured/.test(e.message) && !e.message.includes("SECRETVALUE"));
  const { publicKey } = generateKeyPairSync("ed25519");
  await assert.rejects(importSigningKey(JSON.stringify(publicKey.export({ format: "jwk" }))), ApprovalError);
  const rsa = generateKeyPairSync("rsa", { modulusLength: 1024 }).privateKey.export({ format: "der", type: "pkcs8" }).toString("base64");
  await assert.rejects(importSigningKey(rsa), ApprovalError);
});

// ---- minting ----

test("kid, workspace, session id and message id over the Mac's limits are refused at mint time", async () => {
  const key = await importSigningKey(keyPair().pkcs8.toString("base64"));
  const a = parseApproval(ok());
  const at = { ws: "w".repeat(100), sid: "s".repeat(200), mid: "m".repeat(200) };
  await mintApproval(key, "k".repeat(64), a, at);  // every limit exactly: fine
  const no = (kid, over, re) => assert.rejects(mintApproval(key, kid, a, { ...at, ...over }), (e) => e instanceof ApprovalError && re.test(e.message));
  await no("k".repeat(65), {}, /APPROVAL_KID is longer than 64/);
  await no("kid", { ws: "w".repeat(101) }, /workspace is longer than 100/);
  await no("kid", { ws: "" }, /has no workspace/);
  await no("kid", { ws: "  " }, /has no workspace/);
  await no("kid", { sid: "s".repeat(201) }, /session id is longer than 200/);
  await no("kid", { mid: "m".repeat(201) }, /message id is longer than 200/);
});

test("token parts are canonical base64url: no padding, no + or /", async () => {
  const key = await importSigningKey(keyPair().pkcs8.toString("base64"));
  for (let i = 0; i < 20; i++) {  // payload lengths vary with the action, so padding would show up somewhere
    const { token, payload } = await mintApproval(key, "kid", parseApproval(ok({ action: "a".repeat(i + 1) })), { ws: "w", sid: "s", mid: "m" });
    for (const part of [...token.split("."), payload.nonce]) assert.match(part, /^[A-Za-z0-9_-]+$/);
    assert.equal(token.split(".").length, 2);
    assert.equal(payload.nonce.length, 22);
    const [body, sig] = token.split(".");
    assert.equal(sig.length, 86);
    assert.equal(Buffer.from(body, "base64url").toString("base64url"), body);  // re-encodes to the same text
  }
});

test("a minted token follows spec v1 and verifies with the public key", async () => {
  const k = keyPair();
  const key = await importSigningKey(k.pkcs8.toString("base64"));
  const input = parseApproval(ok({ quote: "Yes — push it 👍", scope: ["Bash(git push -u origin feat/x)"], channel: "general" }));
  const { token, payload } = await mintApproval(key, "test-throwaway", input, { ws: "example", sid: "ses-1", mid: "msg-1" }, 1_800_000_000);
  assert.match(token, /^[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$/);
  const [body, sig] = token.split(".");
  assert.equal(fromB64url(sig).length, 64);
  const bytes = fromB64url(body);
  assert.deepEqual(JSON.parse(new TextDecoder().decode(bytes)), payload);
  // Exactly the 13 spec keys, in order, nothing else.
  assert.deepEqual(Object.keys(JSON.parse(new TextDecoder().decode(bytes))), ["v", "kid", "ws", "sid", "mid", "src", "ch", "act", "qh", "scope", "iat", "exp", "nonce"]);
  assert.equal(payload.v, 1);
  assert.equal(payload.kid, "test-throwaway");
  assert.deepEqual([payload.ws, payload.sid, payload.mid, payload.src, payload.ch], ["example", "ses-1", "msg-1", SRC, "general"]);
  assert.equal(payload.qh, createHash("sha256").update("Yes — push it 👍", "utf8").digest("hex"));
  assert.equal(payload.iat, 1_800_000_000);
  assert.equal(payload.exp - payload.iat, TTL_S);
  assert.equal(TTL_S, 1800);
  assert.equal(fromB64url(payload.nonce).length, 16);
  const pub = await webcrypto.subtle.importKey("raw", k.raw, { name: "Ed25519" }, false, ["verify"]);
  const msg = new TextEncoder().encode(SIG_PREFIX + body);
  assert.equal(await webcrypto.subtle.verify({ name: "Ed25519" }, pub, fromB64url(sig), msg), true);
  // A changed payload or a signature without the prefix does not verify.
  assert.equal(await webcrypto.subtle.verify({ name: "Ed25519" }, pub, fromB64url(sig), new TextEncoder().encode(body)), false);
  assert.equal(await webcrypto.subtle.verify({ name: "Ed25519" }, pub, fromB64url(sig), new TextEncoder().encode(SIG_PREFIX + body + "x")), false);
});

test("every token gets a fresh nonce; the summary shows kid, nonce, exp only", async () => {
  const key = await importSigningKey(keyPair().pkcs8.toString("base64"));
  const at = { ws: "w", sid: "s", mid: "m" };
  const a = await mintApproval(key, "kid", parseApproval(ok()), at);
  const b = await mintApproval(key, "kid", parseApproval(ok()), at);
  assert.notEqual(a.payload.nonce, b.payload.nonce);
  assert.deepEqual(approvalSummary(a.token), { kid: "kid", nonce: a.payload.nonce, exp: a.payload.exp });
  assert.equal(a.payload.ch, null);
  assert.deepEqual(a.payload.scope, []);
});

// ---- schema ----

test("send_message and start_session take an optional approval object; no other tool does", () => {
  const list = tools(["example"]);
  for (const t of list) {
    const ap = t.inputSchema.properties?.approval;
    if (t.name !== "send_message" && t.name !== "start_session") { assert.equal(ap, undefined, t.name); continue; }
    assert.ok(ap, t.name);
    assert.ok(!t.inputSchema.required.includes("approval"), t.name);
    assert.equal(ap.type, "object");
    assert.deepEqual(ap.required, ["source_message_id", "action", "quote"]);
    assert.equal(ap.additionalProperties, false);
    assert.deepEqual(Object.keys(ap.properties), ["source_message_id", "action", "quote", "scope", "channel"]);
    assert.equal(ap.properties.quote.maxLength, 4000);
    assert.equal(ap.properties.action.maxLength, 500);
    assert.equal(ap.properties.scope.maxItems, 10);
    assert.equal(ap.properties.scope.items.maxLength, 300);
    const rule = new RegExp(ap.properties.scope.items.pattern);
    assert.ok(rule.test("Bash(git push -u origin feat/x)") && !rule.test("Bash") && !rule.test("Bash(*)") && !rule.test("Bash()"));
    assert.equal(ap.properties.source_message_id.pattern, "^[A-Za-z]{1,20}_[A-Za-z0-9]{10,80}$");
    assert.match(ap.description, /user's own approval/);
    assert.match(ap.description, /verbatim/);
    assert.match(ap.description, /refused/);
  }
});
