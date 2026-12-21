"""One default work profile for every workspace ([work_default]), special cases in [workspace_work_overrides.<ws>]
(replace / denied_tools_drop / denied_tools_add / allowed_tools_add), and the trusted example special case.

Run: python3 -m unittest discover -s mac/tests -v
The matchers model Claude Code's rules (Bash: * matches any run of characters; Edit/Write/Read: gitignore-style paths,
~/ is home, * stays inside one folder, ** crosses folders; a deny wins over an allow). They check our lists, not Claude
Code itself.
"""
import re
import unittest
from pathlib import Path
from unittest import mock

from test_bridge import db
from test_work_workspaces import DEFAULT, EXAMPLE, flag_values, profile, session

HOME = "/home/example"
WORKSPACES = {"trusted": "/tmp", "sandboxed": "/tmp", "docs": "/tmp"}
TR = profile("trusted")


def bash_hit(rules: list[str], cmd: str) -> bool:
    return any(re.fullmatch(re.escape(r[5:-1]).replace(r"\*", ".*"), cmd, re.S) for r in rules if r.startswith("Bash("))


def path_rx(pattern: str) -> str:
    out, i = "", 0
    if pattern.startswith("**/"):
        out, i = "(?:.*/)?", 3
    elif pattern.startswith("~/"):
        out, i = re.escape(HOME + "/"), 2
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


def file_denied(rules: list[str], tool: str, path: str) -> bool:
    path = path.replace("~", HOME, 1) if path.startswith("~/") else path
    return any(re.fullmatch(path_rx(r[len(tool) + 1:-1]), path) for r in rules if r.startswith(tool + "("))


def verdict(cmd: str, p: dict) -> str:
    if bash_hit(p["denied_tools"], cmd):
        return "deny"
    return "allow" if bash_hit(p["allowed_tools"], cmd) else "classifier"


class DefaultEverywhere(unittest.TestCase):
    def test_a_workspace_with_no_override_gets_the_default(self):
        for w in ("docs", "anything"):
            p = profile(w)
            for k in ("denied_tools", "allowed_tools", "rules", "env", "work_rules", "relayed_approval"):
                self.assertEqual(p[k], DEFAULT[k], f"{w}: {k}")

    def test_a_new_made_up_workspace_gets_work_mode_with_no_extra_config(self):
        with mock.patch.dict(db.CFG, {**EXAMPLE, "workspaces": {**WORKSPACES, "newproj": "/tmp"}}, clear=True):
            self.assertEqual(db.work_workspaces(), ["trusted", "sandboxed", "docs", "newproj"])
            self.assertTrue(db.is_work(session("newproj")))
            self.assertFalse(db.is_work(session("newproj", "read")))
            self.assertFalse(db.is_work(session("not-in-workspaces")))
            f = db.work_flags("newproj")
            self.assertEqual(flag_values(f, "--disallowedTools"), DEFAULT["denied_tools"])
            self.assertEqual(flag_values(f, "--permission-mode"), ["auto"])

    def test_work_workspaces_still_works_when_set(self):
        base = {**EXAMPLE, "workspaces": {**WORKSPACES, "newproj": "/tmp"}}
        with mock.patch.dict(db.CFG, {**base, "work_workspaces": ["sandboxed"]}, clear=True):
            self.assertTrue(db.is_work(session("sandboxed")))
            self.assertFalse(db.is_work(session("newproj")), "an explicit list still narrows")
        with mock.patch.dict(db.CFG, {**base, "work_workspaces": "*"}, clear=True):
            self.assertTrue(db.is_work(session("newproj")))
        with mock.patch.dict(db.CFG, {**base, "work_workspaces": ["*"]}, clear=True):
            self.assertTrue(db.is_work(session("newproj")))
        with mock.patch.dict(db.CFG, {"workspaces": WORKSPACES}, clear=True):
            self.assertEqual(db.work_workspaces(), [], "no default, no list: no work mode anywhere")
        with mock.patch.dict(db.CFG, {"workspaces": WORKSPACES, "work_workspaces": "*"}, clear=True):
            self.assertEqual(db.work_workspaces(), list(WORKSPACES))


