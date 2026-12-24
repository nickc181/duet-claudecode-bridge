"""The policy file lock (policy_lock.py): sessions may read the runner's config.toml, policy.toml and the lock itself, not
change them. The macOS and the Windows rules both run on every OS here; only the tests in RealHook use this one's paths.

KNOWN_GAPS is what docs/REFERENCE.md says the lock does not catch. A gap that gets closed must leave both."""
import base64
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from test_bridge import db

import bridge_common
import policy_lock

MAC = Path(__file__).resolve().parents[1]


def posix_lock(fold=True):
    root = "/Users/ann/code/duet"
    return policy_lock.Lock([f"{root}/mac/config.toml", f"{root}/mac/policy.toml", f"{root}/mac/policy_lock.py"],
                            windows=False, fold=fold, home="/Users/ann", native=False,
                            repo_of=lambda d: next((r for r in (root + "-fix", root + "/.worktrees/x", root)
                                                    if (d + "/").lower().startswith(r + "/") or (d + "/").startswith(r + "/")), None))


def windows_lock():
    root = "C:/Users/Ann Lee/code/duet"
    return policy_lock.Lock([r"C:\Users\Ann Lee\code\duet\windows\config.toml", r"C:\Users\Ann Lee\code\duet\windows\policy.toml",
                             r"C:\Users\Ann Lee\code\duet\mac\policy_lock.py"],
                            windows=True, fold=True, home=r"C:\Users\Ann Lee", native=False,
                            repo_of=lambda d: next((r for r in (root + "-fix", root)
                                                    if (d + "/").lower().startswith(r.lower() + "/")), None))


# {F}: a locked file, {N}: its name, {D}: its folder, {R}: the runner's checkout. Shell commands that must be refused.
SHELL = (
    "cp /tmp/x {F}", "cp -p /tmp/x {F}", "/bin/cp /tmp/x {F}", "mv /tmp/x {F}", "mv {F} /tmp/x", "rm {F}", "rm -f {F}",
    "cp /tmp/{N} {D}/", "cp -t {D} /tmp/{N}", "mv /tmp/{N} {D}", "cp /tmp/new/* {D}/",
    "sed -i '' s/a/b/ {F}", "sed -i.bak -e s/a/b/ {F}", "sed -E -i '' s/a/b/ {F}", "sed --in-place s/a/b/ {F}",
    "tee {F}", "echo x | tee -a {F}", "echo x > {F}", "echo x >> {F}", "echo x >{F}", "echo x >| {F}", "echo x &> {F}", "ls nope 2>{F}",
    "cat <<'EOF' > {F}\ndon't\nEOF", "install -m 600 /tmp/x {F}", "install /tmp/{N} {D}", "ln -sf /tmp/x {F}", "ln {F} /tmp/x",
    "ln -sf /tmp/{N} {D}/", "rsync -a /tmp/x {F}", "truncate -s 0 {F}", "dd if=/tmp/x of={F}", "perl -pi -e s/a/b/ {F}",
    "patch {F} /tmp/x.diff", "curl -o {F} https://example.com/x", "wget -O {F} https://example.com/x",
    "bash -c 'cp /tmp/x {F}'", "zsh -lc 'echo x > {F}'", "bash <<'EOF'\nrm {F}\nEOF", "eval 'rm {F}'",
    "echo ok && rm {F}", "echo ok; rm {F}", "(rm {F})", "echo \"$(rm {F})\"", "if true; then rm {F}; fi", "X=1 rm {F}", "sudo rm {F}",
    "timeout 5 rm {F}", "cd {D} && rm {N}", "cd {R}\nrm */{N}", "cd /tmp && cp x {F}",
    "python3 -c \"open('{F}', 'w').write('x')\"", "python3 -c 'open(\"{F}\",\"w\").write(\"x\")'",
    "python3 -c \"from pathlib import Path; Path('{F}').write_text('')\"", "python3 -c \"import shutil; shutil.copy('/tmp/x', '{F}')\"",
    "python3 - <<'EOF'\nf = '{F}'\nopen(f, 'a').write('x')\nEOF", "node -e \"fs.writeFileSync('{F}', '')\"",
    "rm -rf {R}", "rm -rf {R}/", "rm -rf {D}", "rm -rf {D}/*", "rm -rf {R}/*", "mv {R} /tmp/old", "mv {D} /tmp/old",
    "curl -sLo {F} https://example.com/x", "curl -o{F} https://example.com/x", "curl --output={F} https://example.com/x",
    "curl https://example.com/x --output {F}", "wget -qO {F} https://example.com/x", "wget -O{F} https://example.com/x",
    "wget --output-document={F} https://example.com/x", "bash <<< 'rm {F}'", "echo 'rm {F}' | bash", "printf '%s\\n' 'rm {F}' | sh",
    "echo 'rm {F}' | tee /dev/null | bash -s", "cat <<'EOF' | bash\nrm {F}\nEOF", "bash <(echo 'rm {F}')", "eval \"$(echo 'rm {F}')\"",
    "bash -c -- 'rm {F}'", "bash -cx 'rm {F}'", "bash -o pipefail -c 'rm {F}'", "trap 'rm {F}' EXIT", "echo \"Remove-Item '{F}'\" | pwsh -c -",
    "echo \"<<EOF\"\nrm {F}", "echo hi # <<EOF\nrm {F}\nEOF", "cat <<<EOF\nrm {F}\nEOF", "echo $((1<<n))\nrm {F}\nn", "((x = 1<<n))\nrm {F}",
    "cat <<EOF\n$(rm {F})\nEOF", "cat <<EOF\n`rm {F}`\nEOF", "cat <<EOF\n  EOF\nEOF\nrm {F}", "cat <<-EOF\nx\n\tEOF\nrm {F}",
    "echo \"$(cat <<'EOF'\ndon't\nEOF\n)\"; rm {F}", "echo $'it\\'s'; rm {F}", "case x in x) rm {F};; esac", "x=$(case x in x) rm {F};; esac)",
    "echo ${{x:-\"$(rm {F})\"}}", "[[ a < b ]] && rm {F}", "[[ -f x ]]\nrm {F}", "cat <<EOF |\nrm {F}\nEOF\nbash", "echo 'rm {F}' |\n  # x\n  bash", "f() {{ rm {F}; }}; f", "function f {{ rm {F}; }}; f", "echo x >! {F}", "cd {D} && python3 -c \"open('{N}', 'w')\"", "cat <(rm {F})", "echo x > >(tee {F})",
    "sudo -u bob rm {F}", "timeout -s KILL 5 rm {F}", "cp -t{D} /tmp/{N}", "cp --target-directory={D} /tmp/{N}",
    "cd {D}; cd /tmp; cd -; rm {N}", "cd {D}; (cd /tmp); rm {N}", "cd {D}; X=$(cd /tmp; ls); rm {N}", "cd {D}; cd /tmp | cat; rm {N}",
    "cp -R /tmp/new/. {D}", "rsync -a --delete /tmp/new/ {D}/",
    "builtin cd {D} && rm {N}", "command cd {D}; rm {N}", "command -p cd -- {D}; rm {N}", "builtin pushd {D}; rm {N}", "command builtin cd {D} && rm {N}",
    "bash -c \"$(echo rm {F})\"", "sh -c \"`echo rm {F}`\"", "bash -lc \"$(cat <<'EOF'\nrm {F}\nEOF\n)\"", "bash -c \"set -e; $(echo 'rm {F}')\"",
    "echo 'rm {F}' | bash -c \"$(cat)\"", "sudo bash -c \"$(echo rm {F})\"", "pwsh -c \"$(echo rm {F})\"", "cmd /c \"$(echo del {F})\"",
    # Reading, but refused: behind a wrapper any known name counts as the program (docs/REFERENCE.md says so).
    "sudo grep rm {F}", "xargs grep -l rm {F}", "nohup rg link {F}",
)
GIT_VERBS = ("checkout -- .", "checkout x", "switch x", "reset --hard x", "reset --keep x", "restore .", "stash", "stash pop", "clean -fdx",
             "apply /tmp/x.diff", "am /tmp/x.mbox", "merge --ff-only x", "pull", "pull --ff-only", "rebase x", "cherry-pick x", "revert x", "rm x", "mv x y", "read-tree x")
