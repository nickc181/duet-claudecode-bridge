"""Work mode per workspace (work_workspaces), work profiles ([work_default] + overrides), and the repo key of a workspace folder.

Run: python3 -m unittest discover -s mac/tests -v   (test_bridge.py loads the module with a throwaway config)
"""
import os
import re
import subprocess
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest import mock

from test_bridge import db

import bridge_turns

OVERRIDES = Path(__file__).resolve().parent / "work_overrides.toml"
EXAMPLE = tomllib.loads(OVERRIDES.read_text(encoding="utf-8"))


def profile(workspace: str, cfg: dict = EXAMPLE) -> dict:
    """The work profile a workspace gets under cfg (default: the example block)."""
    with mock.patch.dict(db.CFG, cfg, clear=True):
        return db.work_profile(workspace)


DEFAULT = EXAMPLE["work_default"]


def session(workspace: str, mode: str = "work") -> dict:
    return {"id": "b1", "claude_id": "c1", "name": "n", "workspace": workspace, "mode": mode, "turns": 1}


def flag_values(flags: list[str], name: str) -> list[str]:
    """The values after one flag, up to the next --flag."""
    i = flags.index(name) + 1
    out = []
    while i < len(flags) and not flags[i].startswith("--"):
        out.append(flags[i])
        i += 1
    return out


class WorkWorkspaces(unittest.TestCase):
    def test_default_is_no_work_anywhere(self):
        with mock.patch.dict(db.CFG, {}, clear=True):
            self.assertEqual(db.work_workspaces(), [])
            self.assertFalse(db.is_work(session("trusted")))
            self.assertFalse(db.is_work(session("sandboxed")))
            self.assertFalse(db.is_work(session("docs")))

    def test_listed_workspaces_get_work_mode(self):
        with mock.patch.dict(db.CFG, {"work_workspaces": ["trusted", "sandboxed", "docs"]}, clear=True):
            for w in ("trusted", "sandboxed", "docs"):
                self.assertTrue(db.is_work(session(w)), w)
            self.assertFalse(db.is_work(session("other")))

    def test_read_mode_stays_read(self):
        with mock.patch.dict(db.CFG, {"work_workspaces": ["sandboxed"]}, clear=True):
            self.assertFalse(db.is_work(session("sandboxed", "read")))

    def test_an_empty_list_means_no_work_anywhere(self):
        with mock.patch.dict(db.CFG, {"work_workspaces": []}, clear=True):
            self.assertFalse(db.is_work(session("trusted")))

    def test_the_example_block_uses_the_default_for_all(self):
        self.assertNotIn("work_workspaces", EXAMPLE, "every workspace gets work mode through [work_default]")
        self.assertIn("work_default", EXAMPLE)
        self.assertEqual(set(EXAMPLE["workspace_work_overrides"]), {"trusted", "sandboxed"}, "docs uses the default")


