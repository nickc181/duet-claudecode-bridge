"""The policy file lock: a session may read the runner's own rule files (config.toml, the policy file and this file), not
change them. The runner adds settings() to every session it starts (bridge_common.with_lock):

- Edit(...) deny rules with the files' real paths. Claude Code applies them to its file tools, and to the redirects, tee,
  sed -i, cp, mv and rm it can parse in a Bash command.
- a PreToolUse hook, which is this file run as a program. It reads the tool call on stdin and refuses it with exit code 2.

A hook, not a list of Bash(...) and PowerShell(...) deny rules: a rule is one spelling of one path, and on Windows a
PowerShell rule turns on the PowerShell tool that the other Bash deny rules had turned off. The hook knows the working
folder, both kinds of slash, drive letters, ~ and $HOME, and ignores letter case where the disk does.

It reads command text. It is a guard against mistakes and simple detours, not a sandbox: docs/REFERENCE.md lists what it
does not catch. Standard library only, and run with python -I, so nothing in a session's folder can stand in for a module."""
import base64
import json
import os
import posixpath
import re
import sys
import unicodedata
from fnmatch import fnmatchcase
from pathlib import Path

TOOLS = "Edit|Write|MultiEdit|NotebookEdit|Bash|PowerShell|Monitor"
WHY = ("Refused by the bridge's policy file lock: this would change {}, which the runner's rules depend on. Reading is fine. "
       "Do not try another way: tell the user what to change, and why.")
UNREADABLE = ("Refused by the bridge's policy file lock: it could not read this command ({}), so it cannot tell what it would change. "
              "Write it in a simpler way, for example as several commands.")

# Programs that change every file they name.
WRITERS = set("""tee truncate shred unlink patch ed ex sponge ln link set-content sc add-content ac out-file clear-content clc
clear-item cli set-item si new-item ni rename-item rni ren rename tee-object export-csv epcsv""".split())
REMOVERS = set("rm rmdir rd del erase remove-item ri mv move move-item mi".split())
MOVERS = {"mv", "move", "move-item", "mi"}
COPIERS = set("cp copy copy-item cpi install ln rsync scp ditto xcopy robocopy".split()) | MOVERS
WHOLE_FOLDER = {"rsync", "ditto", "xcopy", "robocopy"}  # copy a folder's contents without being asked to
CMD_NAMES = set("copy move del erase rd rmdir ren rename".split())  # with /options
SHELLS = {"sh", "bash", "zsh", "dash", "ksh", "fish"}
POWERSHELLS = {"pwsh", "powershell"}
WRAPPERS = set("""sudo doas command builtin env nohup time nice ionice exec stdbuf noglob setsid timeout xargs caffeinate flock
call""".split())
KNOWN = WRITERS | REMOVERS | COPIERS | SHELLS | POWERSHELLS | set("git cmd dd sed gsed perl awk gawk curl wget eval".split())
FOLDER_CHANGERS = {"cd", "pushd", "chdir", "set-location", "sl", "push-location", "popd", "pop-location"}
KEYWORDS = {"{", "}", "!", "if", "then", "elif", "else", "while", "until", "do", "coproc"}
PS_SWITCHES = set("""force recurse passthru whatif confirm verbose debug container append nonewline asbytestream noclobber
notypeinformation raw usebasicparsing resume""".split())
PS_PATHS = {"path", "literalpath", "lp", "pspath", "filepath", "newname"}
PS_VALUES = (*sorted(PS_PATHS), *"""destination name value filter include exclude encoding credential erroraction ea errorvariable ev
warningaction wa warningvariable wv informationaction informationvariable outvariable ov outbuffer ob pipelinevariable pv itemtype
type target stream delimiter width inputobject fromsession tosession""".split())
PS_STARTUP = """executionpolicy inputformat outputformat windowstyle version psconsolefile configurationname configurationfile
custompipename settingsfile workingdirectory""".split()
GIT_VERBS = set("""checkout switch reset restore stash clean apply am merge pull rebase cherry-pick revert read-tree
checkout-index rm mv""".split())
# What PowerShell's brackets hold when that is only strings: ('a'), @('a', "b").
STRINGS = re.compile(r"""(?:[\s,;()@]|'[^']*'|"(?:[^"`]|`.)*")+""", re.S)
# The word with a PowerShell assignment's = in it, and what follows it there: $x=Remove-Item, [string]$x.y+=, =
ASSIGNS = re.compile(r"(?:[$\[][^=]*?)?(?:[-+*/%]|\?\?)?=(.*)", re.S)
# Code given to an interpreter: the file's name as a string, and a call that writes.
INTERPRETER = re.compile(r"\b(python[\d.]*|py|node|deno|bun|ruby|perl|php|osascript)\b|\[(System\.)?IO\.", re.I)
CODE_WRITES = re.compile(
    r"open\([^\n;]{0,300}?,\s*(mode\s*=\s*)?\\?['\"][rbt]*[wax+][bt+]*\\?['\"]|\.open\(\s*\\?['\"][wax]|\.write_(text|bytes)\("
    r"|\bshutil\.(copy|move|rmtree)|\bos\.(remove|unlink|replace|rename|truncate)\(|\.(unlink|rename)\("
    r"|\b(write|append|copy|rename|unlink|rm|truncate)(File)?(Sync)?\(|\bFile\.(write|delete|rename)\b|\bfile_put_contents\("
    r"|::(Write|Append|Delete|Move|Copy|Replace|Create|OpenWrite)", re.I)
