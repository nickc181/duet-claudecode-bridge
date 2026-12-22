"""Duet Bridge runner: the small one-shot commands (tell, report, sessions, status, jobs)."""
from bridge_common import *  # noqa: F401,F403 (call, json, sys, Path, OFF_FILE)


def cmd_tell(args) -> int:
    body = Path(args.file).read_text(encoding="utf-8") if args.file else args.text
    if not body:
        sys.exit("Give --text or --file.")
    m = call("POST", "messages", {"body": body})["message"]
    print(f"✔ message {m['id']} left for Duet")
    return 0


def cmd_report(args) -> int:
    body = Path(args.body_file).read_text(encoding="utf-8") if args.body_file else args.body
    if not body:
        sys.exit("Give --body or --body-file.")
    r = call("POST", "reports", {"title": args.title, "body": body, "sender": args.sender})["report"]
    print(f"✔ report {r['id']} posted")
    return 0


def cmd_sessions(args) -> int:
    for s in call("GET", "sessions" + ("?all=1" if args.all else ""))["sessions"]:
        state = s["status"]
        if s["kind"] == "live":
            state += ", connected" if s["connected"] else ", not connected"
        print(f"{s['last_seen'][:16]}  {s['kind']:<8}  {s['mode']:<4}  {state:<20}  {s['id']}  {s['name']}")
    return 0


def cmd_status(_args) -> int:
    s = call("GET", "status")
    print(json.dumps(s, indent=2))
    if OFF_FILE.exists():
        print(f"▲ kill switch is ON ({OFF_FILE}): nothing new starts")
    return 0


def cmd_jobs(args) -> int:
    for j in call("GET", f"jobs?status={args.status}")["jobs"]:
        print(f"{j['created_at'][:16]}  {j['status']:<9}  {j['id']}  {j['title']}")
    return 0


def cli_main(doc: str, cmd_serve, cmd_poll) -> int:
    """The argument parser of duet-bridge.py; serve and poll stay there."""
    p = argparse.ArgumentParser(description=doc, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("serve").set_defaults(fn=cmd_serve)
    sub.add_parser("poll").set_defaults(fn=cmd_poll)
    t = sub.add_parser("tell")
    t.add_argument("--text")
    t.add_argument("--file")
    t.set_defaults(fn=cmd_tell)
    r = sub.add_parser("report")
    r.add_argument("--title", required=True)
    r.add_argument("--body")
    r.add_argument("--body-file")
    r.add_argument("--sender", default="claude-code")
    r.set_defaults(fn=cmd_report)
    s = sub.add_parser("sessions")
    s.add_argument("--all", action="store_true")
    s.set_defaults(fn=cmd_sessions)
    sub.add_parser("status").set_defaults(fn=cmd_status)
    j = sub.add_parser("jobs")
    j.add_argument("--status", default="all")
    j.set_defaults(fn=cmd_jobs)
    import bridge_events  # here, not at the top: bridge_events imports bridge_common like this module does
    bridge_events.add_cli(sub)
    args = p.parse_args()
    return args.fn(args)

