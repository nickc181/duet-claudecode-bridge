"""Duet Bridge runner: opening a session in a terminal window (Windows Terminal, Ghostty or Terminal.app)."""
from bridge_common import *  # noqa: F401,F403 (log, subprocess, shlex, shutil, os, tempfile, Path)


def ps_quote(value: str) -> str:
    """One PowerShell single-quoted literal, so a path with spaces or quotes survives the trip."""
    return "'" + str(value).replace("'", "''") + "'"


def open_in_windows_terminal(session: dict, cwd: Path, code: list[str]) -> None:
    """Windows: a new Windows Terminal window, or a console of its own when wt is not installed."""
    shell = shutil.which("pwsh") or shutil.which("powershell") or "powershell"
    # The whole launcher call goes in one -Command string: wt would otherwise try to read
    # --dir and --session as its own options.
    inner = "& " + " ".join(ps_quote(a) for a in code)
    run = [shell, "-NoLogo", "-NoExit", "-ExecutionPolicy", "Bypass", "-Command", inner]
    wt = shutil.which("wt")
    if wt:
        # -w -1 asks for a new window instead of a tab in whichever one has focus.
        try:
            subprocess.run([wt, "-w", "-1", "new-tab", "-d", str(cwd), *run],
                           check=True, capture_output=True, timeout=30)
            log(f"open_on_mac {session['id']}: opened in {cwd} (Windows Terminal)")
            return
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as e:
            log(f"open_on_mac {session['id']}: Windows Terminal failed ({e}); using a console window")
    subprocess.Popen(run, cwd=str(cwd), creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0))
    log(f"open_on_mac {session['id']}: opened in {cwd} (console window)")


def ghostty_installed() -> bool:
    return subprocess.run(["open", "-Ra", "Ghostty"], capture_output=True, check=False).returncode == 0


def open_in_ghostty(session: dict, cwd: Path, code: list[str]) -> None:
    # First choice: ask the Ghostty that is already running for a new window. No Ghostty prompt, no hidden copy.
    # A login shell, because a command Ghostty starts this way does not find claude or node on its own.
    shell = shlex.join(["/bin/zsh", "-lic", shlex.join(code)])
    # macOS asks once if the runner can control Ghostty. Until someone clicks, osascript waits; a refusal fails it.
    try:
        r = subprocess.run(["osascript", "-e", GHOSTTY_WINDOW, str(cwd), shell],
                           capture_output=True, encoding="utf-8", errors="replace", check=False, timeout=30)
        if r.returncode == 0:
            log(f"open_on_mac {session['id']}: opened in {cwd} (Ghostty window {r.stdout.strip()})")
            return
        why = r.stderr.strip()[:200]
    except subprocess.TimeoutExpired:
        why = "no answer in 30 s (the macOS Automation prompt may be waiting)"
    log(f"open_on_mac {session['id']}: Ghostty AppleScript failed ({why}); using open -na")
    subprocess.run(["open", "-na", "Ghostty", "--args", f"--working-directory={cwd}", "-e", *code],
                   check=False, timeout=30)
    log(f"open_on_mac {session['id']}: opened in {cwd} (separate Ghostty copy)")


def open_in_terminal(session: dict, cwd: Path, code: list[str]) -> None:
    """Ghostty is not installed: open the window in Terminal.app."""
    shell = f"cd {shlex.join([str(cwd)])} && {shlex.join(code)}"
    # macOS asks once if the runner can control Terminal. Until someone clicks, osascript waits; a refusal fails it.
    try:
        r = subprocess.run(["osascript", "-e", TERMINAL_WINDOW, shell],
                           capture_output=True, encoding="utf-8", errors="replace", check=False, timeout=30)
        if r.returncode == 0:
            log(f"open_on_mac {session['id']}: opened in {cwd} (Terminal window)")
            return
        why = r.stderr.strip()[:200]
    except subprocess.TimeoutExpired:
        why = "no answer in 30 s (the macOS Automation prompt may be waiting)"
    # Second choice: a .command file opens in Terminal without any Automation grant.
    log(f"open_on_mac {session['id']}: Terminal AppleScript failed ({why}); using a .command file")
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".command", prefix="duet-open-", delete=False) as f:
        f.write(f"#!/bin/zsh -l\n{shell}\n")
        path = f.name
    os.chmod(path, 0o700)
    subprocess.run(["open", "-a", "Terminal", path], check=False, timeout=30)
    log(f"open_on_mac {session['id']}: opened in {cwd} (Terminal, .command file)")


TERMINAL_WINDOW = """
on run argv
  tell application "Terminal"
    do script (item 1 of argv)
    activate
  end tell
end run
"""


# Arguments: the folder, then the command line. Ghostty 1.3 has this AppleScript dictionary.
GHOSTTY_WINDOW = """
on run argv
  tell application "Ghostty"
    set cfg to new surface configuration
    set initial working directory of cfg to item 1 of argv
    set command of cfg to item 2 of argv
    set w to new window with configuration cfg
    activate
    return id of w
  end tell
end run
"""