HOME = re.compile(r"^(~|\$HOME|\$\{HOME\}|\$env:(HOME|USERPROFILE)|\$\{env:(HOME|USERPROFILE)\}|%USERPROFILE%|%HOMEDRIVE%%HOMEPATH%)(?=/|$)", re.I)


def find_repo(folder: str) -> str | None:
    """The git checkout a folder is in: the nearest one up that has .git (a worktree has its own)."""
    while True:
        if os.path.exists(os.path.join(folder, ".git")):
            return folder
        up = os.path.dirname(folder)
        if up == folder:
            return None
        folder = up


class Lock:
    """The locked files, and how this OS spells paths. The tests set the OS; the hook uses the one it runs on."""

    def __init__(self, files, windows=os.name == "nt", fold=sys.platform in ("win32", "darwin"), home=None, native=True,
                 repo_of=find_repo):
        self.windows, self.fold, self.native, self.repo_of = windows, fold, native, repo_of
        self.home = self.norm(home or os.path.expanduser("~"), "/")
        self.paths = [self.norm(str(f), "/") for f in files]
        self.files = {k for f in files for k in self.keys(str(f), "/")}
        self.names = {k[-1] for k in self.files}
        repos = [(p, self.repo_of(posixpath.dirname(p))) for p in self.paths]
        self.repos = {k for _, r in repos if r for k in self.keys(r, "/")}
        # The folders that hold the files, up to the checkout: a folder may not be copied over one of them.
        tops = {k: len(k) - 1 for k in self.files}
        for p, r in repos:
            for k in self.keys(p, "/"):
                for top in self.keys(r, "/") if r else ():
                    if k[:len(top)] == top:
                        tops[k] = len(top)
        self.folders = {k[:n] for k, top in tops.items() for n in range(top, len(k))}

    # ---- paths ----

    def norm(self, path: str, cwd: str) -> str:
        """An absolute path with forward slashes, as this OS would open it. Letter case is kept."""
        if self.windows:
            path = path.replace("\\", "/")
            path = re.sub(r"^//[?.]/(?=[A-Za-z]:)", "", path)
            path = re.sub(r"^(?:/cygdrive)?/([A-Za-z])(?=/|$)", r"\1:", path)
            drive, rest = (path[:2], path[2:]) if re.match(r"[A-Za-z]:", path) else ("", path)
            rest = re.sub(r"(?<=[^/]):[^/]*$", "", rest) if not HOME.match(rest) else rest  # file:stream
            if drive and not rest.startswith("/"):  # C:file is in the current folder of drive C
                rest = (cwd[2:] if cwd[:2].lower() == drive.lower() else "") + "/" + rest
            path = drive + rest
        if m := HOME.match(path):
            path = self.home + path[m.end():]
        if not (path.startswith("/") or self.windows and re.match(r"[A-Za-z]:", path)):
            path = cwd + "/" + path
        path = posixpath.normpath(path)
        if self.windows:
            path = "/".join(s if s in (".", "..") else s.rstrip(". ") for s in path.split("/"))
            return path + "/" if re.fullmatch(r"[A-Za-z]:", path) else path
        return re.sub(r"^/+", "/", path)

    def keys(self, path: str, cwd: str) -> set[tuple[str, ...]]:
        """The path split at its slashes, as written and with links followed: what gets compared."""
        path = self.norm(path, cwd)
        spellings = {path}
        if self.native and not path.startswith("//"):  # not a network path: looking at one contacts its host
            spellings.add(self.norm(os.path.realpath(path), "/"))
        fold = (lambda s: unicodedata.normalize("NFC", s).casefold()) if self.fold else (lambda s: s)
        return {tuple(fold(s).rstrip("/").split("/")) for s in spellings}

    def hits(self, path: str, cwd: str, above: bool = False) -> bool:
        """Does path, which may hold wildcards, name a locked file (above=True: or a folder it is in)?"""
        return any((len(k) == len(f) or above and len(k) < len(f)) and all(a == b or fnmatchcase(b, a) for a, b in zip(k, f))
                   for k in self.keys(path, cwd) for f in self.files)

    def edit_rules(self) -> list[str]:
        """Claude Code wants //path for an absolute path, and //c/path for one on drive C."""
        rules = ["/" + re.sub(r"^([A-Za-z]):", lambda m: "/" + m[1].lower(), p) for p in self.paths]
        return [f"Edit({r})" for r in dict.fromkeys(rules)]


