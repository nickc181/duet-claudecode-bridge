// The Mac's private door. Every call carries the bearer token in BRIDGE_TOKEN.
//   POST /bridge/work                    {turns}: the next turn, if any (also records a check-in)
//   POST /bridge/turns/<sid>/finish      {ok, reply, started}
//   POST /bridge/sessions/<sid>/end
//   GET  /bridge/sessions                list sessions (?all=1 includes ended ones)
//   POST /bridge/messages                {body}: Code tells Duet something outside any session
//   GET  /bridge/status                  counts and last check-in
//   GET  /bridge/texts                   open texts from the iPhone relay (read only)
import { sameSecret } from "./authorize";
import type { Env } from "./index";
import { mailbox } from "./mcp";

const bad = (message: string, status = 400) => Response.json({ error: message }, { status });

type Body = Record<string, unknown>;
const readBody = async (request: Request): Promise<Body | null> =>
  (await request.json().catch(() => null)) as Body | null;
const strOf = (b: Body | null, k: string) => (typeof b?.[k] === "string" ? (b[k] as string) : "");

export async function handleBridge(request: Request, env: Env): Promise<Response> {
  const auth = request.headers.get("Authorization") ?? "";
  const token = auth.startsWith("Bearer ") ? auth.slice(7) : "";
  if (!token || !(await sameSecret(token, env.BRIDGE_TOKEN))) return bad("unauthorized", 401);

  const url = new URL(request.url);
  const parts = url.pathname.split("/").filter(Boolean); // ["bridge", ...]
  const box = mailbox(env);
  const host = request.headers.get("X-Bridge-Host") ?? "mac";
  // "turns/abc/finish" becomes "turns/:id/finish". Only a path with an action after the id has an id.
  const route = `${request.method} ${parts.slice(1).map((p, i) => (i === 1 && parts.length > 3 ? ":id" : p)).join("/")}`;
  const id = parts[2] ?? "";

  switch (route) {
    case "POST work": {
      const body = await readBody(request);
      // A full runner still checks in, so bridge_status shows the Mac is awake.
      if (body?.turns === false) {
        await box.checkIn(host);
        return Response.json({});
      }
      const turn = await box.claimTurn(host);
      return Response.json(turn ? { turn } : {});
    }
    case "POST turns/:id/finish": {
      const body = await readBody(request);
      if (!body || typeof body.reply !== "string") return bad("body needs ok and reply");
      const s = await box.finishTurn(id, body.ok === true, body.reply, body.started === true);
      return s ? Response.json({ session: s }) : bad("no such session", 404);
    }
    case "POST sessions/:id/end": {
      const s = await box.endSession(id);
      return s ? Response.json({ session: s }) : bad("no such session", 404);
    }
    case "GET sessions":
      return Response.json({ sessions: await box.listSessions(url.searchParams.get("all") === "1", 50) });
    case "POST messages": {
      const body = await readBody(request);
      if (!strOf(body, "body")) return bad("body needs body");
      return Response.json({ message: await box.sendToDuet(null, strOf(body, "body")) });
    }
    case "GET status":
      return Response.json(await box.status());
    case "GET texts":
      return Response.json(await box.openTexts(100));
  }
  return bad("not found", 404);
}

// The iPhone's door: one route, its own key. The phone can only add a text; it cannot read anything back.
//   POST /phone/text   JSON {text, sender, sender_name?, ...}: every string field is kept; the time is the server's.
export async function handlePhone(request: Request, env: Env): Promise<Response> {
  const auth = request.headers.get("Authorization") ?? "";
  const token = auth.startsWith("Bearer ") ? auth.slice(7) : "";
  // sameSecret refuses when PHONE_TOKEN is unset, so the door stays shut until the key exists.
  if (!token || !(await sameSecret(token, env.PHONE_TOKEN ?? ""))) return bad("unauthorized", 401);
  if (request.method !== "POST") return bad("POST only", 405);
  const body = await readBody(request);
  if (!body || typeof body !== "object" || Array.isArray(body)) return bad("body must be a JSON object");
  const fields: Record<string, string> = {};
  for (const [k, v] of Object.entries(body).slice(0, 20)) {
    if (v !== null && v !== undefined) fields[k] = typeof v === "string" ? v : JSON.stringify(v);
  }
  if (!fields.text && !fields.content && !fields.body) return bad("body needs text");
  return Response.json(await mailbox(env).addText(fields));
}
