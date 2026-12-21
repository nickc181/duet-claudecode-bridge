// The Mac's private door. Every call carries the bearer token in BRIDGE_TOKEN.
// Jobs (the one-shot path):
//   POST /bridge/claim                   take the oldest queued job (also records a check-in)
//   POST /bridge/jobs/<id>/finish        {ok, result}
//   GET  /bridge/jobs?status=            list jobs
// Sessions (the conversation path):
//   POST /bridge/work                    {turns, jobs, work_turns?, slots?}: records a check-in, then a command for the Mac,
//                                        then a turn, then a job, if any
//   POST /bridge/turns/<sid>/finish      {ok, reply, started}
//   POST /bridge/sessions/live           {id?, name, workspace, focus}: a live window says hello
//   GET  /bridge/ws?session=<sid>        the live window's WebSocket
//   POST /bridge/sessions/<sid>/messages {body}: Code answers Duet in that session
//   POST /bridge/sessions/<sid>/focus    {focus}
//   POST /bridge/sessions/<sid>/end
//   GET  /bridge/sessions                list sessions
//   POST /bridge/messages                {body}: Code tells Duet something outside any session
// Reports and status:
//   POST /bridge/reports                 {title, body, sender}
//   GET  /bridge/reports                 unread reports, without marking them read
//   GET  /bridge/status                  counts and last check-in
//   GET  /bridge/export                  every table, row counts and a PITR bookmark (read only; for backups)
// Multi-machine routing, only with MULTI_RUNNER on (docs/MULTI-MACHINE.md; off, these answer 404 and work is unrouted):
//   POST /bridge/checkin                 {turns, work_turns, slots, runner}: registry only, claims nothing (kill switch)
//   POST /bridge/turns/<sid>/release     {messages: [ids]}: give back a claimed turn of a session with no history
// The runner is named by body.runner.id, else the X-Bridge-Runner header, else "default".
import { sameSecret } from "./authorize";
import type { Env } from "./index";
import type { JobStatus } from "./mailbox";
import { mailbox } from "./mcp";
import { DEFAULT_RUNNER, multiOn, runnerForToken, runnerId } from "./routing";

const bad = (message: string, status = 400) => Response.json({ error: message }, { status });

type Body = Record<string, unknown>;
const readBody = async (request: Request): Promise<Body | null> =>
  (await request.json().catch(() => null)) as Body | null;
const strOf = (b: Body | null, k: string) => (typeof b?.[k] === "string" ? (b[k] as string) : "");