class OverrideSemantics(unittest.TestCase):
    CFG = {"work_default": {"denied_tools": ["A", "B", "C"], "allowed_tools": ["X"], "rules": "default rules",
                            "work_rules": "default work", "env": {"K": "1"}, "relayed_approval": True},
           "workspace_work_overrides": {
               "rep": {"denied_tools": ["Z"], "rules": "special rules", "env": {"J": "2"}, "relayed_approval": False},
               "dropadd": {"denied_tools_drop": ["B", "nope"], "denied_tools_add": ["D", "B2"],
                           "allowed_tools_add": ["Y"]},
               "both": {"denied_tools": ["P", "Q"], "denied_tools_drop": ["P"], "denied_tools_add": ["R"]},
               "putback": {"denied_tools_drop": ["A"], "denied_tools_add": ["A"]}}}

    def p(self, w):
        return profile(w, self.CFG)

    def test_set_keys_replace_the_default(self):
        p = self.p("rep")
        self.assertEqual(p["denied_tools"], ["Z"])
        self.assertEqual((p["rules"], p["env"], p["relayed_approval"]), ("special rules", {"J": "2"}, False))
        self.assertEqual((p["allowed_tools"], p["work_rules"]), (["X"], "default work"), "unset keys keep the default")

    def test_drop_and_add(self):
        p = self.p("dropadd")
        self.assertEqual(p["denied_tools"], ["A", "C", "D", "B2"])
        self.assertEqual(p["allowed_tools"], ["X", "Y"])
        self.assertEqual(p["rules"], "default rules")

    def test_drop_and_add_apply_after_a_replace(self):
        self.assertEqual(self.p("both")["denied_tools"], ["Q", "R"])

    def test_add_can_put_back_a_dropped_rule(self):
        self.assertEqual(self.p("putback")["denied_tools"], ["B", "C", "A"])

    def test_unknown_drops_are_reported(self):
        with mock.patch.dict(db.CFG, self.CFG, clear=True):
            self.assertEqual(db.unknown_drops("dropadd"), ["nope"])
            self.assertEqual(db.unknown_drops("both"), [])

    def test_flags_use_the_merged_profile(self):
        with mock.patch.dict(db.CFG, {**self.CFG, "work_denied_tools": ["G"]}, clear=True):
            f = db.work_flags("dropadd")
            self.assertEqual(flag_values(f, "--disallowedTools"), ["G", "A", "C", "D", "B2"])
            self.assertEqual(flag_values(f, "--allowedTools"), ["X", "Y"])

    def test_without_a_default_an_override_works_as_before(self):
        cfg = {"workspace_work_overrides": {"w": {"denied_tools": ["S"], "rules": "r"}}, "work_denied_tools": ["G"]}
        with mock.patch.dict(db.CFG, cfg, clear=True):
            f = db.work_flags("w")
            self.assertEqual(flag_values(f, "--disallowedTools"), ["G", "S"])
            self.assertNotIn("--allowedTools", f)
            self.assertEqual(flag_values(f, "--append-system-prompt"), [db.WORK_RULES + "\nr"])


class FileRules(unittest.TestCase):
    def test_job_scratch_and_memory_are_writable(self):
        for w in ("sandboxed", "docs", "trusted"):
            d = profile(w)["denied_tools"]
            for tool in ("Write", "Edit"):
                for path in ("~/.claude/jobs/0f78bd9a/tmp/scan.py",
                             "~/.claude/projects/-home-example-code-my-project/memory/MEMORY.md",
                             "~/.claude/scheduled-tasks/x.json", *(() if w == "sandboxed" else ("~/code/my-site/app.ts",))):
                    self.assertFalse(file_denied(d, tool, path), f"{w}: {tool} {path}")

    def test_sensitive_dotfiles_are_denied(self):
        for w in ("sandboxed", "trusted", "newproj"):
            d = profile(w)["denied_tools"]
            for tool in ("Write", "Edit"):
                for path in ("~/.ssh/id_ed25519", "~/.ssh/config", "~/.aws/credentials", "~/.gnupg/x", "~/.config/gh/hosts.yml",
                             "~/.gitconfig", "~/.git-credentials", "~/.netrc", "~/.npmrc", "~/.zshrc", "~/.zprofile",
                             "~/.zshenv", "~/.bashrc", "~/.bash_profile", "~/.profile", "~/.claude.json",
                             "~/.claude/settings.json", "~/.claude/settings.local.json", "~/.claude/hooks/h.sh",
                             "~/.claude/agents/a.md", "~/.claude/commands/c.md", "~/.claude/skills/s/SKILL.md",
                             "~/Library/Keychains/login.keychain-db"):
                    self.assertTrue(file_denied(d, tool, path), f"{w}: {tool} {path}")
            self.assertTrue(file_denied(d, "Read", "~/Library/Keychains/login.keychain-db"), w)

    def test_default_denies_library_and_env_writes(self):
        d = DEFAULT["denied_tools"]
        for path in ("~/Library/LaunchAgents/com.x.plist", "/home/x/repo/.env", "/r/apps/mobile/.env.local"):
            self.assertTrue(file_denied(d, "Write", path), path)
            self.assertTrue(file_denied(d, "Edit", path), path)
        self.assertFalse(file_denied(d, "Write", "/r/.env.example.md/x"))


