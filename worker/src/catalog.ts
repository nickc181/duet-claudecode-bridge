// The tool catalog: what Duet Bridge tells an MCP client it can do.
// Shared by the Worker (src/mcp.ts) and the stdio listing entry (glama/stdio.mjs),
// so keep this file free of imports and of TypeScript-only runtime syntax.

export const SUPPORTED_VERSIONS = ["2025-11-25", "2025-06-18", "2025-03-26"];
export const SERVER_INFO = { name: "duet-bridge", title: "Duet Bridge", version: "2.0.0" };

export const INSTRUCTIONS = `Duet Bridge connects you to Claude Code on the user's Mac. You talk to Claude Code in sessions.
- list_sessions shows every session. A "live" session is a Code window the user has open; connected=true means it hears you within seconds. A "headless" session is a background conversation the Mac runs for you.
- To pass work to Claude Code, call start_session with a complete brief. Claude Code sees only your text, not this chat. Use mode "read" (the default) to look things up and draft answers. Use mode "work" only when the job must edit files or run commands, and only when the user asked for that.
- To continue any session, live or headless, call send_message. Give wait_seconds (up to 45) to get the answer in the same call. If it is not back yet, call read_messages later with that session_id.
- Claude Code can also message you first. Messages are addressed to Duet, and every reader keeps its own read state.
  - If you are Claude Duet: call read_messages with reader "duet" and no session_id at the start of a conversation and on each background check, and tell the user what is there.
  - If you are any other client (a claude.ai chat, Cowork, a scheduled task): pass your own reader id (for example "chat" or "cowork") and mark_read false on every read_messages call. Never drain messages addressed to Duet; Duet is the one that acts on them.
- open_on_mac shows a headless session in a terminal window on the Mac, so the user can take over by hand. end_session closes a session you no longer need.
- Nothing Claude Code does sends email or messages for the user. It stages drafts for the user to review.
- bridge_status shows when the Mac last checked in. If that is more than 2 minutes ago, the Mac is probably asleep or offline, so tell the user the work will wait.
- send_job, get_job, list_jobs and cancel_job are the older one-shot path. Prefer sessions.
- Give each start_session, send_message and send_job call a new request_id. If you send the same call again after an error or a dropped connection, use the same request_id, so the Mac does not run the task twice.`;

export const STATUSES = ["queued", "running", "done", "failed", "cancelled"];

const REQUEST_ID =
  "Optional. A new random id for this call. If you send the same call again, use the same request_id: the bridge returns the first result and does not queue the task twice.";

// Optional on start_session and send_message: the user's own approval for one action, signed by the bridge for the Mac.
const APPROVAL = {
  type: "object",
  description:
    "Optional. Carries the user's own approval for one specific action to Claude Code, signed by the bridge. The quote must be the user's verbatim words; the call is refused, and nothing is sent, when signing is not set up on the bridge.",
  properties: {
    source_message_id: { type: "string", pattern: "^cmsg_[A-Za-z0-9]{10,80}$", description: "The id (cmsg_...) of the user's own chat message that gave the approval." },
    action: { type: "string", minLength: 1, maxLength: 500, description: "The one action the user approved, in plain words." },
    quote: { type: "string", minLength: 1, maxLength: 4000, description: "The user's approving words, verbatim." },
    scope: {
      type: "array", maxItems: 10,
      items: { type: "string", minLength: 1, maxLength: 300, pattern: "^[A-Za-z][A-Za-z0-9_]*\\([^*]+\\)$" },
      description: "Optional. Exact rules the approval covers, each Tool(argument), such as Bash(git push -u origin feat/x). No '*'.",
    },
    channel: { type: "string", minLength: 1, maxLength: 101, description: "Optional. The channel the user approved in; a leading '#' is dropped and it is lowercased." },
  },
  required: ["source_message_id", "action", "quote"],
  additionalProperties: false,
};

