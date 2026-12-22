"""Policy as code (docs/POLICY.md): mac/policy.toml holds every rule that decides what a bridge session may do, and compiles
into exactly the config keys the runner has always read (POLICY_KEYS), so read_only_flags / work_profile / work_flags
are unchanged and the result can be proven byte-identical to the old config blocks (tools/duet-policy diff).

Switch: policy_file = "policy.toml" in config.toml (a path relative to config.toml, or absolute). Absent: the old
blocks in config.toml are read exactly as before, so rollback is removing that one line. When it is set, config.toml
must not also set any POLICY_KEYS, and any error (parse, unknown key, unknown drop, ...) stops the runner at start:
fail closed, never a half-read policy.

File shape (every rule list may be a plain list or a table of named groups, concatenated in file order):

    version = 1
    [default]                      work_workspaces, work_denied_tools          (top-level keys of the same name)
    [default.read]                 allowed_tools, denied_tools                 (top-level allowed_tools/denied_tools)
    [default.work]                 denied_tools, allowed_tools, path, env, work_rules, rules     ([work_default])
    [default.approval]             relayed, channels            (relayed_approval / relayed_approval_channels)
    [workspace.<ws>.read]          allowed_tools, denied_tools, path, env, rules      ([workspace_overrides.<ws>])
    [workspace.<ws>.work]          denied_tools, allowed_tools (replace), drop, add, allow_add, path, env,
                                   work_rules, rules, repo_work_max                   ([workspace_work_overrides.<ws>])
    [workspace.<ws>.approval]      relayed, channels

path = [...] is env.PATH joined with ":" (";" on Windows) and put first in env. drop may name "group:<name>", a group of
[default.work.denied_tools]. Semantics are the old ones: a workspace key replaces the default's, then drop removes,
add / allow_add append."""
import json
import os
import re
import tomllib
from pathlib import Path

import policy_match

POLICY_KEYS = ("allowed_tools", "denied_tools", "workspace_overrides", "work_default", "workspace_work_overrides",
               "work_workspaces", "work_denied_tools")
RULE_KEYS = {"allowed_tools", "denied_tools", "drop", "add", "allow_add", "work_denied_tools"}
SCHEMA = {
    "default": {"work_workspaces", "work_denied_tools", "read", "work", "approval"},
    "default.read": {"allowed_tools", "denied_tools"},
    "default.work": {"denied_tools", "allowed_tools", "path", "env", "work_rules", "rules"},
    "approval": {"relayed", "channels", "mode", "public_keys"},
    "workspace.approval": {"relayed", "channels", "mode", "keys"},
    "workspace": {"read", "work", "approval"},
    "workspace.read": {"allowed_tools", "denied_tools", "path", "env", "rules"},
    "workspace.work": {"denied_tools", "allowed_tools", "drop", "add", "allow_add", "path", "env", "work_rules",
                       "rules", "repo_work_max"},
}


class PolicyError(Exception):
    pass


# ---- compile ----

def _check_keys(t: dict, kind: str, where: str) -> None:
    if not isinstance(t, dict):
        raise PolicyError(f"{where} must be a table")
    bad = sorted(set(t) - SCHEMA[kind])
    if bad:
        raise PolicyError(f"{where}: unknown key(s) {', '.join(bad)} (allowed: {', '.join(sorted(SCHEMA[kind]))})")


def rules_with_labels(value, label: str) -> list[tuple[str, str]]:
    """A rule list or a table of named groups -> [(rule, "label.group[i]")], in file order."""
    if isinstance(value, list):
        groups = {"": value}
    elif isinstance(value, dict):
        groups = value
    else:
        raise PolicyError(f"{label} must be a list of rules or a table of named groups")
    out = []
    for g, lst in groups.items():
        if not isinstance(lst, list) or not all(isinstance(r, str) for r in lst):
            raise PolicyError(f"{label}{'.' + g if g else ''} must be a list of strings")
        out += [(r, f"{label}{'.' + g if g else ''}[{i}]") for i, r in enumerate(lst)]
    return out


def _rules(value, label: str) -> list[str]:
    return [r for r, _ in rules_with_labels(value, label)]