# ---- shell text -> commands ----

class Unreadable(Exception):
    """The text does not parse as its shell would parse it, so what it does is not known: refused."""


class Refused(Exception):
    """What the command would change."""


class Command:
    """One simple command: its words, the files it redirects to, the text it gets on stdin, the commands inside it, and
    whether it is in a pipeline (before) or gets one's output (after)."""

    def __init__(self):
        self.words: list[str] = []
        self.outputs: list[str] = []
        self.stdin: list[str] = []
        self.inner: list[list[Command]] = []
        self.before = self.after = False


SH, PS, CMD = "sh", "powershell", "cmd"
ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "a": "\a", "b": "\b", "e": "\x1b", "f": "\f", "v": "\v"}
MAX_DEPTH = 25


class Scanner:
    """Splits text into commands with the quoting, here-documents, comments and substitutions of one shell. No expansion:
    $x stays $x. Text it cannot follow raises Unreadable."""

    def __init__(self, text: str, shell: str, windows: bool, depth: int = 0):
        if depth > MAX_DEPTH:
            raise Unreadable("nested too deep")
        if shell == PS:  # PowerShell takes typographic quotes and dashes for plain ones
            text = re.sub("[\u2018\u2019\u201a\u201b]", "'", re.sub("[\u201c\u201d\u201e]", '"', re.sub("[\u2013\u2014\u2015]", "-", text)))
        self.text, self.shell, self.windows, self.depth, self.i = text, shell, windows, depth, 0

    def peek(self, n: int = 1) -> str:
        return self.text[self.i:self.i + n]

    def until(self, end: str) -> str:
        """The text up to end, and past it."""
        j = self.text.find(end, self.i)
        if j < 0:
            raise Unreadable(f"no closing {end.strip()}")
        got, self.i = self.text[self.i:j], j + len(end)
        return got

    def nested(self, cur: Command, close: str) -> None:
        """The commands from here to close, as part of cur."""
        self.depth += 1
        if self.depth > MAX_DEPTH:
            raise Unreadable("nested too deep")
        cur.inner.append(self.commands(close))
        self.depth -= 1

    def other(self, cur: Command, text: str) -> None:
        cur.inner.append(Scanner(text, self.shell, self.windows, self.depth + 1).commands())

    def dollar(self, cur: Command, quoted: bool) -> str:
        """Past a $: a substitution goes to cur, and the text that stands for it comes back."""
        if self.peek(2) == "((" and self.shell == SH:
            start, level = self.i, 0
            while self.i < len(self.text):
                c = self.text[self.i]
                level += (c == "(") - (c == ")")
                self.i += 1
                if level == 0:
                    break
            inside = self.text[start + 2:self.i - 2]
            if level == 0 and self.text[self.i - 2:self.i] == "))":  # arithmetic: << shifts, and # is a base
                self.expansions(cur, inside)
                return "$((" + inside + "))"
            self.i = start
        if self.peek() == "(":
            self.i += 1
            self.nested(cur, ")")
            return "$()"
        if self.peek() == "{":
            out = "${"
            self.i += 1
            while (c := self.peek()) != "}":
                if not c:
                    raise Unreadable("no closing }")
                self.i += 1
                if c == "\\" and self.shell == SH:
                    c += self.peek()
                    self.i += 1
                elif c == "$":
                    c = "$" if self.shell == PS else self.dollar(cur, quoted)
                elif c == '"' and self.shell == SH:
                    c = self.double(cur)
                elif c == "'" and self.shell == SH and not quoted:
                    c = self.until("'")
                elif c == "`" and self.shell == SH:
                    self.backticks(cur)
                out += c
            self.i += 1
            return out + "}"
        return "$"

    def backticks(self, cur: Command) -> None:
        start = self.i
        while self.peek() != "`":
            if not self.peek():
                raise Unreadable("no closing `")
            self.i += 2 if self.peek() == "\\" else 1
        self.other(cur, re.sub(r"\\([\\$`])", r"\1", self.text[start:self.i]))
        self.i += 1

    def double(self, cur: Command) -> str:
        """Past an opening double quote, to the closing one."""
        out = ""
        while (c := self.peek()) != '"' or self.shell == PS and self.peek(2) == '""':
            if not c:
                if self.shell == CMD:
                    return out
                raise Unreadable('no closing "')
            self.i += 1
            if c == '"':
                self.i += 1
            elif self.shell == SH and c == "\\" and self.peek() and self.peek() in '"\\$`\n':
                c = self.peek().strip("\n")
                self.i += 1
            elif self.shell == PS and c == "`":
                c = self.peek()
                self.i += 1
            elif c == "$" and self.shell != CMD:
                c = self.dollar(cur, True)
            elif c == "`" and self.shell == SH:
                self.backticks(cur)
                c = "$()"
            out += c
        self.i += 1
        return out

    def expansions(self, cur: Command, text: str) -> None:
        """The commands a here-document or arithmetic runs: quotes mean nothing there, $( and ` do."""
        s = Scanner(text, self.shell, self.windows, self.depth + 1)
        while s.i < len(text):
            c = s.peek()
            s.i += 1
            if c == ("`" if self.shell == PS else "\\"):
                s.i += 1
            elif c == "$":
                s.dollar(cur, True)
            elif c == "`":
                s.backticks(cur)

    def ansi(self) -> str:
        """Past $', to the closing quote."""
        m = re.compile(r"((?:[^'\\]|\\.)*)'", re.S).match(self.text, self.i)
        if not m:
            raise Unreadable("no closing '")
        self.i = m.end()
        return re.sub(r"\\(x[0-9a-fA-F]{1,2}|u[0-9a-fA-F]{1,4}|[0-7]{1,3}|.)", lambda e: (
            chr(int(e[1][1:], 16)) if e[1][0] in "xu" and e[1][1:] else chr(int(e[1], 8)) if e[1][0] in "01234567"
            else ESCAPES.get(e[1], e[1])), m[1], flags=re.S)

    def heredoc_word(self) -> tuple[str, bool]:
        """(the word that ends the here-document, whether it was quoted: then its text is not expanded)."""
        m = re.compile(r"[ \t]*((?:'[^'\n]*'|\"[^\"\n]*\"|\\.|[^\s;&|<>()'\"\\])+)").match(self.text, self.i)
        if not m:
            raise Unreadable("a here-document without an end word")
        self.i = m.end()
        return re.sub(r"['\"\\]", "", m[1]), re.search(r"['\"\\]", m[1]) is not None

    def heredocs(self, waiting: list) -> None:
        for word, quoted, tabs, cmd in waiting:
            body = []
            while True:
                if self.i >= len(self.text):
                    raise Unreadable(f"no end of the here-document {word}")
                j = self.text.find("\n", self.i)
                j = len(self.text) if j < 0 else j
                line, self.i = self.text[self.i:j].rstrip("\r"), j + 1
                if (line.lstrip("\t") if tabs else line) == word:
                    self.i = j  # the newline still ends the last line
                    break
                body.append(line)
            cmd.stdin.append("\n".join(body))
            if not quoted:
                self.expansions(cmd, "\n".join(body))
        waiting.clear()

    def commands(self, close: str = "") -> list[Command]:
        """To the end of the text, or past the bracket that closes this part."""
        sh, ps, cmd = self.shell == SH, self.shell == PS, self.shell == CMD
        out, cur, word, started, into = [], Command(), "", False, "word"
        waiting: list = []
        cases = 0

        def end_word():
            nonlocal word, started, into, cases
            if started:
                if into == "word":
                    cur.words.append(word)
                    if sh and word in ("case", "esac") and all(w in KEYWORDS for w in cur.words[:-1]):
                        cases += 1 if word == "case" else -1
                elif into == "output":
                    cur.outputs.append(word)
                elif into == "stdin":
                    cur.stdin.append(word)
                into = "word"
            word, started = "", False

        def end_command(piped=False):
            nonlocal cur
            end_word()
            cur.before = piped
            if cur.words or cur.outputs or cur.inner or cur.stdin:
                out.append(cur)
                cur = Command()
                cur.after = piped  # and stays so over empty lines

        while self.i < len(self.text):
            c = self.peek()
            self.i += 1
            nxt = self.peek()
            test = sh and "[[" in cur.words[:1] + [w for w in cur.words[1:2] if cur.words[0] in KEYWORDS] and "]]" not in (word, *cur.words)
            if c == "'" and not cmd:
                word += self.until("'")
                while ps and self.peek() == "'":
                    self.i += 1
                    word += "'" + self.until("'")
                started = True
            elif c == '"':
                word += self.double(cur)
                started = True
            elif c == "\\" and sh:
                if self.windows and nxt not in ("", " ", '"', "'", "\n", "$", "`", ";", "(", ")", "&", "|"):
                    word += c  # a Windows path: Git Bash would drop the backslash, a session means a slash
                    started = True
                else:
                    self.i += 1
                    if nxt and nxt != "\n":
                        word += nxt
                        started = True
            elif c == "`" and ps or c == "^" and cmd:
                self.i += 1
                if nxt not in ("", "\n"):
                    word += nxt
                    started = True
            elif c == "`" and sh:
                self.backticks(cur)
                word += "$()"
                started = True
            elif c == "$" and sh and nxt == "'":
                self.i += 1
                word += self.ansi()
                started = True
            elif c == "$" and ps and nxt == "(" and not started:
                word, started = "$", True  # the bracket comes next
            elif c == "$" and not cmd:
                word += "" if sh and nxt == '"' else self.dollar(cur, False)
                started = True
            elif ps and c == "<" and nxt == "#":
                self.i += 1
                self.until("#>")
            elif ps and c == "@" and nxt and nxt in "'\"" and (m := re.compile(r"['\"][ \t\r]*\n").match(self.text, self.i)):
                self.i = m.end() - 1
                body = self.until("\n" + nxt + "@")
                if nxt == '"':
                    self.expansions(cur, body)
                word, started = word + body[1:], True
            elif c == "#" and not started and not cmd:
                while self.peek() not in ("", "\n"):
                    self.i += 1
            elif test and c in "<>()|&":
                word += c
                started = True
            elif test and c == "\n":
                end_word()
            elif test and c == ";":
                raise Unreadable("[[ without ]]")
            elif c in "<>" and nxt == "(" and sh:
                self.i += 1
                self.nested(cur, ")")
                word += "$()"
                started = True
            elif c == "<" and self.peek(2) == "<<" and sh:
                end_word()
                self.i += 2
                into = "stdin"
            elif c == "<" and nxt == "<" and sh:
                end_word()
                self.i += 1
                tabs = self.peek() == "-"
                self.i += tabs
                waiting.append((*self.heredoc_word(), tabs, cur))
            elif c == ">" or c == "<" and nxt == ">" or c == "&" and nxt == ">" and sh:
                if word.isdigit() or word == "*":
                    word, started = "", False
                end_word()
                while self.peek() and self.peek() in (">|&!" if sh else ">&"):  # zsh has >!
                    self.i += 1
                into = "output"
            elif c == "<":
                if word.isdigit():
                    word, started = "", False
                end_word()
                self.i += nxt == "&"
                into = "input"
            elif c in " \t\r" or ps and c == "," or cmd and c in ",;=":
                if started:
                    end_word()
            elif c == "\n":
                end_command()
                if waiting:
                    self.heredocs(waiting)
            elif c in ";&|":
                single = c == "|" and nxt != "|"
                while self.peek() and self.peek() in ";&|":
                    self.i += 1
                end_command(single)
            elif c == "(" and sh and not started and not cur.words and nxt == "(":
                self.i -= 1
                if self.dollar(cur, False) == "$()":  # two subshells, not arithmetic
                    continue
            elif c == "(" and sh and word[-1:] and word[-1] in "?*+@!" and not cases:
                level = 1
                while level:
                    if not self.peek():
                        raise Unreadable("no closing )")
                    level += (self.peek() == "(") - (self.peek() == ")")
                    word += self.peek()
                    self.i += 1
            elif c == "(" and sh and started and nxt == ")":
                self.i += 1  # name() { ...
                end_command()
            elif c == "(" or c == "{" and ps:
                start = self.i
                self.nested(cur, ")" if c == "(" else "}")
                strings = [w for part in cur.inner[-1] for w in part.words]
                if ps and c == "(" and strings and re.fullmatch(r"[@$]?|-\w+:@?", word) and STRINGS.fullmatch(self.text[start:self.i]):
                    word = word.rstrip("@$") + strings[0]  # ('a', 'b') is 'a', 'b'
                    for s in strings[1:]:
                        end_word()
                        word, started = s, True
                    started = True
                elif ps:
                    word += "()"
                    started = True
            elif c == ")" or c == "}" and ps:
                if c == ")" and cases:
                    end_command()  # the end of a pattern
                    continue
                if c != close:
                    raise Unreadable(f"{c} without an opening one")
                end_command()
                if waiting:
                    raise Unreadable("a here-document without its text")
                return out
            else:
                word += c
                started = True
        end_word()
        if "[[" in cur.words[:1] and "]]" not in cur.words:
            raise Unreadable("[[ without ]]")
        end_command()
        if close or waiting:
            raise Unreadable(f"no closing {close}" if close else "a here-document without its text")
        return out