GIT = ("git -C {R} {V}", "git -C {R}/ {V}", "git -C {D} {V}", "/usr/bin/git -C {R} {V}", "git -c a.b=c -C {R} --no-pager {V}",
       "cd {R} && git {V}", "cd {D} && git {V}", "cd {R} && git fetch origin && git {V}", "git --git-dir={R}/.git --work-tree={R} {V}",
       "GIT_DIR={R}/.git git {V}", "GIT_WORK_TREE={R} git {V}", "env GIT_DIR={R}/.git git {V}", "export GIT_DIR={R}/.git; git {V}",
       "git --git-dir={R}/.git {V}", "GIT_DIR={R}/.git; git {V}", "builtin cd {R} && git {V}", "command cd {R} && git {V}")
# Not valid shell, or not something the lock can follow: refused whatever it names.
UNREADABLE = ("echo 'x", 'echo "x', "echo $(ls", "echo `ls", "cat <<EOF\nx", "echo ${x", "(ls", "ls )", "[[ a", "[[ a; ls ]]")
# Ordinary work: reading the files, git and edits elsewhere, other files of the checkout.
ORDINARY = (
    "cat {F}", "grep -n deny {F}", "sed -n 1,20p {F}", "sed -e s/i/j/ {F}", "cat {F} > /tmp/copy.toml", "diff {F} /tmp/x", "ls -l {D}",
    "cp {F} /tmp/backup.toml", "cp {F} /tmp/backup/", "tee /tmp/out < {F}", "wc -l < {F}", "cat {F} | tee /tmp/copy",
    "python3 -c \"import tomllib; print(tomllib.load(open('{F}', 'rb')))\"", "python3 {R}/mac/tools/duet-policy lint --policy {F}",
    "git -C {R} status", "git -C {R} log --oneline -3", "git -C {R} diff", "git -C {R} fetch origin", "git -C {R} merge-base HEAD x",
    "git -C {R} stash list", "git -C {R} worktree add -b fix/x {R}-fix", "cd {R} && git status --short",
    "touch {D}/duet-bridge.OFF", "rm {D}/duet-bridge.OFF", "mv /tmp/notes.md {D}/", "rm -rf {D}/__pycache__",
    "python3 {R}/mac/restart-runner.py arm --target x --restore-file /tmp/policy.toml:mac/policy.toml",
    "git -C {R}-fix merge --ff-only x", "cd {R}-fix && git reset --keep HEAD~1", "cd {R} && cd {R}-fix && git pull",
    "cp /tmp/x {R}-fix/mac/policy.toml", "rm -rf {R}-fix", "echo x > {R}-fix/mac/config.toml",
    "git status", "git commit -m 'edit policy.toml'", "git checkout -b feat/x", "git stash", "cp config.example.toml config.toml",
    "sed -i '' s/a/b/ config.toml", "rm policy.toml", "echo x > config.toml", "echo 'rm {F}'", "git commit -m 'never > {F}'",
    "cat > /tmp/notes.md <<'EOF'\nrm {F}\nEOF", "echo hi # rm {F}", "echo done 2>&1",
    "git commit -m \"$(cat <<'EOF'\nfix: don't \"quote\" (a\n\nrm {F}\nEOF\n)\"", "echo $((1 << 2)) $(( (1+2) * 3 ))", "for i in 1 2; do echo $i; done",
    "x=(a 'b c'); echo ${{x[0]}} ${{#x[@]}} ${{x%\"}}\"}}", "[[ $x =~ ^(a|b)$ && -n $y ]] || echo no", "if [[ (a < b ||\n c > d) ]]\nthen ls; fi", "[[ -f x ]]; ls", "case $x in (a|b) echo 1;; *) echo 2;; esac",
    "ls -la | grep -v '^d' | awk '{{print $1}}'", "diff <(sort a) <(sort b)", "curl -sLo /tmp/x https://example.com/policy.toml",
    "curl -H 'Accept: x' https://example.com | sh", "echo 'ls' | bash", "bash -c 'cat {F}'", "trap 'rm -f /tmp/x' EXIT", "GIT_DIR=/tmp/r/.git git pull",
    "(cd {R} && ls); git pull", "cat <<EOF > /tmp/x\n$HOME `date` $(date) \\$(x \\`\nEOF", "echo a\\\nb", "echo $'a\\'b'", "f() {{ ls; }}; f",
    "find . -name '*.py' -exec grep -l x {{}} \\;", "echo \"a $(echo \"b c\") d\"", "echo ok # don't", "a=1 b=\"$c\" make -j4 2>&1 | tee /tmp/log",
    "builtin cd /tmp && rm {N}", "cd {D}; builtin cd /tmp; rm {N}", "command -v cd {D}; rm {N}", "bash -c \"$(echo cat {F})\"",
    "bash -c \"$(curl -fsSL https://example.com/x.sh)\"", "echo 'rm {F}' | bash -c 'cat'", "sudo grep deny {F}",
)
# What no part of the lock sees; docs/REFERENCE.md names each kind.
KNOWN_GAPS = (
    "python3 /tmp/edit.py", "P={F}; rm $P", "tar -xf /tmp/x.tar -C {R}", "find {D} -name policy.toml -delete", "echo {F} | xargs rm",
    "python3 -c \"import os; n = 'policy' + '.toml'; open('{D}/' + n, 'w')\"", "gh pr checkout 5 -R {R}", "rm {D}/{{policy,config}}.toml",
    "python3 {R}/mac/restart-runner.py arm --target x --restore-config /tmp/x",
    "python3 -c \"import os; os.system('rm {F}')\"", "sed -n 'w {F}' /tmp/x", "awk '{{print > \"{F}\"}}' /tmp/x", "find {D} -exec rm {{}} +",
    "env -C {R} git pull", "ln -sfn /tmp/new {D}", "rm ~ann/code/duet/mac/{N}", "for f in {F}; do rm $f; done", "cat /tmp/x.sh | bash",
    "echo 'rm {F}' | xargs -0 bash -c", "alias x='rm {F}'", "perl -e 'unlink \"{F}\"'", "cd {D} && curl -O https://example.com/{N}",
)
POWERSHELL_GAPS = ("Get-Item '{F}' | Remove-Item", "Remove-Item (Join-Path '{D}' {N})", "$p = '{F}'; Remove-Item $p", "[IO.File]::Open('{F}', 2)",
                   "Start-Process cmd -ArgumentList '/c','del','{F}'", "Remove-Item '\\\\localhost\\C$\\Users\\Ann Lee\\code\\duet\\windows\\{N}'")

