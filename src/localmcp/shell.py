"""Run PowerShell safely: no window, no input, a hard timeout that kills the whole process tree,
UTF-8 output, and output trimmed to a size ChatGPT can take."""

from __future__ import annotations

import base64
import html
import os
import re
import shutil
import subprocess
import time
from functools import lru_cache
from pathlib import Path

CREATE_NO_WINDOW = 0x08000000
CREATE_NEW_PROCESS_GROUP = 0x00000200

# The command travels in an environment variable and runs as a script block. That way error messages
# quote only the command's own line, not this wrapper. Then: no progress bars (they turn into XML noise
# when output is captured), UTF-8 in and out, no prompts, and a real exit code.
LOADER = (
    "$ProgressPreference = 'SilentlyContinue'; $ConfirmPreference = 'None'; "
    "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; $OutputEncoding = [System.Text.Encoding]::UTF8; "
    "$__localmcp = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($env:LOCALMCP_CMD)); "
    "[Environment]::SetEnvironmentVariable('LOCALMCP_CMD', $null); $global:LASTEXITCODE = 0; "
    ". ([scriptblock]::Create($__localmcp)); $__ok = $?; "
    "if ($global:LASTEXITCODE) { exit $global:LASTEXITCODE } elseif (-not $__ok) { exit 1 } else { exit 0 }"
)

_CLIXML = re.compile(r"#< CLIXML\r?\n?")
_CLIXML_STRING = re.compile(r'<S S="(?:Error|Warning|Verbose|Debug|Information)">(.*?)</S>', re.DOTALL)


@lru_cache(maxsize=1)
def powershell_exe(preference: str = "auto") -> str:
    """PowerShell 7 (pwsh) if installed, else the Windows PowerShell 5.1 that ships with Windows."""
    if preference != "auto":
        return preference
    pwsh = shutil.which("pwsh")
    if pwsh:
        return pwsh
    system_root = os.environ.get("SystemRoot", r"C:\Windows")
    return str(Path(system_root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe")


def encode_command(script: str) -> str:
    """PowerShell's -EncodedCommand wants base64 of UTF-16LE: this avoids every quoting problem."""
    return base64.b64encode(script.encode("utf-16-le")).decode("ascii")


def build_args(shell: str = "auto") -> list[str]:
    return [powershell_exe(shell), "-NoProfile", "-NonInteractive", "-NoLogo",
            "-EncodedCommand", encode_command(LOADER)]


def child_env(script: str, extra_env: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ)
    # Never hand our own settings to the commands we run.
    for key in list(env):
        if key.upper().startswith("LOCALMCP_"):
            env.pop(key)
    env["NO_COLOR"] = "1"
    env["TERM"] = "dumb"
    if extra_env:
        env.update(extra_env)
    env["LOCALMCP_CMD"] = base64.b64encode(script.encode("utf-8")).decode("ascii")
    return env


def clean_stderr(text: str) -> str:
    """Windows PowerShell sometimes writes errors as CLIXML. Turn that back into plain text."""
    if "#< CLIXML" not in text:
        return text
    parts = _CLIXML_STRING.findall(text)
    if not parts:
        return _CLIXML.sub("", text)
    joined = "".join(parts).replace("_x000D_", "").replace("_x000A_", "\n")
    return html.unescape(joined).strip() + "\n"


def truncate(text: str, limit: int) -> str:
    """Keep the start and (mostly) the end, which is where errors and results usually are."""
    data = text.encode("utf-8")
    if len(data) <= limit:
        return text
    head = limit // 4
    tail = limit - head
    cut = len(data) - head - tail
    start = data[:head].decode("utf-8", errors="ignore")
    end = data[-tail:].decode("utf-8", errors="ignore")
    return f"{start}\n... [{cut:,} bytes cut from the middle; total {len(data):,} bytes] ...\n{end}"


def decode(data: bytes) -> str:
    if data.startswith(b"\xef\xbb\xbf"):
        data = data[3:]
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("cp1252", errors="replace")


def kill_tree(pid: int) -> None:
    """Stop a process and everything it started (taskkill /T), so nothing keeps running after a timeout."""
    subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)], stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL, creationflags=CREATE_NO_WINDOW, check=False)


def run_powershell(script: str, cwd: Path | str | None = None, timeout: float = 60, max_output: int = 20_000,
                   extra_env: dict[str, str] | None = None, shell: str = "auto",
                   stdin_text: str | None = None) -> dict:
    """Run a script and return exit_code, stdout, stderr, timed_out and duration_seconds.

    stdin_text is for our own helper scripts only; commands from ChatGPT get no input, so anything
    that waits for typing fails at once instead of hanging until the timeout.
    """
    started = time.monotonic()
    proc = subprocess.Popen(
        build_args(shell),
        cwd=str(cwd) if cwd else None,
        stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=child_env(script, extra_env),
        creationflags=CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP,
    )
    timed_out = False
    stdin_bytes = stdin_text.encode("utf-8") if stdin_text is not None else None
    try:
        out, err = proc.communicate(input=stdin_bytes, timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        kill_tree(proc.pid)
        try:
            out, err = proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            # A grandchild still holds the pipes open; give up on its output.
            proc.kill()
            out, err = b"", b"(output lost: a child process would not stop)"
    stdout = decode(out or b"")
    stderr = clean_stderr(decode(err or b""))
    return {
        "exit_code": proc.returncode,
        # PowerShell often keeps going after an error with exit code 0; this says whether any error was printed.
        "had_errors": bool(stderr.strip()),
        "stdout": truncate(stdout, max_output),
        "stderr": truncate(stderr, max(max_output // 2, 2_000)),
        "timed_out": timed_out,
        "duration_seconds": round(time.monotonic() - started, 2),
    }