def _env(t: dict, where: str) -> dict | None:
    env = t.get("env")
    if env is not None and (not isinstance(env, dict) or not all(isinstance(v, str) for v in env.values())):
        raise PolicyError(f"{where}.env must be a table of strings")
    if "path" not in t:
        return dict(env) if env is not None else None
    path = t["path"]
    if not isinstance(path, list) or not all(isinstance(p, str) for p in path):
        raise PolicyError(f"{where}.path must be a list of folders")
    if env and "PATH" in env:
        raise PolicyError(f"{where}: set PATH either in path or in env, not both")
    return {"PATH": os.pathsep.join(path), **(env or {})}


def _text(t: dict, key: str, where: str) -> None:
    if key in t and not isinstance(t[key], str):
        raise PolicyError(f"{where}.{key} must be a string")


APPROVAL_MODES = ("text", "signed", "both")


def _approval(t: dict, where: str, workspace: bool = False) -> dict:
    _check_keys(t, "workspace.approval" if workspace else "approval", where)
    out = {}
    if "relayed" in t:
        if not isinstance(t["relayed"], bool):
            raise PolicyError(f"{where}.relayed must be true or false")
        out["relayed_approval"] = t["relayed"]
    if "channels" in t:
        if not isinstance(t["channels"], list) or not all(isinstance(c, str) for c in t["channels"]):
            raise PolicyError(f"{where}.channels must be a list of channel names")
        out["relayed_approval_channels"] = list(t["channels"])
    if "mode" in t:
        if t["mode"] not in APPROVAL_MODES:
            raise PolicyError(f"{where}.mode must be one of: {', '.join(APPROVAL_MODES)}")
        out["approval_mode"] = t["mode"]
    if "public_keys" in t:
        keys = t["public_keys"]
        if not isinstance(keys, dict):
            raise PolicyError(f"{where}.public_keys must be a table of key id = base64url public key")
        for kid, k in keys.items():
            if not isinstance(k, str) or len(_b64u(k)) != 32:
                raise PolicyError(f"{where}.public_keys.{kid} must be the base64url (no padding) of a 32-byte Ed25519 key")
        out["approval_public_keys"] = dict(keys)
    if "keys" in t:
        if not isinstance(t["keys"], list) or not all(isinstance(k, str) for k in t["keys"]):
            raise PolicyError(f"{where}.keys must be a list of key ids from default.approval.public_keys")
        out["approval_keys"] = list(t["keys"])
    return out


def _b64u(s: str) -> bytes:
    import base64
    if not re.fullmatch(r"[A-Za-z0-9_-]*", s):
        return b""
    try:
        return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))
    except ValueError:
        return b""


def default_groups(pol: dict) -> dict:
    d = pol.get("default", {}).get("work", {}).get("denied_tools", [])
    return d if isinstance(d, dict) else {}


def _drops(value, pol: dict, where: str) -> list[str]:
    out = []
    groups = default_groups(pol)
    for r in _rules(value, where):
        if r.startswith("group:"):
            if r[6:] not in groups:
                raise PolicyError(f"{where}: {r} names no group of default.work.denied_tools")
            out += groups[r[6:]]
        else:
            out.append(r)
    return out


