// Local testing only: put a THROWAWAY Ed25519 signing key into .dev.vars (gitignored) with kid "test-throwaway",
// replacing any earlier APPROVAL_* lines. Never use this for the real key. Prints only the public key.
// Usage: npm run approval:testkey        (add --remove to take the two lines out again)
import { existsSync, readFileSync, writeFileSync } from "node:fs";
import { generateKeyPairSync } from "node:crypto";

const FILE = new URL("../.dev.vars", import.meta.url);
const kept = (existsSync(FILE) ? readFileSync(FILE, "utf8") : "").split("\n").filter((l) => l && !l.startsWith("APPROVAL_"));
if (process.argv.includes("--remove")) {
  writeFileSync(FILE, kept.join("\n") + "\n", { mode: 0o600 });
  console.log("APPROVAL_* removed from .dev.vars");
} else {
  const { privateKey, publicKey } = generateKeyPairSync("ed25519");
  const pkcs8 = privateKey.export({ format: "der", type: "pkcs8" }).toString("base64");
  writeFileSync(FILE, [...kept, `APPROVAL_SIGNING_KEY=${pkcs8}`, "APPROVAL_KID=test-throwaway"].join("\n") + "\n", { mode: 0o600 });
  console.log(`test-throwaway public key: ${publicKey.export({ format: "jwk" }).x}`);
}
