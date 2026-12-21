// Print the public key for an approval signing key, as the Mac's trusted key list wants it: base64url of the raw
// 32-byte Ed25519 public key, no padding. Never prints the private key.
// Usage: npm run approval:pubkey -- <file>
//   <file> holds the private key as PKCS8 DER in base64/base64url, a PKCS8 PEM, or a JWK; or it is a .dev.vars-style
//   file with an APPROVAL_SIGNING_KEY=... line.
import { readFileSync } from "node:fs";
import { createPrivateKey, createPublicKey } from "node:crypto";

const file = process.argv[2];
if (!file) { console.error("usage: npm run approval:pubkey -- <private key file>"); process.exit(2); }
let text = readFileSync(file, "utf8");
const line = text.match(/^APPROVAL_SIGNING_KEY=(.*)$/m);
if (line) text = line[1].replace(/^["']|["']$/g, "");
text = text.trim();
let priv;
try {
  priv = text.startsWith("{")
    ? createPrivateKey({ key: JSON.parse(text), format: "jwk" })
    : text.startsWith("-----")
      ? createPrivateKey(text)
      : createPrivateKey({ key: Buffer.from(text.replace(/\s+/g, ""), "base64"), format: "der", type: "pkcs8" });
} catch {
  console.error("Not an Ed25519 private key."); process.exit(1);
}
if (priv.asymmetricKeyType !== "ed25519") { console.error("Not an Ed25519 private key."); process.exit(1); }
console.log(createPublicKey(priv).export({ format: "jwk" }).x);