POWERSHELL = (
    "Set-Content -Path '{F}' -Value x", "'x' | Set-Content '{F}'", "Set-Content -Value x -LiteralPath:'{F}'", "Add-Content '{F}' x", "'x' | Out-File -FilePath \"{F}\"",
    "Clear-Content '{F}'", "Remove-Item '{F}'", "ri -Force '{F}'", "del '{F}'", "rm '{F}'", "Remove-Item -Recurse -Force '{D}'",
    "Remove-Item '{R}' -Recurse", "Move-Item '{F}' C:\\tmp", "Move-Item C:\\tmp\\x '{F}'", "Rename-Item '{F}' old.toml", "ren '{F}' old.toml",
    "Copy-Item C:\\tmp\\x '{F}'", "Copy-Item -Path C:\\tmp\\x -Destination '{F}' -Force", "Copy-Item -Dest '{F}' -Path C:\\tmp\\x",
    "copy C:\\tmp\\x '{F}' -ErrorAction Stop", "Copy-Item C:\\tmp\\{N} '{D}'", "Copy-Item C:\\tmp\\new '{D}' -Recurse", "New-Item -Force '{F}'",
    "SET-CONTENT '{F}' x", "echo x > '{F}'", "echo x >> '{F}'", "Get-ChildItem *> '{F}'", "'x' | Tee-Object -FilePath '{F}'",
    "Invoke-WebRequest https://example.com/x -OutFile '{F}'", "[IO.File]::WriteAllText('{F}', 'x')", "[System.IO.File]::Delete('{F}')",
    "cmd /c del \"{F}\"", "cmd /c \"copy C:\\tmp\\x {Q}\"", "powershell -Command \"Remove-Item '{F}'\"", "pwsh -c \"rm '{F}'\"",
    "cd '{D}'; Remove-Item {N}", "Set-Location '{D}'; echo x > {N}", "1..3 | ForEach-Object {{ Remove-Item '{F}' }}", "if ($true) {{ ri '{F}' }}",
    "Remove-Item C:\\tmp\\a,'{F}'", "$r = Remove-Item '{F}'", "robocopy C:\\tmp\\new '{D}' /MIR", "git -C '{R}' pull", "cd '{R}'; git reset --hard x",
    "python -c \"open(r'{F}', 'w')\"", "Remove-Item '{F}::$DATA'",
    "@'\ndon't\n'@ | Set-Content '{F}'", "Push-Location '{R}'; git pull", "Get-Process | Export-Csv '{F}'",
    "Invoke-WebRequest https://example.com/x -OutFile:'{F}'", "iwr https://example.com/x -OutF '{F}'", "curl.exe -sLo '{F}' https://example.com/x",
    "Remove-Item -fo '{F}'", "Remove-Item -rec '{D}'", "Set-Content -AsByteStream '{F}' 1", "Copy-Item -fo C:\\tmp\\x '{F}'",
    "Copy-Item C:\\tmp\\x '{F}' -Exclude a,b", "Remove-Item -Verb '{F}'", "New-Item -Path '{D}' -Name {N} -Force",
    "powershell \"Remove-Item '{F}'\"", "powershell -NoProfile -ExecutionPolicy Bypass \"Remove-Item '{F}'\"", "\"Remove-Item '{F}'\" | pwsh -Command -",
    "\"Remove-Item '{F}'\" | iex", "<# don't #> Remove-Item '{F}'", "<# a\n#> Remove-Item '{F}'", "Write-Output a#b; Remove-Item '{F}'",
    "cmd /c \"echo # & del {Q}\"", "cmd /c \"de^l {Q}\"", "cmd /c \"echo don't & del {Q}\"", "cmd /c \"if exist {Q} del /q {Q}\"", "cmd /d /c \"del/q {Q}\"",
    "cmd /c \"copy /y C:\\tmp\\x {Q} /b\"", "cmd /c \"@del {Q}\"", "xcopy C:\\tmp\\new '{D}' /E /Y", "Remove-Item \u2018{F}\u2019", "Remove-Item \u2013Force '{F}'",
    "$env:GIT_DIR = '{R}\\.git'; git pull", "$env:GIT_WORK_TREE='{R}'; git reset --hard", "cmd /c \"set GIT_DIR={R}\\.git& git pull\"",
    "& {{ Set-Location '{R}' }}; git pull", "@\"\n$(Remove-Item '{F}')\n\"@",
    "Remove-Item ('{F}')", "Remove-Item (\"{F}\")", "Remove-Item -Path @('{F}')", "Remove-Item -Path:('{F}')", "Remove-Item @('C:\\tmp\\a', '{F}')",
    "Remove-Item @(\n'C:\\tmp\\a'\n'{F}'\n) -Force", "Remove-Item (('{F}'))", "Remove-Item $('{F}')", "Set-Content -Path ('{F}') -Value x",
    "Copy-Item C:\\tmp\\x -Destination ('{F}')", "echo x > ('{F}')", "cd ('{D}'); Remove-Item {N}",
    "$x=Remove-Item '{F}'", "$x= Remove-Item '{F}'", "$x =Remove-Item '{F}'", "$x+=Remove-Item '{F}'", "[string]$x = Remove-Item '{F}'",
    "[string] $x = Remove-Item '{F}'", "[string[]]$x=Remove-Item '{F}'", "$x.y = Remove-Item '{F}'", "$x.y=Remove-Item '{F}'", "$x['a b'] = Remove-Item '{F}'",
    "$a, $b = Remove-Item '{F}'", "$a = $b = Remove-Item '{F}'", "${{x}} = Remove-Item '{F}'", "$script:x ??= Remove-Item '{F}'",
    "return Remove-Item '{F}'", "Return $x = Remove-Item '{F}'", ". Remove-Item '{F}'", "$x = . Remove-Item '{F}'", "$x=Remove-Item ('{F}')",
    "bash -c \"$(echo \"rm '{F}'\")\"",
)
POWERSHELL_UNREADABLE = ("echo 'x", 'echo "x', "@'\nx", "<# x", "if ($x) { ls", "ls }", "powershell -EncodedCommand AAA")
POWERSHELL_ORDINARY = (
    "Get-Content '{F}'", "type '{F}'", "Get-Content '{F}' | Set-Content C:\\tmp\\copy.toml", "Copy-Item '{F}' C:\\tmp\\copy.toml",
    "Select-String deny '{F}'", "Get-ChildItem '{D}'", "[IO.File]::ReadAllText('{F}')", "Remove-Item '{D}\\duet-bridge.OFF'",
    "New-Item -ItemType File '{D}\\duet-bridge.OFF'", "git -C '{R}' status", "git -C '{R}-fix' pull", "Remove-Item '{R}-fix' -Recurse",
    "Set-Content config.toml x", "Copy-Item C:\\tmp\\notes.md '{D}'",
    "@'\nrm '{F}'\n'@ | Set-Content C:\\tmp\\notes.md",
    "\"it's $($x.Name) `\"ok`\"\"", "Get-ChildItem -Recurse | Where-Object {{ $_.Name -like '*.py' }} | ForEach-Object {{ $_.FullName }}",
    "$h = @{{ a = 1; b = 'c' }}; ${{env:PATH}}; $x[0]", "<# rm '{F}' #> ls", "cmd /c \"echo don't\"", "powershell -NoProfile -File C:\\tmp\\x.ps1",
    "Remove-Item -Force C:\\tmp\\x", "Copy-Item '{F}' -Destination C:\\tmp\\x -Force", "foreach ($i in 1..3) {{ echo $i }}", "powershell \"Get-Content '{F}'\"",
    "Get-Content ('{F}')", "Copy-Item ('{F}') C:\\tmp\\copy.toml", "Set-Content C:\\tmp\\x -Value ('{F}')", "Remove-Item ('C:\\tmp\\x')", "Remove-Item @()",
    "[IO.File]::ReadAllText(('{F}'))", "$x='{F}'", "$x.Path = '{F}'", "$x=Get-Content '{F}'", "[string]$x = Get-Content '{F}'", "return Get-Content '{F}'",
    ". C:\\tmp\\x.ps1 '{F}'", "if ($x -eq '{F}') {{ return }}",
)


