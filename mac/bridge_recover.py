"""Duet Bridge runner: restart recovery. At startup, settle every turn the in-flight ledger says was in flight.

rt is the runner module (duet-bridge.py's RT): its names are looked up at call time, so the tests' patches apply.
"""
import time


def written_answer(rt, e: dict) -> str:
    """The answer of a turn whose background session is no longer busy, read from its transcript; '' when it is
    still busy, has no transcript or wrote no answer after the turn's offset."""
    a = rt.find_agent(e["sid"])
    if a and a.get("status") == "busy":
        return ""
    path = rt.transcript(e["sid"])
    return rt.final_text(path, e["offset"]) if path else ""


def reattach(rt, bridge_id: str, e: dict) -> None:
    """Wait on a turn a previous runner started, to its original deadline, then finish it as a normal turn would.
    Past the deadline (the runner was down or could not post the finish), a turn that already wrote its answer is
    finished with that answer, not declared a timeout (otherwise a finished answer would be lost)."""
    sid = e.get("session_id", bridge_id)  # the ledger key of an auto-turn is "<id>#auto"
    try:
        out = written_answer(rt, e) if time.time() >= e["deadline"] else ""
        if out:
            rt.log(f"{e['label']} (re-attached) past its deadline with its answer written: delivering it "
                   f"rc=0 bytes={len(out)}\n----- output -----\n{out}\n----- end -----")
            rc, err = 0, ""
        else:
            rc, out, err = rt.wait_bg(e["sid"], e["offset"], e["deadline"], e["timeout"], f"{e['label']} (re-attached)", sid)
        ok, reply = rt.judge(rc, out, err, e["timeout"])
    except Exception as ex:  # never leave a session stuck in busy
        ok, reply = False, f"The Mac runner hit an error: {ex}"
    rt.finish_turn(sid, ok, reply, rt.conversation_exists(e["claude_id"]), e.get("name", ""), e.get("session"), e.get("auto"))


def reconcile(rt, pool) -> dict:
    """At startup, settle every turn the ledger says was in flight. Returns {future: (kind, bridge id)} for re-attached turns."""
    running, ended = {}, rt.ended_sessions()
    for bridge_id, e in sorted(rt.ledger().items(), key=lambda kv: kv[1].get("claimed", 0)):
        sid, more = e.get("session_id", bridge_id), (e.get("name", ""), e.get("session"), e.get("auto"))
        try:
            if sid in ended:  # its owner ended it: never re-attach, stop what still runs, free the slot
                if e.get("sid"):
                    rt.stop_bg(rt.find_agent(e["sid"]))
                rt.log(f"serve: in-flight turn {bridge_id} after restart: session ended, not re-attached")
                rt.finish_turn(sid, False, rt.ENDED_REPLY, rt.conversation_exists(e["claude_id"]), more[0], None, more[2],
                               turn_id=(e.get("session") or e.get("turn") or {}).get("turn_id", ""))
                continue
            if e.get("queued"):  # claimed but parked behind another turn on its checkout or repo: park it again
                rt.PARKED.append(e["turn"])
                rt.log(f"serve: in-flight turn {bridge_id} after restart: queued again for repo {e['turn']['session'].get('repo')}")
                continue
            a = rt.find_agent(e["sid"])
            action = rt.reconcile_action(a)
            rt.log(f"serve: in-flight turn {bridge_id} ({e['sid']}) after restart: {action}")
            if action == "reattach":
                running[pool.submit(rt.reattach, bridge_id, e)] = (e.get("mode", "read"), sid)
                if e.get("repo"):
                    rt.REPO_OF[sid] = e["repo"]
                    rt.CHECKOUT_OF[sid] = e.get("checkout") or e["repo"]
            elif action == "done":
                path = rt.transcript(e["sid"])
                out = rt.final_text(path, e["offset"]) if path else ""
                ok, reply = rt.judge(0, out, "", e["timeout"])
                rt.finish_turn(sid, ok, reply, rt.conversation_exists(e["claude_id"]), *more)
            else:
                rt.finish_turn(sid, False, rt.LOST_REPLY, rt.conversation_exists(e["claude_id"]), *more)
        except Exception as ex:  # one bad entry must not stop the bridge; it stays for the next restart
            rt.log(f"serve: could not settle in-flight turn {bridge_id}: {ex}")
    return running
