"""Policy as code: mac/policy.toml (example: mac/policy.example.toml), the policy_file switch, tools/duet-policy.

Run: python3 -m unittest discover -s mac/tests -v
The equivalence check: every sample workspace's compiled flags (work, work + approval text, read), work profile,
work_workspaces and repo_work_max are byte-identical from policy.example.toml and from the same rules written as
config.toml blocks (tests/work_overrides.toml plus the read-mode allowed_tools of config.example.toml).
"""
import importlib.machinery
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest import mock

from test_bridge import db

import policy
import policy_match

MAC = Path(__file__).resolve().parents[1]
POLICY = MAC / "policy.example.toml"
FIXTURES = MAC / "policy-fixtures.example.toml"
SAMPLE_BLOCKS = Path(__file__).resolve().parent / "work_overrides.toml"
WORKSPACES = {"example": "/tmp", "trusted": "/tmp", "sandboxed": "/tmp"}

_env = os.environ.get("DUET_BRIDGE_CONFIG")
_loader = importlib.machinery.SourceFileLoader("duet_policy_cli", str(MAC / "tools" / "duet-policy"))
_spec = importlib.util.spec_from_loader("duet_policy_cli", _loader)
cli = importlib.util.module_from_spec(_spec)
_loader.exec_module(cli)
os.environ["DUET_BRIDGE_CONFIG"] = _env  # the tool points it at /dev/null for its own runs; put the test's back


def sample_config_text() -> str:
    """The sample rules as config.toml blocks: read-mode allowed_tools first, then [workspaces], then the work blocks."""
    ws = "".join(f'{w} = "{p}"\n' for w, p in WORKSPACES.items())
    # The blocks are written for macOS; PATH takes this OS's separator, as compile_policy gives it.
    blocks = re.sub(r'PATH = "[^"]*"', lambda m: m.group().replace(":", os.pathsep), SAMPLE_BLOCKS.read_text(encoding="utf-8"))
    return f'model = "opus"\nallowed_tools = ["Read", "Glob", "Grep"]\n\n[workspaces]\n{ws}\n' + blocks


def sample_config() -> dict:
    return tomllib.loads(sample_config_text())


def compiled() -> dict:
    return policy.compile_policy(policy.load(POLICY))


def policy_cfg() -> dict:
    return {"model": "opus", "workspaces": WORKSPACES, **compiled()}


# The flag hashes the sample config blocks give (the old way), per workspace and mode. The policy must give the same.
HASHES = {(ws, mode): cli.digest(cli.flags(sample_config(), ws, mode)) for ws in WORKSPACES for mode in ("work", "read")}


class Equivalence(unittest.TestCase):
    def test_hashes_from_policy_equal_the_config_blocks(self):
        for (ws, mode), want in HASHES.items():
            self.assertEqual(cli.digest(cli.flags(policy_cfg(), ws, mode)), want, f"{ws} {mode}")

    def test_byte_identical_to_the_config_blocks(self):
        old = sample_config()
        new = cli.policy_cfg(old, str(POLICY))
        for ws in WORKSPACES:
            o, n = cli.surface(old, ws), cli.surface(new, ws)
            for k in o:
                self.assertEqual(cli.canon(o[k]), cli.canon(n[k]), f"{ws} {k}")

    def test_the_sample_workspaces_differ(self):
        # the equivalence would be weak if the special cases compiled to the default
        self.assertEqual(len({HASHES[(ws, "work")] for ws in WORKSPACES}), 3)

    def test_effective_lists_are_the_flag_lists(self):
        pol = policy.load(POLICY)
        for ws in WORKSPACES:
            for mode in ("work", "read"):
                f = cli.flags(policy_cfg(), ws, mode)
                e = policy.effective(pol, ws, mode)
                self.assertEqual([r for r, _ in e["deny"]], cli.flag_values(f, "--disallowedTools"), f"{ws} {mode}")
                self.assertEqual([r for r, _ in e["allow"]], cli.flag_values(f, "--allowedTools"), f"{ws} {mode}")

    def test_lint_is_clean(self):
        self.assertEqual(policy.lint(policy.load(POLICY), list(WORKSPACES)), ([], []))