def compile_policy(pol: dict) -> dict:
    """policy.toml (parsed) -> the POLICY_KEYS dict the runner's loader reads. Keys absent from the policy stay absent."""
    if pol.get("version") != 1:
        raise PolicyError("policy: version = 1 is required")
    bad = sorted(set(pol) - {"version", "default", "workspace"})
    if bad:
        raise PolicyError(f"policy: unknown top-level key(s) {', '.join(bad)}")
    out: dict = {}
    d = pol.get("default", {})
    _check_keys(d, "default", "default")
    if "work_workspaces" in d:
        ww = d["work_workspaces"]
        if not (ww == "*" or (isinstance(ww, list) and all(isinstance(w, str) for w in ww))):
            raise PolicyError('default.work_workspaces must be "*" or a list of workspace names')
        out["work_workspaces"] = ww
    if "work_denied_tools" in d:
        out["work_denied_tools"] = _rules(d["work_denied_tools"], "default.work_denied_tools")
    if "read" in d:
        r = d["read"]
        _check_keys(r, "default.read", "default.read")
        for k in ("allowed_tools", "denied_tools"):
            if k in r:
                out[k] = _rules(r[k], f"default.read.{k}")
    if "work" in d or "approval" in d:
        w = d.get("work", {})
        _check_keys(w, "default.work", "default.work")
        prof: dict = {}
        for k in ("denied_tools", "allowed_tools"):
            if k in w:
                prof[k] = _rules(w[k], f"default.work.{k}")
        env = _env(w, "default.work")
        if env is not None:
            prof["env"] = env
        for k in ("work_rules", "rules"):
            _text(w, k, "default.work")
            if k in w:
                prof[k] = w[k]
        prof.update(_approval(d.get("approval", {}), "default.approval"))
        out["work_default"] = prof
    for ws, t in pol.get("workspace", {}).items():
        where = f"workspace.{ws}"
        _check_keys(t, "workspace", where)
        if "read" in t:
            r = t["read"]
            _check_keys(r, "workspace.read", f"{where}.read")
            o: dict = {}
            for k in ("allowed_tools", "denied_tools"):
                if k in r:
                    o[k] = _rules(r[k], f"{where}.read.{k}")
            env = _env(r, f"{where}.read")
            if env is not None:
                o["env"] = env
            _text(r, "rules", f"{where}.read")
            if "rules" in r:
                o["rules"] = r["rules"]
            out.setdefault("workspace_overrides", {})[ws] = o
        if "work" in t or "approval" in t:
            w = t.get("work", {})
            _check_keys(w, "workspace.work", f"{where}.work")
            o = {}
            for k in ("denied_tools", "allowed_tools"):
                if k in w:
                    o[k] = _rules(w[k], f"{where}.work.{k}")
            if "drop" in w:
                o["denied_tools_drop"] = _drops(w["drop"], pol, f"{where}.work.drop")
            if "add" in w:
                o["denied_tools_add"] = _rules(w["add"], f"{where}.work.add")
            if "allow_add" in w:
                o["allowed_tools_add"] = _rules(w["allow_add"], f"{where}.work.allow_add")
            env = _env(w, f"{where}.work")
            if env is not None:
                o["env"] = env
            for k in ("work_rules", "rules"):
                _text(w, k, f"{where}.work")
                if k in w:
                    o[k] = w[k]
            if "repo_work_max" in w:
                if not isinstance(w["repo_work_max"], int) or isinstance(w["repo_work_max"], bool):
                    raise PolicyError(f"{where}.work.repo_work_max must be a whole number")
                o["repo_work_max"] = w["repo_work_max"]
            o.update(_approval(t.get("approval", {}), f"{where}.approval", workspace=True))
            out.setdefault("workspace_work_overrides", {})[ws] = o
    return out


def load(path: Path) -> dict:
    try:
        return tomllib.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise PolicyError(f"policy file {path}: {e}") from e


# ---- effective rules with their source (explain) ----

def effective(pol: dict, ws: str, mode: str) -> dict:
    """{"deny": [(rule, label)], "allow": [...], "dropped": [(rule, default label, drop label)]} for one workspace,
    the same lists (same order) the runner's flags carry; the tests check that against the real flag builders."""
    d = pol.get("default", {})
    t = pol.get("workspace", {}).get(ws, {})
    if mode == "read":
        o = t.get("read", {})
        r = d.get("read", {})
        allow = (rules_with_labels(o["allowed_tools"], f"workspace.{ws}.read.allowed_tools") if "allowed_tools" in o
                 else rules_with_labels(r["allowed_tools"], "default.read.allowed_tools") if "allowed_tools" in r
                 else [(x, "built-in DEFAULT_ALLOWED") for x in _builtin("DEFAULT_ALLOWED")])
        deny = (rules_with_labels(o["denied_tools"], f"workspace.{ws}.read.denied_tools") if "denied_tools" in o
                else rules_with_labels(r["denied_tools"], "default.read.denied_tools") if "denied_tools" in r
                else [(x, "built-in DEFAULT_DENIED") for x in _builtin("DEFAULT_DENIED")])
        return {"deny": deny, "allow": allow, "dropped": []}
    w = d.get("work", {})
    o = t.get("work", {})
    base = (rules_with_labels(o["denied_tools"], f"workspace.{ws}.work.denied_tools") if "denied_tools" in o
            else rules_with_labels(w.get("denied_tools", []), "default.work.denied_tools"))
    drop_labels: dict[str, str] = {}
    if "drop" in o:
        groups = default_groups(pol)
        for r, lab in rules_with_labels(o["drop"], f"workspace.{ws}.work.drop"):
            for x in (groups.get(r[6:], []) if r.startswith("group:") else [r]):
                drop_labels.setdefault(x, lab)
    deny = [(r, lab) for r, lab in base if r not in drop_labels]
    dropped = [(r, lab, drop_labels[r]) for r, lab in base if r in drop_labels]
    deny += rules_with_labels(o.get("add", []), f"workspace.{ws}.work.add")
    allow = (rules_with_labels(o["allowed_tools"], f"workspace.{ws}.work.allowed_tools") if "allowed_tools" in o
             else rules_with_labels(w.get("allowed_tools", []), "default.work.allowed_tools"))
    allow += rules_with_labels(o.get("allow_add", []), f"workspace.{ws}.work.allow_add")
    front = rules_with_labels(d.get("work_denied_tools", []), "default.work_denied_tools")
    return {"deny": front + deny, "allow": allow, "dropped": dropped}