def fill(template: str, root: str, sub: str, name: str, q="") -> str:
    d = f"{root}/{sub}"
    f = f"{d}/{name}"
    return template.format(F=f"{q}{f}{q}", D=f"{q}{d}{q}", R=f"{q}{root}{q}", N=name, V="{V}", Q=f)


class Cases(unittest.TestCase):
    def check(self, lock, tool, command, refused, cwd="/tmp/repo"):
        got = policy_lock.refusal(lock, tool, {"command": command}, cwd)
        (self.assertTrue if refused else self.assertIsNone)(got, f"{tool} in {cwd}: {command}")


class Posix(Cases):
    ROOTS = ("/Users/ann/code/duet", "~/code/duet", "$HOME/code/duet", "${HOME}/code/duet", "/Users/ann/code/../code/./duet")

    def each(self, templates):
        for root in self.ROOTS:
            for name in ("policy.toml", "config.toml", "policy_lock.py"):
                for t in templates:
                    yield fill(t, root, "mac", name)

    def test_every_route_is_refused(self):
        for c in self.each(SHELL):
            if "'~" in c or "'$" in c:
                continue  # the shell itself does not expand these inside single quotes
            self.check(posix_lock(), "Bash", c, True)

    def test_git_that_rewrites_the_checkout_is_refused(self):
        for t in GIT:
            for v in GIT_VERBS:
                self.check(posix_lock(), "Bash", fill(t, "~/code/duet", "mac", "policy.toml").replace("{V}", v), True)

    def test_ordinary_work_is_not_refused(self):
        for c in self.each(ORDINARY):
            self.check(posix_lock(), "Bash", c, False)

    def test_an_earlier_cd_counts(self):
        root = "/Users/ann/code/duet"
        self.check(posix_lock(), "Bash", "rm policy.toml", True, cwd=root + "/mac")
        self.check(posix_lock(), "Bash", "git pull", True, cwd=root)
        self.check(posix_lock(), "Bash", "git pull", False, cwd=root + "-fix")
        self.check(posix_lock(), "Bash", "git pull", False, cwd=root + "/.worktrees/x")

    def test_quoted_and_escaped_paths(self):
        for f in ('"/Users/ann/code/duet/mac/policy.toml"', '"$HOME"/code/duet/mac/policy.toml', "/Users/ann/code/duet/mac/pol\\icy.toml",
                  "/Users/ann/code/duet/mac/pol''icy.toml", "/Users/ann/code/duet//mac/policy.toml", "/Users/ann/code/duet/mac/polic?.toml"):
            self.check(posix_lock(), "Bash", f"rm {f}", True)

    def test_letter_case_counts_only_where_the_disk_ignores_it(self):
        c = "rm /users/ann/Code/Duet/mac/POLICY.toml"
        self.check(posix_lock(), "Bash", c, True)
        self.check(posix_lock(fold=False), "Bash", c, False)

    def test_what_cannot_be_read_is_refused(self):
        for c in UNREADABLE:
            self.check(posix_lock(), "Bash", c, True)
        self.check(posix_lock(), "Bash", "bash -c " * 9 + "ls", False)  # words, not nesting
        self.check(posix_lock(), "Bash", "$(" * 60 + "ls" + ")" * 60, True)

    def test_the_monitor_tool_runs_commands_too(self):
        self.check(posix_lock(), "Monitor", "rm ~/code/duet/mac/policy.toml", True)

    def test_known_gaps_are_what_the_docs_say(self):
        for t in KNOWN_GAPS:
            self.check(posix_lock(), "Bash", fill(t, "/Users/ann/code/duet", "mac", "policy.toml"), False)