export async function handleBridge(request: Request, env: Env): Promise<Response> {
  const auth = request.headers.get("Authorization") ?? "";
  const token = auth.startsWith("Bearer ") ? auth.slice(7) : "";
  // Per-runner tokens (RUNNER_TOKENS, optional): such a token names its runner, and the body and header cannot.
  // The shared BRIDGE_TOKEN still works (CLI, older runners); with RUNNER_TOKENS set its caller is runner "default".
  const tokenRunner = await runnerForToken(token, env.RUNNER_TOKENS);
  if (!token || !(tokenRunner || (await sameSecret(token, env.BRIDGE_TOKEN)))) return bad("unauthorized", 401);
  const fixedRunner = tokenRunner ?? (env.RUNNER_TOKENS ? DEFAULT_RUNNER : null);

  const url = new URL(request.url);
  const parts = url.pathname.split("/").filter(Boolean); // ["bridge", ...]
  const box = mailbox(env);
  const host = request.headers.get("X-Bridge-Host") ?? "mac";
  // "jobs/abc/finish" becomes "jobs/:id/finish". Only a path with an action after the id has an id.
  const route = `${request.method} ${parts.slice(1).map((p, i) => (i === 1 && parts.length > 3 ? ":id" : p)).join("/")}`;
  const id = parts[2] ?? "";

  if (multiOn(env.MULTI_RUNNER)) {
    const routed = await handleRouted(request, route, id, box, host, fixedRunner);
    if (routed) return routed;
  }

  switch (route) {
    // ---- jobs ----
    case "POST claim":
      await box.checkIn(host);
      return Response.json({ job: await box.claimJob() });
    case "POST jobs/:id/finish": {
      const body = await readBody(request);
      if (!body || typeof body.result !== "string") return bad("body needs ok and result");
      const job = await box.finishJob(id, body.ok === true, body.result);
      return job ? Response.json({ job }) : bad("no such job", 404);
    }
    case "GET jobs": {
      const status = (url.searchParams.get("status") ?? "all") as JobStatus | "all";
      return Response.json({ jobs: await box.listJobs(status, 50) });
    }

    // ---- sessions ----
    case "POST work": {
      const body = await readBody(request);
      // Check in on every poll, before any claim: a Mac with every slot busy is alive, not silent.
      // Never let the check-in block claims: a failure here (e.g. a Durable Object still on the old class during a
      // deploy, which can return 500s) is logged and the poll goes on as before.
      try {
        await box.poll(host, body?.slots);
      } catch (e) {
        console.error(`bridge: check-in failed, claiming anyway: ${e instanceof Error ? e.message : String(e)}`);
      }
      const command = await box.claimCommand();
      if (command) return Response.json({ command });
      // work_turns=false: the Mac's work slots are full, read turns only. Missing (older runner) means allowed.
      const turn = body?.turns === false ? null : await box.claimTurn(body?.work_turns !== false);
      if (turn) return Response.json({ turn });
      const job = body?.jobs === false ? null : await box.claimJob();
      return Response.json(job ? { job } : {});
    }
    case "POST turns/:id/finish": {
      const body = await readBody(request);
      if (!body || typeof body.reply !== "string") return bad("body needs ok and reply");
      const s = await box.finishTurn(id, body.ok === true, body.reply, body.started === true);
      return s ? Response.json({ session: s }) : bad("no such session", 404);
    }
    case "POST sessions/live": {
      const body = await readBody(request);
      const s = await box.registerLive(strOf(body, "id") || null, strOf(body, "name"), strOf(body, "workspace"), strOf(body, "focus"));
      return Response.json({ session: s });
    }
    case "GET ws": {
      // The socket lives in the mailbox object itself, so hand it the upgrade request.
      return env.MAILBOX.get(env.MAILBOX.idFromName("main")).fetch(request);
    }
    case "POST sessions/:id/messages": {
      const body = await readBody(request);
      if (!strOf(body, "body")) return bad("body needs body");
      if (!(await box.getSession(id))) return bad("no such session", 404);
      return Response.json({ message: await box.sendToDuet(id, strOf(body, "body")) });
    }
    case "POST sessions/:id/focus": {
      const s = await box.setFocus(id, strOf(await readBody(request), "focus"));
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

    // ---- reports and status ----
    case "POST reports": {
      const body = await readBody(request);
      if (!strOf(body, "title") || !strOf(body, "body")) return bad("body needs title and body");
      return Response.json({ report: await box.addReport(strOf(body, "title"), strOf(body, "body"), strOf(body, "sender") || "claude-code") });
    }
    case "GET reports":
      return Response.json({ reports: await box.readReports(true, 50, false) });
    case "GET status":
      return Response.json(await box.status());
    case "GET export":
      return Response.json(await box.exportAll());
  }
  return bad("not found", 404);
}

// The routes that change with MULTI_RUNNER on; null means "as before" (handleBridge's switch).
async function handleRouted(request: Request, route: string, id: string, box: ReturnType<typeof mailbox>, host: string,
  fixedRunner: string | null): Promise<Response | null> {
  const who = (b: Body | null) =>
    fixedRunner ?? runnerId((b?.runner as Body | undefined)?.id, request.headers.get("X-Bridge-Runner"));
  switch (route) {
    case "POST work": {
      const body = (await readBody(request)) ?? {};
      return Response.json(await box.workRouted(who(body), host, body));
    }
    case "POST checkin": {
      const body = (await readBody(request)) ?? {};
      await box.checkinRouted(who(body), host, body);
      return Response.json({ ok: true, routed: true });
    }
    case "POST turns/:id/finish": {
      const body = await readBody(request);
      if (!body || typeof body.reply !== "string") return bad("body needs ok and reply");
      const s = await box.finishTurnRouted(who(null), id, body.ok === true, body.reply, body.started === true, strOf(body, "turn_id"));
      return s ? Response.json({ session: s }) : bad("no such session", 404);
    }
    case "POST turns/:id/release": {
      const body = await readBody(request);
      const ids = Array.isArray(body?.messages) ? body.messages.filter((m): m is string => typeof m === "string") : [];
      const s = await box.releaseTurnRouted(who(null), id, ids, strOf(body, "turn_id"));
      return s ? Response.json({ session: s }) : bad("no such session", 404);
    }
    case "POST jobs/:id/finish": {
      const body = await readBody(request);
      if (!body || typeof body.result !== "string") return bad("body needs ok and result");
      const job = await box.finishJobRouted(who(null), id, body.ok === true, body.result);
      return job ? Response.json({ job }) : bad("no such job", 404);
    }
    case "POST claim": {
      // The one-shot `poll` path: routed like POST work, jobs only.
      await box.touchRunner(who(null), host);
      return Response.json({ job: await box.claimJobRouted(who(null)) });
    }
  }
  return null;
}