def _builtin(name: str) -> list[str]:
    import bridge_common
    return list(getattr(bridge_common, name))


# ---- lint ----

def lint(pol: dict, workspaces: list[str] | None = None) -> tuple[list[str], list[str]]:
    """(errors, warnings). Errors stop the runner at start when policy_file is set."""
    errors, warnings = [], []
    try:
        compiled = compile_policy(pol)
    except PolicyError as e:
        return [str(e)], []
    default_deny = compiled.get("work_default", {}).get("denied_tools", [])
    for ws, o in compiled.get("workspace_work_overrides", {}).items():
        base = o.get("denied_tools", default_deny)
        for r in o.get("denied_tools_drop", []):
            if r not in base:
                errors.append(f"workspace.{ws}.work.drop: {r!r} is not in the rules it drops from (typo?)")
    known = set(compiled.get("work_default", {}).get("approval_public_keys", {}))
    for ws, o in compiled.get("workspace_work_overrides", {}).items():
        for k in o.get("approval_keys", []):
            if k not in known:
                errors.append(f"workspace.{ws}.approval.keys: {k!r} is not in default.approval.public_keys")
    profiles = [compiled.get("work_default", {}), *compiled.get("workspace_work_overrides", {}).values()]
    if any(p.get("approval_mode") in ("signed", "both") for p in profiles) and not known:
        warnings.append("approval mode signed/both is set but default.approval.public_keys is empty: no token can verify")
    names = set(workspaces or []) | set(pol.get("workspace", {}))
    if workspaces is not None:
        for ws in sorted(set(pol.get("workspace", {})) - set(workspaces)):
            warnings.append(f"workspace.{ws}: not in [workspaces] of config.toml, so it is never used")
    for ws in sorted(names) or ["(default)"]:
        for mode in ("work", "read"):
            e = effective(pol, ws, mode)
            for kind in ("deny", "allow"):
                seen: dict[str, str] = {}
                for r, lab in e[kind]:
                    if r in seen:
                        warnings.append(f"{ws} {mode}: {r!r} listed twice ({seen[r]} and {lab})")
                    seen.setdefault(r, lab)
            for a, alab in e["allow"]:
                for dr, dlab in e["deny"]:
                    if policy_match.subsumes(dr, a):
                        warnings.append(f"{ws} {mode}: allow {a!r} ({alab}) can never apply: deny {dr!r} ({dlab})")
                        break
    return errors, sorted(set(warnings), key=warnings.index)


# ---- the runner's switch ----

def overlay(cfg: dict, config_dir: Path) -> None:
    """Called by bridge_common right after config.toml is read: with policy_file set, compile the policy into cfg in
    place (fail closed on any error); without it, do nothing."""
    name = cfg.get("policy_file")
    if not name:
        return
    clash = [k for k in POLICY_KEYS if k in cfg]
    if clash:
        raise PolicyError(f"config.toml sets policy_file and also {', '.join(clash)}: move them into the policy file")
    path = Path(name).expanduser()
    path = path if path.is_absolute() else config_dir / path
    pol = load(path)
    errors, _ = lint(pol, list(cfg.get("workspaces", {})))
    if errors:
        raise PolicyError(f"policy file {path}: " + "; ".join(errors))
    cfg.update(compile_policy(pol))


def split_config(cfg: dict) -> tuple[dict, dict]:
    """(config without the policy keys, the policy keys): what a config.toml looks like once its policy moved out."""
    return ({k: v for k, v in cfg.items() if k not in POLICY_KEYS}, {k: cfg[k] for k in POLICY_KEYS if k in cfg})


# ---- import: config.toml blocks -> policy.toml text ----

ITEM_WIDTH = 118


def _q(s: str) -> str:
    return json.dumps(s, ensure_ascii=False)