class Fixtures(unittest.TestCase):
    def test_every_fixture_holds(self):
        with mock.patch("sys.stdout"):
            self.assertEqual(cli.cmd_test(mock.Mock(fixtures=str(FIXTURES), policy=str(POLICY))), 0)

    def test_a_wrong_expectation_fails(self):
        with tempfile.NamedTemporaryFile("w", suffix=".toml", delete=False) as f:
            f.write('case = [{ ws = "example", call = "git push origin main", expect = "allow" }]\n')
        with mock.patch("sys.stdout"):
            self.assertEqual(cli.cmd_test(mock.Mock(fixtures=f.name, policy=str(POLICY))), 1)

    def test_every_default_deny_group_has_a_fixture_per_workspace(self):
        groups = policy.load(POLICY)["default"]["work"]["denied_tools"]
        cases = tomllib.loads(FIXTURES.read_text(encoding="utf-8"))["case"]
        for ws in WORKSPACES:
            for g, rules in groups.items():
                hit = [c for c in cases if c["ws"] == ws and c.get("mode", "work") == "work"
                       and any(policy_match.matches(r, *policy_match.parse_call(c["call"])) for r in rules)]
                self.assertTrue(hit, f"no fixture in {ws} hits default group {g}")


def write(text: str) -> Path:
    d = Path(tempfile.mkdtemp(prefix="policy-test-"))
    (d / "policy.toml").write_text(text)
    return d


MINI = """version = 1
[default.work]
path = ["/a", "/b"]
env = { X = "1" }
[default.work.denied_tools]
git = ["Bash(git push -f*)", "Bash(git clean*)"]
lib = ["Edit(~/Library/**)"]
[default.approval]
relayed = true
[workspace.mf.work]
drop = ["group:lib", "Bash(git clean*)"]
add = ["Edit(~/Library/Keychains/**)"]
[workspace.mf.approval]
channels = ["c1"]
"""


class Compile(unittest.TestCase):
    def test_shape_and_groups(self):
        c = policy.compile_policy(tomllib.loads(MINI))
        self.assertEqual(c["work_default"], {"denied_tools": ["Bash(git push -f*)", "Bash(git clean*)", "Edit(~/Library/**)"],
                                             "env": {"PATH": os.pathsep.join(["/a", "/b"]), "X": "1"}, "relayed_approval": True})
        self.assertEqual(c["workspace_work_overrides"]["mf"], {
            "denied_tools_drop": ["Edit(~/Library/**)", "Bash(git clean*)"],
            "denied_tools_add": ["Edit(~/Library/Keychains/**)"], "relayed_approval_channels": ["c1"]})
        self.assertNotIn("allowed_tools", c)

    def test_errors(self):
        bad = {
            "unknown key": MINI.replace('relayed = true', 'relayed = true\nrelayd = false'),
            "no version": MINI.replace("version = 1", ""),
            "path and env PATH": MINI.replace('env = { X = "1" }', 'env = { PATH = "/x" }'),
            "unknown group": MINI.replace("group:lib", "group:nope"),
            "relayed not bool": MINI.replace("relayed = true", 'relayed = "yes"'),
        }
        for why, text in bad.items():
            with self.assertRaises(policy.PolicyError, msg=why):
                policy.compile_policy(tomllib.loads(text))

    def test_lint_unknown_drop_is_an_error_and_duplicates_warn(self):
        errors, _ = policy.lint(tomllib.loads(MINI.replace('"Bash(git clean*)"]\nadd', '"Bash(git clen*)"]\nadd')))
        self.assertTrue(any("git clen" in e for e in errors), errors)
        _, warnings = policy.lint(tomllib.loads(MINI.replace('add = [', 'add = ["Bash(git push -f*)", ')))
        self.assertTrue(any("listed twice" in w for w in warnings), warnings)
        _, warnings = policy.lint(tomllib.loads(MINI + '[workspace.mf.work.allow_add]\nx = ["Bash(git push -f origin x)"]\n'))
        self.assertTrue(any("can never apply" in w for w in warnings), warnings)