class Trusted(unittest.TestCase):
    def test_every_drop_names_a_default_rule(self):
        with mock.patch.dict(db.CFG, EXAMPLE, clear=True):
            self.assertEqual(db.unknown_drops("trusted"), [])

    def test_todays_flows_are_not_denied(self):
        # Flows the trusted example loosens on purpose.
        for cmd in ("git push -q origin main", "git push origin main", "git -C /home/example/code/my-site push origin main",
                    "git push", "git push origin HEAD", "git push -u origin",
                    "git push origin --delete auto/g2-month-null", "git push origin :auto/x",
                    "git reset -q --hard 2e1b448", "git reset --hard HEAD",
                    "gh api -X PUT repos/example-org/my-site/branches/main/protection --input /tmp/bp.json",
                    "security find-generic-password -a mysite -s mysite.API_KEY",
                    "security add-generic-password -U -a myapp -s myapp.TRIGGER_ID -w x",
                    "launchctl kickstart -k gui/501/com.example.web",
                    "git push origin feat/x", "gh pr create --base main", "gh pr merge 3 --merge"):
            self.assertNotEqual(verdict(cmd, TR), "deny", cmd)
        for tool in ("Write", "Edit"):
            for path in ("~/Library/LaunchAgents/com.example.rc.plist", "~/code/my-project/.env",
                         "~/code/my-site/apps/mobile/.env.local"):
                self.assertFalse(file_denied(TR["denied_tools"], tool, path), f"{tool} {path}")

    def test_the_rest_of_the_default_still_binds(self):
        for cmd in ("git push --force origin main", "git push -f origin x", "git push origin +main",
                    "git push --force-with-lease origin main", "git push --all origin", "git push --mirror origin",
                    "git push --prune origin", "git config push.default upstream", "git config remote.origin.push x",
                    "git clean -fdx", "git -C ~/x clean -fd", "sudo ls", "gh pr merge 3 --merge --admin",
                    "gh pr merge 3 --merge --delete-branch", "git commit --no-verify -m x", "git commit -n -m x",
                    "git -c core.hooksPath=/dev/null push origin x", "HUSKY=0 git push origin x"):
            self.assertEqual(verdict(cmd, TR), "deny", cmd)
        for tool in ("Write", "Edit", "Read"):
            self.assertTrue(file_denied(TR["denied_tools"], tool, "~/Library/Keychains/login.keychain-db"), tool)

    def test_text(self):
        for want in ("other local repos under ~/code", "Never force-push", "--ff-only", "reset --hard only to recover"):
            self.assertIn(want, TR["rules"])
        self.assertNotIn("only inside this workspace", TR["rules"])
        self.assertTrue(TR["work_rules"].startswith(DEFAULT["work_rules"]))
        self.assertIn("standing", TR["work_rules"])
        self.assertIn("example-org/my-site", TR["work_rules"])

    def test_keeps_homebrew_last(self):
        path = TR["env"]["PATH"].split(":")
        self.assertLess(path.index("/usr/bin"), path.index("/opt/homebrew/bin"), "Homebrew last")
        self.assertTrue(TR["relayed_approval"])
        self.assertEqual(TR["allowed_tools"], DEFAULT["allowed_tools"])

    def test_run_turn_uses_the_trusted_profile(self):
        seen = {}

        def fake(claude_id, name, flags, *a, **k):
            seen["flags"] = flags
            return 0, "ok", ""
        with mock.patch.dict(db.CFG, {**EXAMPLE, "workspaces": WORKSPACES}, clear=True), \
                mock.patch.object(db, "workspace_dir", return_value=Path("/tmp")), \
                mock.patch.object(db, "run_bg_turn", side_effect=fake), \
                mock.patch.object(db.bridge_continue, "rules", return_value=""):
            db.run_turn(session("trusted"), [{"body": "hi"}])
        denied = flag_values(seen["flags"], "--disallowedTools")
        self.assertEqual(denied, TR["denied_tools"])
        self.assertNotIn("Bash(*git*push* main)", denied)
        self.assertIn("Bash(*git*push*--force*)", denied)
        self.assertIn(TR["rules"], flag_values(seen["flags"], "--append-system-prompt")[0])


if __name__ == "__main__":
    unittest.main()