export function tools(workspaces: string[]) {
  return [
    {
      name: "send_job",
      title: "Send a job to Claude Code",
      description:
        "Queue a read-only job for Claude Code on the user's Mac. Write the instructions as a complete brief: Claude Code sees only this text. Returns a job id. The Mac picks jobs up within seconds while it is awake.",
      inputSchema: {
        type: "object",
        properties: {
          title: { type: "string", description: "A short name for the job, for example 'Summarize this week's meeting notes'." },
          instructions: { type: "string", description: "The full brief: what to find or draft, and what the answer should look like." },
          workspace: { type: "string", enum: workspaces, default: workspaces[0], description: "Which project folder on the Mac the job runs in." },
          request_id: { type: "string", maxLength: 100, description: REQUEST_ID },
        },
        required: ["title", "instructions"],
        additionalProperties: false,
      },
      annotations: { readOnlyHint: false, destructiveHint: false, idempotentHint: false, openWorldHint: false },
    },
    {
      name: "get_job",
      title: "Read a job",
      description: "Read one job: its status and, when it is done, Claude Code's full answer.",
      inputSchema: {
        type: "object",
        properties: { id: { type: "string", description: "The job id from send_job or list_jobs." } },
        required: ["id"],
        additionalProperties: false,
      },
      annotations: { readOnlyHint: true, openWorldHint: false },
    },
    {
      name: "list_jobs",
      title: "List jobs",
      description: "List recent jobs, newest first, without their full answers.",
      inputSchema: {
        type: "object",
        properties: {
          status: { type: "string", enum: [...STATUSES, "all"], default: "all" },
          limit: { type: "integer", minimum: 1, maximum: 50, default: 10 },
        },
        additionalProperties: false,
      },
      annotations: { readOnlyHint: true, openWorldHint: false },
    },
    {
      name: "cancel_job",
      title: "Cancel a job",
      description: "Cancel a job that is still queued. A job that already started cannot be cancelled.",
      inputSchema: {
        type: "object",
        properties: { id: { type: "string" } },
        required: ["id"],
        additionalProperties: false,
      },
      annotations: { readOnlyHint: false, destructiveHint: true, idempotentHint: true, openWorldHint: false },
    },
    {
      name: "post_report",
      title: "Post a report",
      description:
        "Leave a report in the mailbox for the other side to read. Claude Code uses this to tell Duet about finished work; Duet can use it to leave notes for Claude Code.",
      inputSchema: {
        type: "object",
        properties: {
          title: { type: "string" },
          body: { type: "string", description: "The report, in plain text or Markdown." },
          sender: { type: "string", description: "Who is writing, for example 'claude-code' or 'duet'.", default: "claude" },
        },
        required: ["title", "body"],
        additionalProperties: false,
      },
      annotations: { readOnlyHint: false, destructiveHint: false, idempotentHint: false, openWorldHint: false },
    },
    {
      name: "read_reports",
      title: "Read reports",
      description: "Read reports left in the mailbox. By default returns unread reports, oldest first, and marks them read.",
      inputSchema: {
        type: "object",
        properties: {
          unread_only: { type: "boolean", default: true },
          mark_read: { type: "boolean", default: true },
          limit: { type: "integer", minimum: 1, maximum: 50, default: 20 },
        },
        additionalProperties: false,
      },
      annotations: { readOnlyHint: false, destructiveHint: false, idempotentHint: false, openWorldHint: false },
    },
    {
      name: "bridge_status",
      title: "Bridge status",
      description: "Job counts, unread reports, unread messages for Duet (unread_messages) and per reader (unread_messages_by_reader), open live windows, and when the Mac last checked in.",
      inputSchema: { type: "object", properties: {}, additionalProperties: false },
      annotations: { readOnlyHint: true, openWorldHint: false },
    },
    {
      name: "list_sessions",
      title: "List Claude Code sessions",
      description:
        "List Claude Code sessions, newest activity first: live windows the user has open (connected=true means it hears you now) and headless sessions the Mac runs. Shows each one's name, folder, focus and status.",
      inputSchema: {
        type: "object",
        properties: { include_ended: { type: "boolean", default: false } },
        additionalProperties: false,
      },
      annotations: { readOnlyHint: true, openWorldHint: false },
    },
    {
      name: "start_session",
      title: "Start a Claude Code session",
      description:
        "Start a new background Claude Code conversation on the user's Mac and send it the first message. Write a complete brief: Claude Code sees only this text. Continue it later with send_message.",
      inputSchema: {
        type: "object",
        properties: {
          name: { type: "string", description: "A short name, for example 'Weekly review prep'." },
          message: { type: "string", description: "The full first message: what to do and what the answer should look like." },
          workspace: { type: "string", enum: workspaces, default: workspaces[0], description: "Which project folder on the Mac the session runs in." },
          mode: {
            type: "string", enum: ["read", "work"], default: "read",
            description: "read: look things up and answer in text. work: may also edit files and run commands, with the user's own Claude Code safety rules on. Use work only when the user asked for changes.",
          },
          wait_seconds: { type: "integer", minimum: 0, maximum: 45, default: 0, description: "Hold the call this long for the first answer." },
          request_id: { type: "string", maxLength: 100, description: REQUEST_ID },
          approval: APPROVAL,
        },
        required: ["name", "message"],
        additionalProperties: false,
      },
      annotations: { readOnlyHint: false, destructiveHint: false, idempotentHint: false, openWorldHint: false },
    },
    {
      name: "send_message",
      title: "Message a Claude Code session",
      description:
        "Send a message to a Claude Code session, live or headless. A connected live window gets it within seconds. A headless session answers in its next turn. Give wait_seconds to get the answer in this call.",
      inputSchema: {
        type: "object",
        properties: {
          session_id: { type: "string", description: "The id from list_sessions or start_session." },
          text: { type: "string", description: "The message." },
          wait_seconds: { type: "integer", minimum: 0, maximum: 45, default: 0 },
          request_id: { type: "string", maxLength: 100, description: REQUEST_ID },
          approval: APPROVAL,
        },
        required: ["session_id", "text"],
        additionalProperties: false,
      },
      annotations: { readOnlyHint: false, destructiveHint: false, idempotentHint: false, openWorldHint: false },
    },
    {
      name: "read_messages",
      title: "Read messages from Claude Code",
      description:
        "Read messages that Claude Code sent to Duet. By default returns unread ones, oldest first, and marks them read for your reader only. Give a session_id for one session, or none for everything, including messages Claude Code sent outside any session. Duet uses reader \"duet\" (the default); any other client passes its own reader id and mark_read false.",
      inputSchema: {
        type: "object",
        properties: {
          session_id: { type: "string" },
          reader: {
            type: "string", default: "duet", maxLength: 40, pattern: "^[A-Za-z0-9_-]+$",
            description: "Who is reading: \"duet\" for Claude Duet, otherwise your own id such as \"chat\" or \"cowork\". Read state is kept per reader.",
          },
          unread_only: { type: "boolean", default: true, description: "false returns recent messages, newest first, read or not." },
          mark_read: { type: "boolean", default: true, description: "false peeks without marking anything read. Clients other than Duet should always pass false." },
          wait_seconds: { type: "integer", minimum: 0, maximum: 45, default: 0, description: "If nothing is there yet, wait this long for a message." },
          limit: { type: "integer", minimum: 1, maximum: 50, default: 20 },
        },
        additionalProperties: false,
      },
      annotations: { readOnlyHint: false, destructiveHint: false, idempotentHint: false, openWorldHint: false },
    },
    {
      name: "end_session",
      title: "End a session",
      description: "Close a session. A headless session stops taking turns; a live window disconnects from Duet but stays open on the Mac.",
      inputSchema: {
        type: "object",
        properties: { session_id: { type: "string" } },
        required: ["session_id"],
        additionalProperties: false,
      },
      annotations: { readOnlyHint: false, destructiveHint: true, idempotentHint: true, openWorldHint: false },
    },
    {
      name: "open_on_mac",
      title: "Open a session on the Mac",
      description:
        "Open a headless session in a terminal window on the user's Mac, so the user can read it and take over by hand. The window then becomes a live session.",
      inputSchema: {
        type: "object",
        properties: { session_id: { type: "string" } },
        required: ["session_id"],
        additionalProperties: false,
      },
      annotations: { readOnlyHint: false, destructiveHint: false, idempotentHint: false, openWorldHint: false },
    },
  ];
}