class Switch(unittest.TestCase):
    def test_absent_changes_nothing(self):
        cfg = {"work_default": {"denied_tools": ["X"]}}
        policy.overlay(cfg, Path("/nonexistent"))
        self.assertEqual(cfg, {"work_default": {"denied_tools": ["X"]}})

    def test_set_compiles_in_place(self):
        d = write(MINI)
        cfg = {"policy_file": "policy.toml", "workspaces": {"mf": "/tmp"}}
        policy.overlay(cfg, d)
        self.assertEqual(cfg["work_default"]["env"]["PATH"], os.pathsep.join(["/a", "/b"]))

    def test_fails_closed(self):
        d = write(MINI)
        for cfg in ({"policy_file": "policy.toml", "work_default": {}},             # rule key also in config.toml
                    {"policy_file": "missing.toml"},                               # no file
                    {"policy_file": str(write(MINI.replace('"Bash(git clean*)"]\nadd', '"Bash(nope)"]\nadd')) / "policy.toml")}):
            with self.assertRaises(policy.PolicyError, msg=str(cfg)):
                policy.overlay(cfg, d)

    def test_the_runner_will_not_start_on_a_broken_policy(self):
        d = write("version = 1\n[default]\nbogus = 1\n")
        (d / "config.toml").write_text(f'policy_file = "policy.toml"\nlog_file = "{(d / "log").as_posix()}"\n')
        r = subprocess.run([sys.executable, "-c", "import bridge_common"], cwd=MAC, capture_output=True, text=True,
                           env={**os.environ, "DUET_BRIDGE_CONFIG": str(d / "config.toml"), "PYTHONDONTWRITEBYTECODE": "1"})
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("unknown key(s) bogus", r.stderr)

    def test_the_runner_loads_a_good_policy(self):
        d = write(POLICY.read_text(encoding="utf-8"))
        (d / "config.toml").write_text(f'policy_file = "policy.toml"\nlog_file = "{(d / "log").as_posix()}"\n'
                                       '[workspaces]\nexample = "/tmp"\ntrusted = "/tmp"\nsandboxed = "/tmp"\n')
        code = "import bridge_common as b, json; print(json.dumps(b.work_flags('sandboxed')))"
        r = subprocess.run([sys.executable, "-c", code], cwd=MAC, capture_output=True, text=True,
                           env={**os.environ, "DUET_BRIDGE_CONFIG": str(d / "config.toml"), "PYTHONDONTWRITEBYTECODE": "1"})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(cli.hashlib.sha256(r.stdout.strip().encode()).hexdigest()[:12], HASHES[("sandboxed", "work")])


class Import(unittest.TestCase):
    def test_import_round_trips_with_and_without_the_source_text(self):
        keys = {k: v for k, v in compiled().items()}
        cfg = {"workspaces": WORKSPACES, **keys}
        for text in ("", None):
            out = policy.import_config(cfg, text or "")
            self.assertEqual(policy.compile_policy(tomllib.loads(out)), keys)

    def test_import_keeps_the_signed_approval_settings(self):
        # A config that trusts a signing key: mode, public_keys and a workspace's keys survive the round trip.
        keys = json.loads(json.dumps(compiled()))
        kid, pub = "example-key-1", "A" * 43       # placeholder: base64url of 32 zero bytes
        keys["work_default"].update(approval_mode="both", approval_public_keys={kid: pub})
        keys.setdefault("workspace_work_overrides", {}).setdefault("sandboxed", {}).update(
            approval_mode="signed", approval_keys=[kid])
        out = policy.import_config({"workspaces": WORKSPACES, **keys})
        self.assertEqual(policy.compile_policy(tomllib.loads(out)), keys)
        p = tomllib.loads(out)
        self.assertEqual(p["default"]["approval"]["mode"], "both")
        self.assertEqual(p["default"]["approval"]["public_keys"], {kid: pub})
        ap = p["workspace"]["sandboxed"]["approval"]
        self.assertEqual((ap["mode"], ap["keys"]), ("signed", [kid]))

    def test_comment_lines_become_groups(self):
        text = 'x = 1\n[work_default]\ndenied_tools = [\n  # git stuff\n  "A", "B",\n  # more\n  "C"]\n'
        out = policy.import_config(tomllib.loads(text), text)
        g = tomllib.loads(out)["default"]["work"]["denied_tools"]
        self.assertEqual(list(g.values()), [["A", "B"], ["C"]])
        self.assertEqual(list(g), ["git_stuff", "more"])