# ---- commands -> what they would change ----

def plain_name(word: str) -> str:
    return re.sub(r"\.(exe|cmd|bat|com)$", "", re.split(r"[/\\]", word)[-1].lower().lstrip("@"))


def programs(words: list[str], shell: str) -> list[tuple[str, list[str]]]:
    """[(plain name, arguments)] past keywords and assignments. More than one behind a wrapper such as sudo, or in cmd's if and
    for: which word is the program depends on options this does not know, so every known name counts."""
    while shell == PS and words:
        at = next((i for i, w in enumerate(words) if not w.startswith(("$", "[")) or ASSIGNS.fullmatch(w)), None)
        if words[0].lower() in ("return", "."):
            words = words[1:]
        elif at is not None and (m := ASSIGNS.fullmatch(words[at])):
            words = ([m[1]] if m[1] else []) + words[at + 1:]
        else:
            break
    if words[:1] == ["function"] and shell == SH:
        words = words[2:]
    while words and (words[0] in KEYWORDS or re.match(r"\w+\+?=", words[0]) and shell == SH):
        words = words[1:]
    if not words:
        return []
    if shell == CMD:
        words = [re.sub(r"^(@?[A-Za-z]+)/.*", lambda m: m[1] if m[1].lower().lstrip("@") in KNOWN else m[0], w) for w in words]  # del/q
    first = plain_name(words[0])
    if first in ("builtin", "command"):  # their cd changes the folder of this shell
        rest = next((i for i, w in enumerate(words) if w not in ("builtin", "command", "-p", "--")), len(words))
        if words[rest:] and plain_name(words[rest]) in FOLDER_CHANGERS:
            return [(plain_name(words[rest]), words[rest + 1:])]
    if first in WRAPPERS or shell == CMD and first in ("if", "for", "else"):
        return [(plain_name(w), words[i + 1:]) for i, w in enumerate(words) if i and plain_name(w) in KNOWN]
    return [(first, words[1:])]