class WorkOverrides(unittest.TestCase):
    GLOBAL = ["WebFetch"]

    def cfg(self, **extra):
        return mock.patch.dict(db.CFG, {**EXAMPLE, "work_denied_tools": self.GLOBAL, **extra}, clear=True)

    def test_no_default_no_override_gets_exactly_the_global_flags(self):
        # The old behaviour, before [work_default]: a config without it is unchanged.
        with mock.patch.dict(db.CFG, {"work_denied_tools": self.GLOBAL}, clear=True):
            f = db.work_flags("trusted")
            self.assertEqual(f, db.work_flags())
            self.assertEqual(flag_values(f, "--disallowedTools"), self.GLOBAL)
            self.assertNotIn("--allowedTools", f)
            self.assertEqual(flag_values(f, "--append-system-prompt"), [db.WORK_RULES])

    def test_default_applies_after_the_global_list(self):
        with self.cfg():
            for w in ("docs", "anything"):
                f = db.work_flags(w)
                self.assertEqual(flag_values(f, "--disallowedTools"), self.GLOBAL + DEFAULT["denied_tools"], w)
                self.assertEqual(flag_values(f, "--allowedTools"), DEFAULT["allowed_tools"], w)
                prompt = flag_values(f, "--append-system-prompt")[0]
                self.assertTrue(prompt.startswith(db.SHARED_RULES), "the shared rules always stay")
                self.assertIn(DEFAULT["work_rules"], prompt)
                self.assertNotIn(db.WORK_TAIL, prompt)
                self.assertTrue(prompt.endswith(DEFAULT["rules"]))
                self.assertEqual(flag_values(f, "--permission-mode"), ["auto"])

    def test_profile_needs_no_global_list(self):
        with mock.patch.dict(db.CFG, EXAMPLE, clear=True):
            self.assertEqual(flag_values(db.work_flags("docs"), "--disallowedTools"), DEFAULT["denied_tools"])

    def test_read_mode_ignores_work_profiles(self):
        with self.cfg():
            for w in ("sandboxed", "trusted"):
                f = db.read_only_flags(db.JOB_RULES, w)
                self.assertNotIn("Bash(sudo *)", f)
                self.assertNotIn(DEFAULT["rules"], " ".join(f))
                self.assertEqual(flag_values(f, "--permission-mode"), ["dontAsk"])

    def test_run_turn_passes_the_workspace_flags(self):
        seen = {}

        def fake(claude_id, name, flags, *a, **k):
            seen["flags"] = flags
            return 0, "ok", ""
        with self.cfg(workspaces={"sandboxed": "/tmp", "trusted": "/tmp"}), \
                mock.patch.object(db, "workspace_dir", return_value=Path("/tmp")), \
                mock.patch.object(db, "run_bg_turn", side_effect=fake), \
                mock.patch.object(db.bridge_continue, "rules", return_value=""):
            db.run_turn(session("sandboxed"), [{"body": "hi"}])
            self.assertIn("Bash(git*push*--force*)", seen["flags"])
            self.assertEqual(flag_values(seen["flags"], "--permission-mode"), ["auto"])
            db.run_turn(session("other"), [{"body": "hi"}])
            self.assertEqual(flag_values(seen["flags"], "--permission-mode"), ["dontAsk"], "not in [workspaces]: read-only")


class DenyRuleSyntax(unittest.TestCase):
    RULE = re.compile(r"^(Edit|Write|Read|Bash)\((.+)\)$")

    def rules(self):
        o = EXAMPLE["workspace_work_overrides"]["trusted"]
        for name, lst in (("default denied", DEFAULT["denied_tools"]), ("default allowed", DEFAULT["allowed_tools"]),
                          ("trusted drop", o["denied_tools_drop"]), ("trusted add", o["denied_tools_add"])):
            for r in lst:
                yield name, r

    def test_every_rule_is_tool_and_specifier(self):
        for w, r in self.rules():
            m = self.RULE.match(r)
            self.assertIsNotNone(m, f"{w}: {r}")
            if m.group(1) in ("Edit", "Write", "Read"):
                self.assertRegex(m.group(2), r"^(~/|\*\*/)", f"{w}: file rules are home- or anywhere-anchored: {r}")
                self.assertNotIn(" ", m.group(2))

    def test_no_duplicates(self):
        for lst in (DEFAULT["denied_tools"], DEFAULT["allowed_tools"]):
            self.assertEqual(len(lst), len(set(lst)))

    # Kept in every profile, trusted included.
    ALWAYS = {"Read(~/Library/Keychains/**)", "Bash(git*push*--force*)", "Bash(git*push -f*)", "Bash(git clean*)",
              "Bash(sudo *)", "Bash(git*push* +*)", "Bash(*git*push*--all*)", "Bash(*git*push*--mirror*)",
              "Bash(*gh pr merge*--admin*)", "Bash(*--no-verify*)", "Bash(*git*config*push.default*)",
              "Edit(~/.ssh/**)", "Write(~/.ssh/**)", "Edit(~/.zshrc)", "Write(~/.claude/settings*.json)"}

    def test_required_denies(self):
        need = self.ALWAYS | {"Edit(~/Library/**)", "Edit(**/.env)", "Edit(**/.env.*)", "Write(~/Library/**)",
                              "Bash(security *)", "Bash(git*reset*--hard*)", "Bash(git*push*--delete*)",
                              "Bash(git*push* :*)", "Bash(*git*push* main)", "Bash(*git*push)"}
        self.assertLessEqual(need, set(DEFAULT["denied_tools"]))
        for w in ("sandboxed", "docs", "trusted", "newproj"):
            self.assertLessEqual(self.ALWAYS, set(profile(w)["denied_tools"]), w)

    def test_the_blanket_dotfile_denies_are_gone(self):
        for r in ("Edit(~/.*)", "Edit(~/.*/**)", "Write(~/.*)", "Write(~/.*/**)"):
            self.assertNotIn(r, DEFAULT["denied_tools"])

    def test_rules_prompt_says_the_three_things(self):
        r = DEFAULT["rules"]
        self.assertIn("only inside this workspace", r)
        self.assertIn("Never force-push", r)
        self.assertIn("--ff-only", r)

    def test_bash_patterns_hit_and_miss(self):
        # Claude Code Bash wildcards: * matches any run of characters. Check the default's patterns against samples.
        def hits(cmd):
            return any(re.fullmatch(re.escape(r[5:-1]).replace(r"\*", ".*"), cmd)
                       for r in DEFAULT["denied_tools"] if r.startswith("Bash("))
        for cmd in ("git push --force", "git push origin main --force", "git push --force-with-lease",
                    "git push -f", "git push origin -f", "git -C ~/x push --force", "git reset --hard",
                    "git reset --hard origin/main", "git clean -fdx", "git -C ~/x clean -fd", "sudo rm -rf /",
                    "sudo", "security find-generic-password -s x", "git push",
                    "git push origin +branch", "git push origin +HEAD:main", "git push origin --delete feat/x",
                    "git push origin -d feat/x", "git push origin :feat/x"):
            self.assertTrue(hits(cmd), cmd)
        for cmd in ("git push origin feat/x", "git push --follow-tags origin feat/x", "git pull --ff-only",
                    "git reset HEAD~1", "git status", "git log --oneline",
                    "git push origin HEAD:feat/x", "git push -u origin HEAD:refs/heads/feat/x",
                    "git push https://github.com/o/r.git feat/x"):
            self.assertFalse(hits(cmd), cmd)


