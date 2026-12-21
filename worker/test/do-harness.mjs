// Runs the real Mailbox class (src/mailbox.ts) in Node: ctx.storage.sql is node:sqlite, "cloudflare:workers" is a
// stand-in base class, and extensionless relative imports resolve to .ts. No Worker runtime, no network.
//   const { box, db } = await makeBox({ MULTI_RUNNER: "1" });
import { registerHooks } from "node:module";
import { DatabaseSync } from "node:sqlite";

const BASE = "data:text/javascript," + encodeURIComponent(
  "export class DurableObject { constructor(ctx, env) { this.ctx = ctx; this.env = env; } }\n"
  + "export class WorkerEntrypoint { constructor(ctx, env) { this.ctx = ctx; this.env = env; } }");

registerHooks({
  resolve(spec, ctx, next) {
    if (spec === "cloudflare:workers") return { url: BASE, shortCircuit: true };
    if (spec.startsWith(".") && !/\.[a-z]+$/.test(spec) && ctx.parentURL?.endsWith(".ts")) return next(spec + ".ts", ctx);
    return next(spec, ctx);
  },
});
globalThis.WebSocketRequestResponsePair ??= class { constructor(a, b) { this.a = a; this.b = b; } };

function sqlOf(db) {
  return {
    exec(q, ...b) {
      let rows = [];
      if (!b.length && q.trim().replace(/;\s*$/, "").includes(";")) db.exec(q);
      else {
        const st = db.prepare(q);
        if (st.columns().length) rows = st.all(...b);
        else st.run(...b);
      }
      return { rowsRead: rows.length, toArray: () => rows, one: () => rows[0], [Symbol.iterator]: () => rows[Symbol.iterator]() };
    },
  };
}

export async function makeBox(env = {}, db = new DatabaseSync(":memory:")) {
  const { Mailbox } = await import("../src/mailbox.ts");
  const ctx = {
    storage: { sql: sqlOf(db), getCurrentBookmark: async () => "bm" },
    setWebSocketAutoResponse() {}, getWebSockets: () => [], getTags: () => [], acceptWebSocket() {},
    getWebSocketAutoResponseTimestamp: () => null,
  };
  return { box: new Mailbox(ctx, env), db };
}

// The meter logs a JSON line per call; tests keep their output readable.
export function quiet() {
  const log = console.log;
  console.log = (...a) => { if (!(typeof a[0] === "string" && a[0].startsWith('{"mbx"'))) log(...a); };
}