def powershell_options(args: list[str]) -> tuple[list[str], list[str], list[str]]:
    """(the plain arguments and the paths given by name, -Destination, -Name). PowerShell takes any start of an option's
    name. One that could be a switch is read as a switch, so that what follows it is looked at."""
    plain, target, names, i = [], [], [], 0
    while i < len(args):
        a = args[i]
        i += 1
        if not re.match(r"-[A-Za-z]", a):
            plain.append(a)
            continue
        flag, colon, value = a[1:].lower().partition(":")
        full = next((v for v in PS_VALUES if v.startswith(flag)), None)
        if not full or any(s.startswith(flag) for s in PS_SWITCHES):
            continue
        if not colon or not value:
            value = args[i] if i < len(args) else ""
            i += 1
        if full in PS_PATHS:
            plain.append(value)
        elif full in ("destination", "name"):
            (target if full == "destination" else names).append(value)
    return plain, target, names


def said(cmd: Command, shell: str) -> list[str]:
    """What a command would print, where that can be read off it: echo, printf, a here-document, a PowerShell string."""
    texts = list(cmd.stdin)
    for name, args in programs(cmd.words, shell):
        if name in ("echo", "printf", "print", "write-output", "write-host"):
            args = [a.replace("\\n", "\n") for a in args if not re.match(r"-[neEr]+$", a)]
            texts += [" ".join(args)] + (args[1:] if name == "printf" else [])
        elif shell == PS and cmd.words and " " in cmd.words[0]:
            texts.append(cmd.words[0])
    return texts


