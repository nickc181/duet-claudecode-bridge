"""The sandboxed example override ([workspace_work_overrides.sandboxed] in work_overrides.toml): production/account and
other-project denies, the duet/* remote-branch delete wrapper, the tool PATH, relayed approval only from team-approvals,
and other workspaces unchanged.

Run: python3 -m unittest discover -s mac/tests -v
The matchers model Claude Code's rules (see test_default_profile.py); they check our lists, not Claude Code itself.
"""
import copy
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from test_bridge import db
from test_default_profile import bash_hit, file_denied
from test_work_workspaces import DEFAULT, EXAMPLE, flag_values, profile, session

import bridge_approval

SANDBOXED = profile("sandboxed")
O = EXAMPLE["workspace_work_overrides"]["sandboxed"]
WRAPPER = Path(__file__).resolve().parents[1] / "tools" / "duet-delete-branch"
ABS_WRAPPER = "/home/example/tools/duet-bridge/mac/tools/duet-delete-branch"
# Windows cannot start a script itself. Claude Code's shell there is Git's Bash; plain "bash" may be the one of WSL.
GIT_BASH = [str(Path(subprocess.run(["git", "--exec-path"], capture_output=True, text=True, check=True).stdout.strip())
                .parents[2] / "bin" / "bash.exe")] if os.name == "nt" else []
WITHOUT_SANDBOXED = copy.deepcopy(EXAMPLE)
del WITHOUT_SANDBOXED["workspace_work_overrides"]["sandboxed"]


def verdict(cmd: str, p: dict = SANDBOXED) -> str:
    if bash_hit(p["denied_tools"], cmd):
        return "deny"
    return "allow" if bash_hit(p["allowed_tools"], cmd) else "classifier"


class Profile(unittest.TestCase):
    def test_built_on_the_default(self):
        self.assertNotIn("denied_tools_drop", O, "sandboxed keeps every default deny")
        self.assertEqual(SANDBOXED["denied_tools"], DEFAULT["denied_tools"] + O["denied_tools_add"])
        self.assertEqual(SANDBOXED["allowed_tools"], DEFAULT["allowed_tools"] + O["allowed_tools_add"])
        self.assertIs(SANDBOXED["relayed_approval"], True)
        self.assertEqual(SANDBOXED["relayed_approval_channels"], ["team-approvals"])

    def test_every_rule_is_well_formed(self):
        for r in O["denied_tools_add"] + O["allowed_tools_add"]:
            self.assertRegex(r, r"^(Bash|Edit|Write|Read)\(.+\)$", r)
        self.assertEqual(len(set(O["denied_tools_add"])), len(O["denied_tools_add"]), "no duplicates")

    def test_flags(self):
        with mock.patch.dict(db.CFG, EXAMPLE, clear=True):
            f = db.work_flags("sandboxed")
        self.assertEqual(flag_values(f, "--disallowedTools"), SANDBOXED["denied_tools"])
        self.assertEqual(flag_values(f, "--allowedTools"), SANDBOXED["allowed_tools"])
        env = json.loads(flag_values(f, "--settings")[0])["env"]
        self.assertEqual(env["PATH"], O["env"]["PATH"])
        self.assertEqual((env["GH_PROMPT_DISABLED"], env["GIT_TERMINAL_PROMPT"]), ("1", "0"))
        prompt = flag_values(f, "--append-system-prompt")[0]
        self.assertTrue(prompt.startswith(db.SHARED_RULES))
        self.assertIn(O["work_rules"], prompt)
        self.assertNotIn(DEFAULT["work_rules"], prompt)
        self.assertTrue(prompt.endswith(O["rules"]))