def _ml(s: str) -> str:
    if "'''" not in s and not s.endswith("'") and "\r" not in s:
        return "'''\n" + s + "'''"
    return _q(s)


def _array(items: list[str], indent: str = "  ") -> str:
    if not items:
        return "[]"
    lines, cur = [], ""
    for it in (_q(x) + "," for x in items):
        if cur and len(indent) + len(cur) + 1 + len(it) > ITEM_WIDTH:
            lines.append(indent + cur)
            cur = it
        else:
            cur = f"{cur} {it}" if cur else it
    lines.append(indent + cur)
    return "[\n" + "\n".join(lines) + "\n]"


def _inline(d: dict) -> str:
    return "{ " + ", ".join(f"{k} = {_q(v)}" for k, v in d.items()) + " }"


class _Source:
    """The text of config.toml, to carry its comments into policy.toml: the comment block above a table or a key,
    and the comment lines inside a rule array, which become group names."""

    def __init__(self, text: str):
        self.lines = text.splitlines()

    def _table(self, name: str) -> int | None:
        hdr = f"[{name}]"
        for i, line in enumerate(self.lines):
            if line.strip() == hdr:
                return i
        return None if name else -1

    def _key(self, table: str, key: str) -> int | None:
        start = self._table(table)
        if start is None:
            return None
        for i in range(start + 1, len(self.lines)):
            s = self.lines[i].strip()
            if s.startswith("[") and not s.startswith("[[") and s.endswith("]") and "=" not in s:
                return None
            if re.match(rf"^{re.escape(key)}\s*=", s):
                return i
        return None

    def comments_above(self, i: int | None) -> list[str]:
        out = []
        j = (i or 0) - 1
        while i is not None and j >= 0 and self.lines[j].strip().startswith("#"):
            out.insert(0, self.lines[j].strip())
            j -= 1
        return out

    def table_comments(self, table: str) -> list[str]:
        return self.comments_above(self._table(table))

    def key_comments(self, table: str, key: str) -> list[str]:
        return self.comments_above(self._key(table, key))

    def groups(self, table: str, key: str, value: list[str]) -> list[tuple[str, list[str], list[str]]] | None:
        """[(name, comment lines, rules)] split at the comment lines inside the array, or None if it has none (or the
        split does not give back exactly `value`)."""
        i = self._key(table, key)
        if i is None:
            return None
        acc, j = [], i
        while j < len(self.lines):
            acc.append(self.lines[j])
            try:
                tomllib.loads("\n".join(acc))
                break
            except tomllib.TOMLDecodeError:
                j += 1
        body = acc[:]
        body[0] = body[0].split("[", 1)[1]
        chunks: list[tuple[list[str], list[str]]] = [([], [])]
        for line in body:
            if line.strip().startswith("#"):
                if chunks[-1][1]:
                    chunks.append(([], []))
                chunks[-1][0].append(line.strip())
            else:
                chunks[-1][1].append(line)
        if len(chunks) == 1 and not chunks[0][0]:
            return None
        out, used = [], set()
        for n, (com, lines) in enumerate(chunks):
            text = "\n".join(lines)
            last = n == len(chunks) - 1
            try:
                rules = tomllib.loads("v = [" + text + ("" if last else "\n]"))["v"]
            except tomllib.TOMLDecodeError:
                return None
            if not rules and not com:
                continue
            name = _slug(com[0] if com else "base", used)
            out.append((name, com, rules))
        if [r for _, _, rs in out for r in rs] != value:
            return None
        return out


STOP = {"the", "a", "an", "and", "or", "of", "to", "no", "not", "only", "is", "are", "in", "on", "for", "stays",
        "stay", "that", "this", "with", "its", "it", "be", "need", "must", "so", "also", "here", "they", "all"}


def _slug(comment: str, used: set) -> str:
    words = [w for w in re.findall(r"[a-z0-9]+", comment.lower().lstrip("# ")) if w not in STOP]
    name = "_".join(words[:3]) or "group"
    base, n = name, 2
    while name in used:
        name, n = f"{base}_{n}", n + 1
    used.add(name)
    return name