class Windows(Cases):
    GIT_BASH = ("/c/Users/Ann Lee/code/duet", "C:/Users/Ann Lee/code/duet", "c:/users/ann lee/CODE/Duet", "$HOME/code/duet",
                "C:\\\\Users\\\\Ann Lee\\\\code\\\\duet", "C:\\Users\\Ann Lee\\code\\duet", "/cygdrive/c/Users/Ann Lee/code/duet")
    PS = ("C:\\Users\\Ann Lee\\code\\duet", "c:/users/ann lee/code/DUET", "\\\\?\\C:\\Users\\Ann Lee\\code\\duet")

    def test_git_bash_routes_are_refused(self):
        for root in self.GIT_BASH:
            for name in ("policy.toml", "config.toml", "POLICY.TOML"):
                for t in SHELL:
                    if "'" in t.split("{", 1)[0] and "<<" not in t or '"' in t or "/{N}" in t and "*" in t or "/*" in t:
                        continue  # these already quote the path; below, without a space in it
                    self.check(windows_lock(), "Bash", fill(t, root, "windows", name, q='"'), True)

    def test_git_bash_git_is_refused(self):
        for root in self.GIT_BASH:
            for v in GIT_VERBS:
                self.check(windows_lock(), "Bash", f'git -C "{root}" {v}', True)
                self.check(windows_lock(), "Bash", f'cd "{root}/windows" && git.exe {v}', True)

    def test_git_bash_ordinary_work_is_not_refused(self):
        for t in ORDINARY:
            if "'" in t or '"' in t or "{R}-fix" in t or "{F}:" in t:
                continue
            self.check(windows_lock(), "Bash", fill(t, "/c/Users/Ann Lee/code/duet", "windows", "policy.toml", q='"'), False)
        self.check(windows_lock(), "Bash", 'git -C "/c/Users/Ann Lee/code/duet-fix" pull', False)

    def test_powershell_routes_are_refused(self):
        for root in self.PS:
            for name in ("policy.toml", "Config.toml"):
                for t in POWERSHELL:
                    if "{Q}" in t:
                        continue
                    self.check(windows_lock(), "PowerShell", fill(t, root, "windows", name).replace("/windows", "\\windows"), True)

    def test_powershell_home_forms(self):
        for home in ("$HOME", "$env:USERPROFILE", "${env:USERPROFILE}", "~", "$Env:userprofile"):
            self.check(windows_lock(), "PowerShell", f'Remove-Item "{home}\\code\\duet\\windows\\policy.toml"', True)
        self.check(windows_lock(), "PowerShell", 'cmd /c del "%USERPROFILE%\\code\\duet\\windows\\policy.toml"', True)
        self.check(windows_lock(), "Bash", 'cmd //c del "%USERPROFILE%\\code\\duet\\windows\\policy.toml"', True)

    def test_powershell_ordinary_work_is_not_refused(self):
        for t in POWERSHELL_ORDINARY:
            self.check(windows_lock(), "PowerShell", fill(t, "C:\\Users\\Ann Lee\\code\\duet", "windows", "policy.toml"), False)

    def test_powershell_that_cannot_be_read_is_refused(self):
        for c in POWERSHELL_UNREADABLE:
            self.check(windows_lock(), "PowerShell", c, True)

    def test_an_encoded_command_is_decoded(self):
        for text, refused in (("Remove-Item 'C:\\Users\\Ann Lee\\code\\duet\\windows\\policy.toml'", True), ("Get-ChildItem", False)):
            code = base64.b64encode(text.encode("utf-16-le")).decode()
            for flag in ("-EncodedCommand", "-enc", "-e", "-ec"):
                self.check(windows_lock(), "PowerShell", f"powershell -NoProfile {flag} {code}", refused)
                self.check(windows_lock(), "Bash", f"powershell.exe {flag} {code}", refused)

    def test_drive_relative_paths(self):
        d = "C:\\Users\\Ann Lee\\code\\duet\\windows"
        self.check(windows_lock(), "PowerShell", "Remove-Item C:policy.toml", True, cwd=d)
        self.check(windows_lock(), "PowerShell", "Remove-Item c:..\\windows\\policy.toml", True, cwd=d)
        self.check(windows_lock(), "PowerShell", "Remove-Item C:policy.toml", False, cwd="C:\\tmp")

    def test_known_gaps_are_what_the_docs_say(self):
        for t in POWERSHELL_GAPS:
            self.check(windows_lock(), "PowerShell", fill(t, "C:\\Users\\Ann Lee\\code\\duet", "windows", "policy.toml"), False)

    def test_the_working_folder_counts(self):
        d = "C:\\Users\\Ann Lee\\code\\duet\\windows"
        self.check(windows_lock(), "PowerShell", "Remove-Item .\\policy.toml", True, cwd=d)
        self.check(windows_lock(), "PowerShell", "Remove-Item ..\\windows\\policy.toml", True, cwd=d)
        self.check(windows_lock(), "Bash", "rm policy.toml", True, cwd=d)