class Check:
    """Goes through the commands in order, keeps the folder they run in, and raises Refused at the first that would change a
    locked thing."""

    def __init__(self, lock: Lock, cwd: str, depth: int = 0):
        self.lock, self.cwd, self.before, self.depth = lock, cwd, cwd, depth
        self.git_dirs: list[str] = []
        self.folders = {cwd}  # every folder a cd went to

    def text(self, text: str, shell: str) -> None:
        """Commands given to a shell of their own: a cd in them ends with it."""
        inside = Check(self.lock, self.cwd, self.depth + 1)
        inside.git_dirs = list(self.git_dirs)
        inside.run(Scanner(text, shell, self.lock.windows, self.depth).commands(), shell)
        if INTERPRETER.search(text) and CODE_WRITES.search(text):
            for piece in {p.rstrip("\\") for p in re.split(r"['\"`]", text) if "\n" not in p} - {""}:
                for folder in inside.folders:
                    if self.lock.hits(piece, folder):
                        raise Refused(piece)

    def file(self, path: str) -> None:
        if self.lock.hits(path, self.cwd):
            raise Refused(path)

    def run(self, commands: list[Command], shell: str) -> None:
        printed: list[str] = []  # by the pipeline so far
        for cmd in commands:
            if not cmd.after:
                printed = []
            state = (self.cwd, self.before, list(self.git_dirs))
            for part in cmd.inner:
                self.run(part, shell)
                if shell != PS:  # ( ) and $( ) are shells of their own; PowerShell's brackets are not
                    self.cwd, self.before, self.git_dirs = state[0], state[1], list(state[2])
            for path in cmd.outputs:
                self.file(path)
            inner = [t for part in cmd.inner for c in part for t in said(c, shell)]
            extra = self.assignments(cmd.words, shell)
            for name, args in programs(cmd.words, shell):
                self.command(name, args, shell, cmd.stdin + printed + inner, extra)
            if (cmd.before or cmd.after) and shell == SH:
                self.cwd, self.before = state[0], state[1]
            printed += said(cmd, shell)

    def assignments(self, words: list[str], shell: str) -> list[str]:
        """GIT_DIR and GIT_WORK_TREE set here: for this command, or for the ones after it too."""
        if shell == CMD and words and plain_name(words[0]) == "set":
            words = [" ".join(words[1:]).replace(" ", "=", 1)]
        found = re.findall(r"(?:^|\n)(?:\$(?:env:|\{env:))?GIT_(?:DIR|WORK_TREE)\}?(?:=|\n=?\n?)([^\n]+)", "\n".join(words), re.I)
        if found and (shell != SH or len(programs(words, shell)) == 0 or plain_name(words[0]) in ("export", "declare", "typeset", "set")):
            self.git_dirs += found
        return found

    def command(self, name: str, args: list[str], shell: str, stdin: list[str], git_dirs: list[str]) -> None:
        lock, ps = self.lock, shell == PS
        if name in FOLDER_CHANGERS:
            where = [a for a in args if not a.startswith("-") and not (shell == CMD and a.lower() == "/d")]
            back = name in ("popd", "pop-location") or "-" in args
            self.cwd, self.before = self.before if back else lock.norm(where[0] if where else "~", self.cwd), self.cwd
            self.folders.add(self.cwd)
        elif name == "git":
            self.git(args, git_dirs)
        elif name in ("eval", "iex", "invoke-expression"):
            for t in [" ".join(args), *stdin]:
                self.text(t, shell)
        elif name == "trap":
            args = [a for a in args if a != "--"]
            if args and args[0] not in ("-", "-l", "-p"):
                self.text(args[0], SH)
        elif name in SHELLS or name in ("source", "."):
            at = next((i for i, a in enumerate(args) if re.fullmatch(r"-\w*c\w*", a)), None)
            if at is not None and name in SHELLS:
                rest = args[at + 1:]
                while rest and re.match(r"[-+]", rest[0]):
                    rest = rest[2 if re.fullmatch(r"[-+]\w*[oO]", rest[0]) else 1:]
                stdin = with_output(rest[:1], stdin)
            for t in stdin:
                self.text(t, SH)
        elif name in POWERSHELLS:
            for t in with_output(powershell_text(args), stdin) or stdin:
                self.text(t, PS)
        elif name == "cmd":
            for i, a in enumerate(args):
                if m := re.match(r"/{1,2}[ck](.*)", a, re.I | re.S):
                    stdin = with_output([" ".join(quote(w) for w in [m[1], *args[i + 1:]] if w)], stdin)
                    break
            for t in stdin:
                self.text(t, CMD)
        elif name == "dd":
            for a in args:
                if a.startswith("of="):
                    self.file(a[3:])
        elif name in ("sed", "gsed", "perl", "ruby", "awk", "gawk"):
            if any(re.match(r"-[nEprsuzlae0-9]*i|--in-place|inplace$", a) for a in args):
                for a in args:
                    self.file(a)
        elif name in ("curl", "wget", "iwr", "irm", "invoke-webrequest", "invoke-restmethod"):
            for path in downloads(args):
                self.file(path)
        elif name in WRITERS | COPIERS | REMOVERS:
            self.files(name, args, ps)

    def files(self, name: str, args: list[str], ps: bool) -> None:
        lock = self.lock
        if lock.windows and name in CMD_NAMES and not ps or name in ("xcopy", "robocopy"):
            args = [a for a in args if not re.match(r"/{1,2}-?[A-Za-z]+(:.*)?$", a)]
        plain, targets = [], []
        if ps:
            plain, targets, names = powershell_options(args)
            plain += [p + "/" + n for p in plain or ["."] for n in names]
        else:
            i = 0
            while i < len(args):
                a = args[i]
                i += 1
                m = name in ("cp", "mv", "ln", "install") and re.match(r"-[A-Za-z]*?t(.*)$|--t[a-z-]*(?:=(.*))?$", a, re.S)
                if m:
                    value = m[1] or m[2]
                    if not value and i < len(args):
                        value = args[i]
                        i += 1
                    targets.append(value or "")
                elif not a.startswith("-") or a == "-":
                    plain.append(a)
        if name in WRITERS:
            for a in plain:
                self.file(a)
        if name in COPIERS:
            sources = plain
            if not targets and len(plain) > 1:
                # An option this does not know could leave its value last in PowerShell, so any but the first may be the target.
                targets = plain[1:] if ps else [plain[1 if name == "robocopy" else -1]]
                sources = plain[:1] if ps else [a for a in plain if a not in targets]
            recursive = name in WHOLE_FOLDER or name not in MOVERS and any(re.match(r"-[a-zA-Z]*[rRa]|--(recursive|archive)", a) for a in args)
            for target in targets:
                self.file(target)
                for source in sources:
                    into = target + "/" + re.split(r"[/\\]", source.rstrip("/\\"))[-1]
                    if lock.hits(into, self.cwd, above=True) and lock.keys(target, self.cwd) != lock.keys(into, self.cwd):
                        raise Refused(into)
                if recursive and lock.keys(target, self.cwd) & lock.folders:
                    raise Refused(target)
            plain = sources
        if name in REMOVERS:
            for a in plain:
                if lock.hits(a, self.cwd, above=True):
                    raise Refused(a)

    def git(self, args: list[str], git_dirs: list[str]) -> None:
        """git that rewrites files in the runner's own checkout. Its other worktrees are not that checkout."""
        cwd, dirs, i = self.cwd, [*self.git_dirs, *git_dirs], 0
        while i < len(args) and args[i].startswith("-"):
            flag, _, value = args[i].partition("=")
            if flag in ("-C", "-c", "--work-tree", "--git-dir", "--namespace", "--exec-path", "--config-env") and not value:
                i += 1
                value = args[i] if i < len(args) else ""
            if flag == "-C":
                cwd = self.lock.norm(value, cwd)
            elif flag in ("--work-tree", "--git-dir"):
                dirs.append(value)
            i += 1
        verb = args[i] if i < len(args) else ""
        if verb not in GIT_VERBS or verb == "stash" and args[i + 1:i + 2] in (["list"], ["show"]):
            return
        for d in [cwd, *(self.lock.norm(d, cwd) for d in dirs)]:
            repo = self.lock.repo_of(d)
            if repo and self.lock.keys(repo, "/") & self.lock.repos:
                raise Refused(f"the runner's checkout (git {verb})")