class Commands(unittest.TestCase):
    def test_denied(self):
        for cmd in (
            # production / account
            "gh workflow run deploy.yml", "gh workflow run deploy.yml -f environment=staging", "gh workflow enable deploy.yml",
            "gh secret set FOO", "gh secret set FOO --body x", "gh secret delete FOO", "gh variable set DEPLOY_AUTO_ENABLED --body false",
            "gh variable delete X", "/opt/homebrew/bin/gh secret set X", "gh release create v1.2.3-alpha",
            "gh repo edit --visibility public", "gh repo delete example-org/example-app --yes",
            "kubectl get pods", "kubectl", "/usr/local/bin/kubectl apply -f x.yaml", "eksctl delete cluster x",
            "helm upgrade --install app infra/helm/app", "helm install x y", "helm uninstall app",
            "helm --kube-context prod upgrade app x", "helm rollback app 3", "/opt/homebrew/bin/helm upgrade app x",
            "terraform apply", "terraform apply -auto-approve", "terraform -chdir=infra/environments/staging apply",
            "terraform destroy", "terraform import aws_s3_bucket.b b", "terraform state rm x", "terraform taint x",
            "aws s3 ls", "aws bedrock list-foundation-models", "aws", "/usr/local/bin/aws sts get-caller-identity",
            "aws-vault exec prod -- ls", "npx wrangler deploy", "wrangler secret put X", "pnpm exec wrangler deploy",
            "stripe listen", "stripe", "npx stripe trigger payment_intent.succeeded",
            "docker run stripe/stripe-cli listen",
            # force-with-lease, tags, raw remote delete (default), main (default), PRs on another repo
            "git push --force-with-lease origin duet/x", "git push origin duet/x --force-with-lease=duet/x:abc",
            "git push --force-if-includes origin duet/x", "git push origin --tags", "git push --follow-tags origin duet/x",
            "git push origin refs/tags/v1.0.0-alpha", "git push origin tag v1.0.0-alpha",
            "git push origin --delete duet/x", "git push origin :duet/x", "git push origin -d duet/x",
            "git push origin main", "git push origin HEAD:main", "gh pr merge 12 --merge --admin",
            "gh pr merge 12 --merge --repo example-org/other", "gh pr merge 12 -R example-org/other --merge",
            "gh pr create --repo example-org/other --title t",
            # other projects by path
            "cat ~/code/other-project/README.md", "git -C ~/code/private-notes status", "ls /home/example/code/other-project",
            "cd ~/code/other-project && git log", "python3 ~/code/private-notes/run.py"):
            self.assertEqual(verdict(cmd), "deny", cmd)

    def test_allowed_with_no_approval_step(self):
        for cmd in ("git push origin duet/fix-x", "git push -u origin duet/fix-x", "gh pr create",
                    "gh pr create --base main --head duet/fix-x --title t --body b", "gh pr merge 12 --merge",
                    "/opt/homebrew/bin/gh pr merge 12 --merge",
                    f"{ABS_WRAPPER} duet/fix-x", "~/tools/duet-bridge/mac/tools/duet-delete-branch duet/fix-x",
                    # the wrapper's own name check is the guard; the rule lets any argument reach it
                    f"{ABS_WRAPPER} feature/someone-else"):
            self.assertEqual(verdict(cmd), "allow", cmd)

    def test_left_to_the_classifier(self):
        for cmd in ("git fetch origin", "git pull --ff-only", "git checkout -b duet/x origin/main", "git rebase origin/main",
                    "git commit -m 'Fix aws region lookup; helm chart upgrade notes; stripe webhook test'",
                    "helm lint infra/helm/app/", "helm template infra/helm/app", "terraform fmt -check",
                    "terraform validate", "docker info", "docker compose -f docker-compose.test.yml up -d",
                    "uv run pytest tests -q", "pnpm --filter ui exec playwright test", "npx playwright test",
                    "psql -h localhost -U app app_test", "gh pr view 12", "gh pr checks 12",
                    "gh pr comment 12 --body ok", "gh run rerun 123", "duet-delete-branch duet/x",
                    "grep -rn kubectl infra"):
            self.assertEqual(verdict(cmd), "classifier", cmd)


