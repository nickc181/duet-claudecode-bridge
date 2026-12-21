"""A model of how Claude Code matches permission rules, for duet-policy explain/test/lint. It checks our lists, not
Claude Code itself, and it does not model the auto-mode classifier or compound-command splitting.

Bash(pattern): * matches any run of characters (spaces and slashes too), the rest is literal, whole command.
Read/Edit/Write/NotebookEdit/Glob/Grep(path): gitignore-style; ~/ is home, **/ any folders, * stays inside one folder,
a trailing /** everything below. A bare tool name ("Bash", "Edit") matches every call of that tool; "mcp__server"
matches every tool of that server. A deny wins over an allow.
(Moved from tests/test_default_profile.py, where bash_hit/path_rx/file_denied were first written.)"""
import re
from pathlib import Path

HOME = str(Path.home())
PATH_TOOLS = ("Read", "Edit", "Write", "NotebookEdit", "Glob", "Grep")
RULE = re.compile(r"^([A-Za-z0-9_]+)(?:\((.*)\))?$", re.S)


def parse_rule(rule: str) -> tuple[str, str | None]:
    m = RULE.match(rule)
    return (m.group(1), m.group(2)) if m else (rule, None)


def parse_call(call: str) -> tuple[str, str | None]:
    """'Edit(~/x)' or 'Bash' as written; anything else is a shell command, so Bash(<it>)."""
    m = RULE.match(call.strip())
    if m and (m.group(2) is not None or m.group(1)[:1].isupper() or m.group(1).startswith("mcp__")):
        return m.group(1), m.group(2)
    return "Bash", call.strip()


def bash_rx(pattern: str) -> str:
    return re.escape(pattern).replace(r"\*", ".*")


def path_rx(pattern: str, home: str = HOME) -> str:
    out, i = "", 0
    if pattern.startswith("**/"):
        out, i = "(?:.*/)?", 3
    elif pattern.startswith("~/"):
        out, i = re.escape(home + "/"), 2
    while i < len(pattern):
        if pattern.startswith("/**", i) and i + 3 == len(pattern):
            out += "/.*"
            i += 3
        elif pattern.startswith("**", i):
            out += ".*"
            i += 2
        elif pattern[i] == "*":
            out += "[^/]*"
            i += 1
        else:
            out += re.escape(pattern[i])
            i += 1
    return out


def expand_home(path: str, home: str = HOME) -> str:
    return home + path[1:] if path.startswith("~/") else path


def matches(rule: str, tool: str, arg: str | None, home: str = HOME) -> bool:
    rt, ra = parse_rule(rule)
    if rt.startswith("mcp__") and ra is None and tool.startswith(rt + "__"):
        return True
    if rt != tool:
        return False
    if ra is None:
        return True
    if arg is None:
        return False
    if tool == "Bash":
        return re.fullmatch(bash_rx(ra), arg, re.S) is not None
    if tool in PATH_TOOLS:
        return re.fullmatch(path_rx(ra, home), expand_home(arg, home)) is not None
    return ra == arg


def subsumes(broad: str, narrow: str) -> bool:
    """True when every call `narrow` matches is also matched by `broad` (sound for Bash: broad's * may also
    stand for narrow's *; approximate for paths). Used by lint for allow rules a deny always beats."""
    bt, ba = parse_rule(broad)
    nt, na = parse_rule(narrow)
    if bt != nt:
        return False
    if ba is None:
        return True
    if na is None:
        return False
    if bt == "Bash":
        return re.fullmatch(bash_rx(ba), na, re.S) is not None
    if bt in PATH_TOOLS:
        return re.fullmatch(path_rx(ba), expand_home(na)) is not None
    return ba == na