def with_output(texts: list[str], printed: list[str]) -> list[str]:
    """A shell's -c text; with a substitution in it, also what the commands in that print: bash -c "$(echo ...)"."""
    return texts + printed if any("$()" in t for t in texts) else texts


def quote(word: str) -> str:
    """A word back into cmd or PowerShell text: quoted if it is a path with spaces, not if it is a whole command."""
    return f'"{word}"' if re.match(r"([A-Za-z]:|[\\/~%$])", word) and " " in word else word


def powershell_text(args: list[str]) -> list[str]:
    """The commands on powershell's or pwsh's own command line; none when it runs a file or reads stdin."""
    i = 0
    while i < len(args):
        a = args[i]
        i += 1
        flag = a.lstrip("-/").lower()
        rest = " ".join(quote(w) for w in args[i:])
        if not re.match(r"[-/][A-Za-z]", a):
            return [] if a == "-" else [" ".join(quote(w) for w in args[i - 1:])]
        if "command".startswith(flag) or flag in ("commandwithargs", "cwa"):
            return [] if rest == "-" else [rest]
        if "encodedcommand".startswith(flag) or flag == "ec":
            try:
                return [base64.b64decode(args[i], validate=True).decode("utf-16-le")]
            except (IndexError, ValueError) as e:
                raise Unreadable("an encoded command") from e
        if "file".startswith(flag):
            return []
        if flag in ("ep", "wd") or any(v.startswith(flag) for v in PS_STARTUP):
            i += 1
    return []