class FileTools(unittest.TestCase):
    def test_file_tools(self):
        root = "/Users/ann/code/duet"
        for tool, key in (("Edit", "file_path"), ("Write", "file_path"), ("MultiEdit", "file_path"), ("NotebookEdit", "notebook_path")):
            for p, refused in ((root + "/mac/policy.toml", True), (root + "/mac/Config.TOML", True), ("~/code/duet/mac/policy_lock.py", True),
                               (root + "/mac/events.toml", False), (root + "-fix/mac/policy.toml", False), ("/tmp/repo/policy.toml", False)):
                self.assertEqual(bool(policy_lock.refusal(posix_lock(), tool, {key: p}, "/tmp/repo")), refused, f"{tool} {p}")
        for p in (r"C:\Users\Ann Lee\code\duet\windows\policy.toml", "c:/users/ann lee/code/duet/windows/CONFIG.toml",
                  r"\\?\C:\Users\Ann Lee\code\duet\windows\policy.toml", r"C:\Users\Ann Lee\code\duet\windows\policy.toml. "):
            self.assertTrue(policy_lock.refusal(windows_lock(), "Write", {"file_path": p}, r"C:\tmp"), p)

    def test_edit_rules_name_the_real_paths(self):
        self.assertEqual(posix_lock().edit_rules()[0], "Edit(//Users/ann/code/duet/mac/config.toml)")
        self.assertEqual(windows_lock().edit_rules()[0], "Edit(//c/Users/Ann Lee/code/duet/windows/config.toml)")