def import_config(cfg: dict, text: str = "") -> str:
    """policy.toml text that compiles back to exactly cfg's POLICY_KEYS (checked here before returning)."""
    src = _Source(text)
    _, keys = split_config(cfg)
    out = ["# Duet Bridge policy (mac/policy.toml): every rule that decides what a bridge session may do.",
           "# Read by the runner only when config.toml has policy_file = \"policy.toml\" (see mac/policy.py for the",
           "# shape and the merge rules). Check a change with: mac/tools/duet-policy lint / diff / test / explain.",
           "", "version = 1", ""]

    def rules_block(table_toml: str, src_table: str, key: str, value: list[str], toml_key: str | None = None) -> tuple[str, str]:
        """(inline line for the table, or "") and (group sub-table text, or "")."""
        tk = toml_key or key
        com = src.key_comments(src_table, key)
        groups = src.groups(src_table, key, value)
        if not groups:
            return "\n".join(com + [f"{tk} = {_array(value)}"]), ""
        parts = [f"[{table_toml}.{tk}]"] + [f"# {c[1:].strip()}" if c.startswith("#") else c for c in com]
        for name, gcom, rules in groups:
            parts += gcom + [f"{name} = {_array(rules)}"]
        return "", "\n".join(parts)

    def table(name: str, scalars: list[str], subs: list[str], comments: list[str] = ()) -> None:
        scalars = [s for s in scalars if s]
        subs = [s for s in subs if s]
        if not scalars and not subs:
            return
        out.extend(list(comments) + [f"[{name}]"] + scalars + [""])
        for s in subs:
            out.extend([s, ""])

    def env_lines(env: dict | None, src_table: str) -> list[str]:
        if env is None:
            return []
        com = src.key_comments(src_table, "env")
        if env and next(iter(env)) == "PATH":
            rest = {k: v for k, v in env.items() if k != "PATH"}
            return com + [f"path = {_array(env['PATH'].split(os.pathsep))}"] + ([f"env = {_inline(rest)}"] if rest else [])
        return com + [f"env = {_inline(env)}"]

    def text_lines(o: dict, src_table: str, keys=("work_rules", "rules")) -> list[str]:
        return [ln for k in keys if k in o for ln in src.key_comments(src_table, k) + [f"{k} = {_ml(o[k])}"]]

    dflt = [f"work_workspaces = {_q(keys['work_workspaces']) if isinstance(keys['work_workspaces'], str) else _array(keys['work_workspaces'])}"] if "work_workspaces" in keys else []
    subs = []
    if "work_denied_tools" in keys:
        line, sub = rules_block("default", "", "work_denied_tools", keys["work_denied_tools"])
        dflt.append(line)
        subs.append(sub)
    out.extend(["[default]"] + [x for x in dflt if x] + [""])
    out.extend(s for s in subs if s)
    rd_lines, rd_subs = [], []
    for k in ("allowed_tools", "denied_tools"):
        if k in keys:
            line, sub = rules_block("default.read", "", k, keys[k])
            rd_lines.append(line)
            rd_subs.append(sub)
    table("default.read", rd_lines, rd_subs, ["# Read mode (dontAsk: anything not allowed is refused)."])
    wd = keys.get("work_default")
    if wd is not None:
        lines, subs = [], []
        for k in ("denied_tools", "allowed_tools"):
            if k in wd:
                line, sub = rules_block("default.work", "work_default", k, wd[k])
                lines.append(line)
                subs.append(sub)
        lines += env_lines(wd.get("env"), "work_default") + text_lines(wd, "work_default")
        table("default.work", lines, subs, src.table_comments("work_default"))
        ap = [f"relayed = {'true' if wd['relayed_approval'] else 'false'}"] if "relayed_approval" in wd else []
        ap += [f"channels = {_array(wd['relayed_approval_channels'])}"] if "relayed_approval_channels" in wd else []
        ap += [f"mode = {json.dumps(wd['approval_mode'])}"] if "approval_mode" in wd else []
        ap += ["public_keys = { " + ", ".join(f"{json.dumps(k)} = {json.dumps(v)}" for k, v in
                                               wd["approval_public_keys"].items()) + " }"] if "approval_public_keys" in wd else []
        table("default.approval", ap, [], ["# Relayed approval (OWNER-APPROVAL blocks, mac/bridge_approval.py)."])
    order = list(cfg.get("workspaces", {}))
    names = order + [w for w in {**keys.get("workspace_overrides", {}), **keys.get("workspace_work_overrides", {})}
                     if w not in order]
    for ws in names:
        ro = keys.get("workspace_overrides", {}).get(ws)
        wo = keys.get("workspace_work_overrides", {}).get(ws)
        if ro is None and wo is None:
            out.extend([f"# workspace {ws}: the defaults, no special case.", ""])
            continue
        if ro is not None:
            st = f"workspace_overrides.{ws}"
            lines, subs = [], []
            for k in ("allowed_tools", "denied_tools"):
                if k in ro:
                    line, sub = rules_block(f"workspace.{ws}.read", st, k, ro[k])
                    lines.append(line)
                    subs.append(sub)
            lines += env_lines(ro.get("env"), st) + text_lines(ro, st, ("rules",))
            table(f"workspace.{ws}.read", lines, subs, src.table_comments(st))
        if wo is not None:
            st = f"workspace_work_overrides.{ws}"
            lines, subs = [], []
            for k, tk in (("denied_tools", None), ("allowed_tools", None), ("denied_tools_drop", "drop"),
                          ("denied_tools_add", "add"), ("allowed_tools_add", "allow_add")):
                if k in wo:
                    line, sub = rules_block(f"workspace.{ws}.work", st, k, wo[k], tk)
                    lines.append(line)
                    subs.append(sub)
            lines += env_lines(wo.get("env"), st) + text_lines(wo, st)
            lines += [f"repo_work_max = {wo['repo_work_max']}"] if "repo_work_max" in wo else []
            table(f"workspace.{ws}.work", lines, subs, src.table_comments(st))
            ap = [f"relayed = {'true' if wo['relayed_approval'] else 'false'}"] if "relayed_approval" in wo else []
            ap += [f"channels = {_array(wo['relayed_approval_channels'])}"] if "relayed_approval_channels" in wo else []
            ap += [f"mode = {json.dumps(wo['approval_mode'])}"] if "approval_mode" in wo else []
            ap += [f"keys = {_array(wo['approval_keys'])}"] if "approval_keys" in wo else []
            table(f"workspace.{ws}.approval", ap, [])
    result = "\n".join(out).rstrip() + "\n"
    if compile_policy(tomllib.loads(result)) != keys:
        raise PolicyError("import: the generated policy does not compile back to the config's rules (bug)")
    return result