def downloads(args: list[str]) -> list[str]:
    """The files curl, wget or Invoke-WebRequest may write to. A short option can hide in a group (-sLo), so each o counts."""
    out = []
    for i, a in enumerate(args):
        follows = args[i + 1:i + 2]
        if m := re.match(r"--?(?:output|output-d\w*|outf\w*)(?:[=:](.*))?$", a, re.I | re.S):
            out += [m[1]] if m[1] else follows
        if re.match(r"-[A-Za-z0-9#]", a):
            for m in re.finditer(r"[oO]", a):
                out += [a[m.end():]] if a[m.end():] else follows
    return [p for p in out if p]


def refusal(lock: Lock, tool: str, tool_input: dict, cwd: str) -> str | None:
    """Why this tool call is refused, or None."""
    try:
        if "command" in tool_input:
            Check(lock, lock.norm(cwd, "/")).text(str(tool_input["command"]), PS if tool == "PowerShell" else SH)
        else:
            Check(lock, lock.norm(cwd, "/")).file(str(tool_input.get("file_path") or tool_input["notebook_path"]))
    except Refused as e:
        return WHY.format(e)
    except Unreadable as e:
        return UNREADABLE.format(e)
    return None


# ---- the runner's side ----

def settings(files) -> dict:
    """What the runner adds to a session's --settings."""
    files = [os.path.abspath(f) for f in files]
    python = Path(sys.executable)
    if python.name.lower() == "pythonw.exe" and (python.parent / "python.exe").exists():
        python = python.parent / "python.exe"  # the scheduled task's Python has no stderr to say why
    hook = {"type": "command", "command": str(python), "args": ["-I", os.path.abspath(__file__), *files], "timeout": 30,
            "onFailure": "block"}  # a hook that cannot run refuses the call (Claude Code 2.1.295 or later)
    return {"permissions": {"deny": Lock(files).edit_rules()}, "hooks": {"PreToolUse": [{"matcher": TOOLS, "hooks": [hook]}]}}


def main() -> int:
    try:
        call = json.loads(sys.stdin.buffer.read().decode("utf-8"))
        why = refusal(Lock(sys.argv[1:]), call["tool_name"], call["tool_input"], call.get("cwd") or os.getcwd())
    except Exception as e:  # fail closed: a call it cannot judge is refused
        why = f"Refused: the bridge's policy file lock could not check this call ({type(e).__name__}: {e})."
    if why:
        sys.stderr.reconfigure(encoding="utf-8")
        print(why, file=sys.stderr)
    return 2 if why else 0


if __name__ == "__main__":
    sys.exit(main())