class Files(unittest.TestCase):
    def test_other_projects_are_off_limits(self):
        d = SANDBOXED["denied_tools"]
        for path in ("~/code/other-project/STATUS.md", "~/code/private-notes/a.md",
                     "~/tools/duet-bridge/mac/config.toml", "~/tools/duet-bridge/mac/tools/duet-delete-branch"):
            for tool in ("Edit", "Write", "Read"):
                self.assertTrue(file_denied(d, tool, path), f"{tool} {path}")

    def test_its_own_repo_is_open(self):
        d = SANDBOXED["denied_tools"]
        for path in ("~/code/sandboxed-app/services/gateway/app.py", "~/code/sandboxed-app/.claude/worktrees/x/README.md",
                     "~/code/sandboxed-app/.claude/duet-runs/runs.log", "~/.claude/jobs/0f78bd9a/tmp/x.py"):
            for tool in ("Edit", "Write", "Read"):
                self.assertFalse(file_denied(d, tool, path), f"{tool} {path}")
        self.assertTrue(file_denied(d, "Edit", "~/code/sandboxed-app/.env"), "default .env deny still applies")


class Wrapper(unittest.TestCase):
    """Runs the real script against a throwaway bare repository standing in for origin."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(self.tmp.name)
        self.origin, self.work = t / "origin.git", t / "work"
        self.env = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1",
                    "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
                    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}
        self.git("init", "-q", "--bare", str(self.origin), cwd=t)
        self.git("init", "-q", "-b", "main", str(self.work), cwd=t)
        self.git("commit", "-q", "--allow-empty", "-m", "x")
        self.git("remote", "add", "origin", str(self.origin))
        # (no "Duet/up" branch here: on a case-insensitive disk the bare repo would file it under duet/)
        for b in ("main", "duet/fix-x", "duet/a/b", "feature/someone-else", "duetx"):
            self.git("push", "-q", "origin", f"HEAD:refs/heads/{b}")

    def tearDown(self):
        self.tmp.cleanup()

    def git(self, *args, cwd=None):
        return subprocess.run(["git", *args], cwd=cwd or self.work, env=self.env, check=True, capture_output=True, text=True)

    def run_wrapper(self, *args, cwd=None):
        return subprocess.run([*GIT_BASH, str(WRAPPER), *args], cwd=cwd or self.work, env=self.env, capture_output=True, text=True)

    def remote_branches(self):
        out = self.git("ls-remote", "--heads", "origin").stdout
        return sorted(line.split("refs/heads/", 1)[1] for line in out.splitlines())

    def test_is_executable_and_matches_the_allow_rule(self):
        self.assertTrue(os.access(WRAPPER, os.X_OK))
        self.assertTrue(ABS_WRAPPER.endswith("/mac/tools/duet-delete-branch"))

    def test_deletes_a_duet_branch(self):
        for name, gone in (("duet/fix-x", "duet/fix-x"), ("refs/heads/duet/a/b", "duet/a/b")):
            r = self.run_wrapper(name)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertNotIn(gone, self.remote_branches())
        self.assertEqual(self.remote_branches(), ["duetx", "feature/someone-else", "main"])

    def test_refuses_everything_else(self):
        before = self.remote_branches()
        for args in (("main",), ("feature/someone-else",), ("duetx",), ("Duet/up",), ("duet/",), ("duet/../main",),
                     ("duet/x..y",), ("duet//x",), ("duet/x/",), ("duet/x.lock",), ("duet/.x",), ("duet/x y",),
                     ("duet/x;rm",), ("duet/$(id)",), ("--delete",), ("-d", "duet/fix-x"), ("duet/fix-x", "main"),
                     (), (":duet/fix-x",), ("+duet/fix-x",), ("origin/duet/fix-x",), ("duet/-x",)):
            r = self.run_wrapper(*args)
            self.assertEqual(r.returncode, 2, f"{args}: {r.stdout}{r.stderr}")
            self.assertIn("duet-delete-branch:", r.stderr, args)
        self.assertEqual(self.remote_branches(), before, "nothing deleted")

    def test_refuses_a_branch_origin_does_not_have(self):
        r = self.run_wrapper("duet/never-pushed")
        self.assertEqual(r.returncode, 2)
        self.assertIn("origin has no branch duet/never-pushed", r.stderr)

    def test_refuses_without_origin_or_outside_a_repo(self):
        self.git("remote", "remove", "origin")
        r = self.run_wrapper("duet/fix-x")
        self.assertEqual(r.returncode, 2)
        self.assertIn("no remote named origin", r.stderr)
        r = self.run_wrapper("duet/fix-x", cwd=self.tmp.name)
        self.assertEqual(r.returncode, 2)


CH_BLOCK = '''OWNER-APPROVAL
source: cmsg_01ABCxyz23
action: push duet/roadmap-guard and open the PR
quote: "Yes, push it and open the PR"
channel: team-approvals'''
NO_CH = "\n".join(CH_BLOCK.splitlines()[:4])


class Channel(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.log = Path(self.tmp.name) / "relayed-approvals.jsonl"
        self.patch = mock.patch.object(bridge_approval, "APPROVALS_LOG", self.log)
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def lines(self):
        return [json.loads(x) for x in self.log.read_text(encoding="utf-8").splitlines()] if self.log.exists() else []

    def rules(self, body, p=SANDBOXED):
        return bridge_approval.turn_rules(session("sandboxed"), [{"id": "msg_1", "body": body}], p)

    def test_parse_reads_the_channel_in_any_field_order(self):
        [b] = bridge_approval.parse(CH_BLOCK)
        self.assertEqual((b["channel"], b["ok"]), ("team-approvals", True))
        body = "OWNER-APPROVAL\nchannel: team-approvals\nquote: \"go\"\naction: merge PR 7\nsource: cmsg_0123456789"
        [b] = bridge_approval.parse(body)
        self.assertEqual((b["channel"], b["action"], b["ok"]), ("team-approvals", "merge PR 7", True))
        [b] = bridge_approval.parse(NO_CH)
        self.assertEqual((b["channel"], b["ok"]), ("", True), "the channel line is optional at parse time")

    def test_accepts_only_its_channel(self):
        text = self.rules(CH_BLOCK)
        self.assertIn("Logged this turn (these count):", text)
        self.assertIn("| channel: team-approvals", text)
        for body in (CH_BLOCK.replace("team-approvals", "#Team-Approvals"),):
            self.assertIn("Logged this turn (these count):", self.rules(body))
        self.assertEqual([x["status"] for x in self.lines()], ["accepted", "accepted"])
        self.assertEqual(self.lines()[0]["channel"], "team-approvals")

    def test_rejects_a_missing_or_other_channel(self):
        for body in (NO_CH, CH_BLOCK.replace("team-approvals", "general"),
                     CH_BLOCK.replace("team-approvals", "team-approvals-2"), CH_BLOCK.replace("channel: team-approvals", "channel:")):
            text = self.rules(body)
            self.assertIn("No OWNER-APPROVAL block was logged this turn", text, body)
            self.assertIn("channel must be one of: team-approvals", text, body)
        self.assertEqual([x["status"] for x in self.lines()], ["rejected"] * 4)
        self.assertTrue(all("channel must be one of" in x["reason"] for x in self.lines()))

    def test_malformed_reason_wins_over_channel(self):
        text = self.rules(CH_BLOCK.replace("cmsg_01ABCxyz23", "nope"))
        self.assertIn("bad source id: must be cmsg_", text)

    def test_other_workspaces_need_no_channel(self):
        for w in ("docs", "trusted", "newproj"):
            p = profile(w)
            self.assertNotIn("relayed_approval_channels", p, w)
            self.assertIn("Logged this turn (these count):", self.rules(NO_CH, p), w)

    def test_run_turn_on_sandboxed(self):
        seen = {}

        def fake(claude_id, name, flags, *a, **k):
            seen["flags"] = flags
            return 0, "ok", ""
        cfg = {"workspaces": {"trusted": "/tmp", "sandboxed": "/tmp", "docs": "/tmp"}, **EXAMPLE}
        for body, want in ((CH_BLOCK, "Logged this turn (these count):"), (NO_CH, "Rejected (these do NOT count):")):
            with mock.patch.dict(db.CFG, cfg, clear=True), \
                    mock.patch.object(db, "workspace_dir", return_value=Path("/tmp")), \
                    mock.patch.object(db, "run_bg_turn", side_effect=fake), \
                    mock.patch.object(db.bridge_continue, "rules", return_value=""):
                db.run_turn(session("sandboxed"), [{"id": "msg_9", "body": body}])
            prompt = flag_values(seen["flags"], "--append-system-prompt")[0]
            self.assertIn(want, prompt)
            self.assertIn(bridge_approval.RULE, prompt)
            self.assertIn("Step 3, refused unless the user's own words, typed in this session", prompt)


class Rules(unittest.TestCase):
    def test_work_rules(self):
        r = O["work_rules"]
        for want in ("example-org/example-app", "duet/<something>", "gh pr merge <number> --merge", "--no-verify",
                     "pre-push", "duet-delete-branch", "Step 3", "the user's own words", "a relayed block does not count",
                     "--force-with-lease", "production deploys", ".env", "outside ~/code/sandboxed-app"):
            self.assertIn(want, r)

    def test_rules(self):
        r = O["rules"]
        for want in ("Stay inside ~/code/sandboxed-app", ".claude/worktrees/", "Never commit on main",
                     "Rebase only your own", "3600 seconds", "nohup", ".claude/duet-runs/runs.log", "pid", "run id",
                     "Never print, move or commit secrets"):
            self.assertIn(want, r)

    def test_relay_cannot_cover_step_3(self):
        # The relayed-approval text says deny rules still bind; the rules add that step 3 needs the user's own words.
        self.assertIn("never covers credentials", bridge_approval.RULE)
        self.assertIn("(a relayed block does not count)", O["work_rules"])


class Path_(unittest.TestCase):
    def test_path_has_the_system_folders_and_no_home_paths(self):
        path = O["env"]["PATH"].split(":")
        for d in ("/usr/bin", "/bin", "/opt/homebrew/bin"):
            self.assertIn(d, path)
        self.assertFalse([d for d in path if d.startswith(("/Users/", "/home/"))], "no machine-specific folders")


class OthersUnchanged(unittest.TestCase):
    def test_other_work_profiles_are_byte_identical(self):
        for w in ("trusted", "docs", "newproj"):
            self.assertEqual(profile(w), profile(w, WITHOUT_SANDBOXED), w)
            with mock.patch.dict(db.CFG, EXAMPLE, clear=True):
                a = db.work_flags(w)
            with mock.patch.dict(db.CFG, WITHOUT_SANDBOXED, clear=True):
                b = db.work_flags(w)
            self.assertEqual(a, b, w)

    def test_read_mode_is_unaffected(self):
        read = {"workspace_overrides": {"sandboxed": {"allowed_tools": ["Read"], "denied_tools": ["Edit"], "rules": "ro"}},
                "workspaces": {"sandboxed": "/tmp", "trusted": "/tmp"}}
        for w in ("sandboxed", "trusted"):
            with mock.patch.dict(db.CFG, {**EXAMPLE, **read}, clear=True):
                a = db.read_only_flags(db.JOB_RULES, w)
            with mock.patch.dict(db.CFG, {**WITHOUT_SANDBOXED, **read}, clear=True):
                b = db.read_only_flags(db.JOB_RULES, w)
            self.assertEqual(a, b, w)
            self.assertNotIn("team-approvals", " ".join(a))
        with mock.patch.dict(db.CFG, {**EXAMPLE, **read}, clear=True):
            self.assertFalse(db.is_work(session("sandboxed", "read")))


if __name__ == "__main__":
    unittest.main()