def git_repo(root: Path) -> Path:
    root.mkdir(parents=True)
    subprocess.run(["git", "-C", str(root), "init", "-q"], check=True)
    return root


class DirKey(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = Path(tempfile.mkdtemp(prefix="duet-dirkey-")).resolve()
        cls.repo = git_repo(cls.base / "CaseRepo")
        (cls.repo / "sub").mkdir()
        os.symlink(cls.repo, cls.base / "link")
        cls.case_insensitive = (cls.base / "caserepo").exists()

    def key(self, fallback, text=""):
        """The folder's checkout key, after checking that its repo key is the same (it is a main checkout, or no repo)."""
        repo, checkout, _ = bridge_turns.place(text, fallback)
        self.assertEqual(repo, checkout)
        return checkout

    def test_repo_folder_maps_to_its_main_checkout(self):
        self.assertEqual(self.key(str(self.repo)), str(self.repo))
        self.assertEqual(self.key(str(self.repo / "sub")), str(self.repo))

    def test_symlink_shares_the_key(self):
        self.assertEqual(self.key(str(self.base / "link")), str(self.repo))

    def test_tilde_is_expanded(self):
        with mock.patch.dict("os.environ", {"HOME": str(self.base), "USERPROFILE": str(self.base)}):
            self.assertEqual(self.key("~/CaseRepo"), str(self.repo))

    def test_other_case_shares_the_key(self):
        if not self.case_insensitive:
            self.skipTest("case-sensitive file system")
        self.assertEqual(self.key(str(self.base / "caserepo")), str(self.repo))
        self.assertEqual(self.key(str(self.base / "CASEREPO")), str(self.repo))

    def test_not_a_repo_or_missing_stays_as_given(self):
        plain = self.base / "plain"
        plain.mkdir()
        self.assertEqual(self.key(str(plain)), str(plain))
        self.assertEqual(self.key("/nonexistent/x"), "/nonexistent/x")
        self.assertEqual(self.key("trusted"), "trusted")

    def test_place_fallback_is_normalized(self):
        other = str(self.base / ("caserepo" if self.case_insensitive else "link"))
        self.assertEqual(self.key(other, "no paths here"), str(self.repo))
        self.assertEqual(self.key("FB", f"edit {self.repo}/sub/x.py"), str(self.repo),
                         "a session naming the repo and one falling back to its folder share one key")

    def test_turn_place_uses_the_normalized_workspace_folder(self):
        alias = self.base / ("caserepo" if self.case_insensitive else "link")
        t = {"session": {"id": "b", "claude_id": None, "workspace": "sandboxed", "mode": "work", "turns": 0},
             "messages": [{"body": "no paths here"}]}
        with mock.patch.object(db, "workspace_dir", return_value=alias):
            self.assertEqual(db.turn_place(t), (str(self.repo), str(self.repo), False))


if __name__ == "__main__":
    unittest.main()