# ---- stage-config: a config.toml with its rule blocks moved out (switching to policy_file) ----

def stage_config(text: str, policy_name: str = "policy.toml") -> str:
    """config.toml text without the POLICY_KEYS (top-level rule arrays and the [work_default],
    [workspace_overrides.*], [workspace_work_overrides.*] tables), with policy_file = <policy_name> added before the
    first table. Everything else (url, token_file, timeouts, [workspaces], ...) is kept byte for byte. Idempotent: a
    config that already sets policy_file = <policy_name> gets no second line (another name is a PolicyError)."""
    lines = text.splitlines(keepends=True)
    out, i, in_policy_table = [], 0, False
    rule_tables = ("work_default", "workspace_overrides", "workspace_work_overrides")
    top_keys = {"allowed_tools", "denied_tools", "work_workspaces", "work_denied_tools"}
    seen_table = False
    while i < len(lines):
        s = lines[i].strip()
        m = re.match(r"^\[([A-Za-z0-9_.\-]+)\]\s*(#.*)?$", s)
        if m:
            seen_table = True
            in_policy_table = m.group(1).split(".")[0] in rule_tables
            if in_policy_table:
                i += 1
                continue
        if in_policy_table:
            i += 1
            continue
        k = re.match(r"^([A-Za-z0-9_]+)\s*=", s)
        if k and not seen_table and k.group(1) in top_keys:
            acc = []
            while i < len(lines):
                acc.append(lines[i])
                i += 1
                try:
                    tomllib.loads("".join(acc))
                    break
                except tomllib.TOMLDecodeError:
                    continue
            continue
        out.append(lines[i])
        i += 1
    staged = "".join(out)
    have = tomllib.loads(staged).get("policy_file")
    if have is None:
        first = re.search(r"^\[", staged, re.M)
        line = f'policy_file = "{policy_name}"   # the rules live in {policy_name} (mac/policy.py); remove this line to roll back\n'
        staged = staged[:first.start()] + line + "\n" + staged[first.start():] if first else staged + line
    elif have != policy_name:
        raise PolicyError(f"stage-config: the config already sets policy_file = {have!r}, not {policy_name!r}")
    cfg = tomllib.loads(staged)
    left = [k for k in POLICY_KEYS if k in cfg]
    if left:
        raise PolicyError(f"stage-config: still sets {', '.join(left)}")
    return staged