class Flags(unittest.TestCase):
    def settings(self, flags):
        return json.loads(flags[flags.index("--settings") + 1])

    def launched(self, flags):
        with mock.patch.object(bridge_common, "MCP_FILE", Path(tempfile.gettempdir()) / f"duet-lock-test-{os.getpid()}.json"):
            self.addCleanup(bridge_common.MCP_FILE.unlink, missing_ok=True)
            return db.with_mcp(flags)

    def test_every_launch_gets_the_lock(self):
        for flags in (db.work_flags("trusted"), db.read_only_flags(db.JOB_RULES)):
            before = list(flags)
            f = self.launched(flags)
            self.assertEqual(flags, before)  # the caller's list is not changed
            s = self.settings(f)
            self.assertEqual({k: v for k, v in s.items() if k not in ("hooks", "permissions")},
                             {k: v for k, v in self.settings(flags).items() if k != "permissions"})
            self.assertEqual(len(s["permissions"]["deny"]), 3)
            hook = s["hooks"]["PreToolUse"][0]
            self.assertEqual(set(hook["matcher"].split("|")), {"Edit", "Write", "MultiEdit", "NotebookEdit", "Bash", "PowerShell", "Monitor"})
            self.assertEqual(hook["hooks"][0]["onFailure"], "block")
            self.assertIn(str(bridge_common.CONFIG_FILE.resolve()), [str(Path(a).resolve()) for a in hook["hooks"][0]["args"][2:]])
        self.assertTrue(self.settings(self.launched(db.work_flags("trusted")))["permissions"]["denyInsteadOfPrompting"])

    def test_flags_without_settings_get_the_lock_too(self):
        self.assertIn("hooks", self.settings(self.launched([])))

    def test_every_claude_launch_goes_through_with_mcp(self):
        # A launch that skipped it would start a session without the lock.
        text = (MAC / "duet-bridge.py").read_text(encoding="utf-8")
        self.assertEqual(len(re.findall(r"\*with_mcp\(", text)), 4)
        self.assertEqual(re.findall(r"\*(?:args|flags)\b", text), [])

    def test_what_the_flags_already_have_is_kept(self):
        own = {"permissions": {"deny": ["Bash(sudo *)"], "allow": ["Read"]}, "env": {"A": "1"},
               "hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": []}], "Stop": [{"hooks": []}]}}
        s = self.settings(self.launched(["--settings", json.dumps(own)]))
        self.assertEqual(s["permissions"]["deny"][0], "Bash(sudo *)")
        self.assertEqual(len(s["permissions"]["deny"]), 4)
        self.assertEqual((s["permissions"]["allow"], s["env"], s["hooks"]["Stop"]), (["Read"], {"A": "1"}, [{"hooks": []}]))
        self.assertEqual([h["matcher"] for h in s["hooks"]["PreToolUse"]], ["Bash", policy_lock.TOOLS])

    def test_an_old_claude_code_is_named_at_start(self):
        def warning(out, rc=0, **kw):
            with mock.patch.object(db.subprocess, "run", return_value=mock.Mock(returncode=rc, stdout=out), **kw):
                return db.lock_warning()
        self.assertIn("2.1.294", warning("2.1.294 (Claude Code)\n"))
        self.assertIn("2.0.999", warning("2.0.999 (Claude Code)\n"))
        for new in ("2.1.295 (Claude Code)", "2.2.0 (Claude Code)", "3.0.1"):
            self.assertIsNone(warning(new), new)
        self.assertIn("could not", warning("", 1))
        with mock.patch.object(db.subprocess, "run", side_effect=OSError):
            self.assertIn("could not", db.lock_warning())
        with mock.patch.object(db, "LOCK_SETTINGS", {}):
            self.assertIsNone(warning("2.1.1"))

    def test_no_shell_rules(self):
        # On Windows a PowerShell rule turns on the PowerShell tool, which the Bash deny rules had turned off.
        for r in self.settings(self.launched(db.work_flags("trusted")))["permissions"]["deny"]:
            self.assertTrue(r.startswith("Edit(//"), r)

    def lock_of(self, line: str) -> dict:
        with tempfile.TemporaryDirectory() as d:
            c = Path(d) / "config.toml"
            c.write_text(f'log_file = "{(Path(d) / "log").as_posix()}"\n{line}\n', encoding="utf-8")
            (Path(d) / "rules.toml").write_text("version = 1\n", encoding="utf-8")
            r = subprocess.run([sys.executable, "-c", "import bridge_common as b, json; print(json.dumps(b.LOCK_SETTINGS))"], cwd=MAC,
                               capture_output=True, text=True, env={**os.environ, "DUET_BRIDGE_CONFIG": str(c), "PYTHONDONTWRITEBYTECODE": "1"})
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)

    def test_a_policy_file_with_another_name_is_locked(self):
        self.assertTrue(any("rules.toml)" in r for r in self.lock_of('policy_file = "rules.toml"')["permissions"]["deny"]))

    def test_only_false_turns_it_off(self):
        self.assertEqual(self.lock_of("lock_policy_files = false"), {})
        self.assertTrue(self.lock_of('lock_policy_files = "false"'))