class Match(unittest.TestCase):
    def test_parse_call(self):
        self.assertEqual(policy_match.parse_call("git push -f"), ("Bash", "git push -f"))
        self.assertEqual(policy_match.parse_call("ls"), ("Bash", "ls"))
        self.assertEqual(policy_match.parse_call("Edit(~/x)"), ("Edit", "~/x"))
        self.assertEqual(policy_match.parse_call("WebFetch"), ("WebFetch", None))

    def test_rules(self):
        m = policy_match.matches
        self.assertTrue(m("Bash", "Bash", "anything"))
        self.assertTrue(m("Bash(*git*push* main)", "Bash", "git push origin main"))
        self.assertFalse(m("Bash(*git*push* main)", "Bash", "git push origin feat/main"))
        self.assertTrue(m("Read(~/.*/**)", "Read", "~/.ssh/id"))
        self.assertFalse(m("Edit(~/Library/*)", "Edit", "~/Library/a/b"))
        self.assertTrue(m("Edit(**/.env)", "Edit", "/tmp/p/.env"))
        self.assertTrue(m("mcp__cal", "mcp__cal__list", None))


if __name__ == "__main__":
    unittest.main()


class StageConfig(unittest.TestCase):
    TEXT = '''url = "https://example.invalid"   # kept
allowed_tools = ["Read",
  "Grep"]
denied_tools = ["Bash"]   # gone
model = "opus"

[workspaces]
mf = "/tmp"

[workspace_overrides.mf]
allowed_tools = ["Read"]

[work_default]
denied_tools = [
  # a group
  "Bash(sudo *)"]

[job_env]
X = "1"

[workspace_work_overrides.mf]
denied_tools_drop = ["Bash(sudo *)"]
'''

    def test_moves_the_rule_blocks_out_and_keeps_the_rest(self):
        staged = policy.stage_config(self.TEXT)
        cfg = tomllib.loads(staged)
        self.assertEqual(cfg, {"url": "https://example.invalid", "model": "opus", "policy_file": "policy.toml",
                               "workspaces": {"mf": "/tmp"}, "job_env": {"X": "1"}})
        self.assertIn('url = "https://example.invalid"   # kept\n', staged)
        self.assertLess(staged.index("policy_file"), staged.index("[workspaces]"))

    def test_config_stages_to_the_same_flags(self):
        # The sample rules as config.toml blocks, written to a temp dir and staged from there.
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "config.toml"
            path.write_text(sample_config_text())
            text = path.read_text(encoding="utf-8")
        staged = cli.cli_cfg_from_staged(policy.stage_config(text), str(POLICY))
        expected = cli.policy_cfg(tomllib.loads(text), str(POLICY))
        for ws in WORKSPACES:
            self.assertEqual(cli.canon(list(cli.surface(staged, ws).values())),
                             cli.canon(list(cli.surface(expected, ws).values())), ws)

    def test_staging_twice_gives_the_same_result(self):
        for text in (self.TEXT, sample_config_text()):
            once = policy.stage_config(text)
            self.assertEqual(policy.stage_config(once), once)
            self.assertEqual(once.count("policy_file ="), 1)

    def test_staging_a_config_with_another_policy_file_is_refused(self):
        once = policy.stage_config(self.TEXT, "other.toml")
        with self.assertRaises(policy.PolicyError):
            policy.stage_config(once, "policy.toml")