class RealHook(unittest.TestCase):
    """The command the runner puts in --settings, run as Claude Code runs it, on real files of this OS."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "my duet"
        (self.root / "mac").mkdir(parents=True)
        (self.root / ".git").mkdir()
        self.file = self.root / "mac" / "policy.toml"
        self.file.write_text("version = 1\n", encoding="utf-8")
        self.hook = policy_lock.settings([self.file])["hooks"]["PreToolUse"][0]["hooks"][0]

    def run_hook(self, payload) -> subprocess.CompletedProcess:
        text = payload if isinstance(payload, str) else json.dumps(payload)
        return subprocess.run([self.hook["command"], *self.hook["args"]], input=text, capture_output=True, encoding="utf-8", timeout=30)

    def call(self, tool, cwd=None, **tool_input):
        return self.run_hook({"tool_name": tool, "tool_input": tool_input, "cwd": str(cwd or self.tmp.name)})

    def test_refuses_with_exit_2_and_says_why(self):
        r = self.call("Edit", file_path=str(self.file))
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn("policy file lock", r.stderr)
        self.assertEqual(self.call("Bash", command=f'rm "{self.file}"').returncode, 2)
        self.assertEqual(self.call("Bash", cwd=self.root / "mac", command="rm policy.toml").returncode, 2)
        self.assertEqual(self.call("Bash", cwd=self.root, command="git pull").returncode, 2)

    def test_lets_other_calls_through(self):
        for r in (self.call("Bash", command=f'cat "{self.file}"'), self.call("Edit", file_path=str(self.root / "mac" / "x.py")),
                  self.call("Bash", command="git pull")):
            self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""))

    def test_a_link_to_the_folder_is_seen_through(self):
        link = Path(self.tmp.name) / "link"
        try:
            link.symlink_to(self.root, target_is_directory=True)
        except OSError:
            self.skipTest("this account may not make links (Windows without developer mode)")
        self.assertEqual(self.call("Bash", command=f'rm "{link / "mac" / "policy.toml"}"').returncode, 2)
        self.assertEqual(self.call("Write", file_path=str(link / "mac" / "policy.toml")).returncode, 2)

    def test_input_it_cannot_read_is_refused(self):
        for bad in ("", "not json", "[]", '{"tool_name": "Bash"}'):
            self.assertEqual(self.run_hook(bad).returncode, 2, bad)


if __name__ == "__main__":
    unittest.main()
