"""Decide whether a PowerShell command may run.

Three answers:
  block   - deletes (never allowed), admin elevation, and code we cannot inspect.
  approve - installs, sending data off the laptop, system settings: run only after the user says yes in chat.
  allow   - everything else.

Two layers, both best-effort:
  1. PowerShell's own parser (AST) lists every command, with aliases and full paths resolved
     (rm -> Remove-Item, C:\\...\\diskpart.exe -> diskpart), and every .NET method call.
     Command or method names built at run time are refused, since we cannot check them.
  2. A text scan over the command and over any script file it runs (.ps1, .py, .bat, ...),
     which catches deletes hidden inside strings, like cmd /c "del x" or python -c "os.remove(...)".

This is a seatbelt, not a wall: a determined program can still delete files in ways no scanner sees.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from .shell import run_powershell

BLOCK = "block"
APPROVE = "approve"
ALLOW = "allow"

MAX_COMMAND_CHARS = 8_000
MAX_SCRIPT_BYTES = 1_000_000
MAX_DEPTH = 3
SHELL_SCRIPTS = {".bat", ".cmd", ".sh", ".bash"}
POWERSHELL_SCRIPTS = {".ps1", ".psm1"}
CODE_SCRIPTS = {".py", ".pyw", ".js", ".mjs", ".cjs", ".ts", ".rb", ".pl", ".php", ".vbs", ".vbe",
                ".wsf", ".jse", ".sql", ".r", ".lua"}
SCRIPT_EXTENSIONS = SHELL_SCRIPTS | POWERSHELL_SCRIPTS | CODE_SCRIPTS

# --- AST layer ---------------------------------------------------------------------------------

ANALYZER = r"""
$ErrorActionPreference = 'Stop'
$stdin = [Console]::OpenStandardInput(); $buffer = New-Object System.IO.MemoryStream; $stdin.CopyTo($buffer)
$src = [Text.Encoding]::UTF8.GetString($buffer.ToArray())
$tokens = $null; $parseErrors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseInput($src, [ref]$tokens, [ref]$parseErrors)
$commands = New-Object System.Collections.ArrayList
$commandAsts = $ast.FindAll({ param($a) $a -is [System.Management.Automation.Language.CommandAst] }, $true)
foreach ($c in $commandAsts) {
    $name = $c.GetCommandName()
    $resolved = $name; $kind = 'Unknown'; $path = $null
    if ($name) {
        $info = Get-Command -Name $name -ErrorAction SilentlyContinue | Select-Object -First 1
        $hops = 0
        while ($info -and $info.CommandType -eq 'Alias' -and $hops -lt 5) {
            # ResolvedCommand is empty until the target's module loads, so look the target up by name.
            $target = if ($info.ResolvedCommandName) { $info.ResolvedCommandName } else { $info.Definition }
            $resolved = $target; $kind = 'Cmdlet'
            $info = if ($target) { Get-Command -Name $target -ErrorAction SilentlyContinue | Select-Object -First 1 } else { $null }
            $hops++
        }
        if ($info) {
            $kind = [string]$info.CommandType
            $resolved = $info.Name
            if ($kind -eq 'Application' -or $kind -eq 'ExternalScript') { $path = $info.Source }
        }
    }
    $cmdArgs = @($c.CommandElements | Select-Object -Skip 1 | ForEach-Object { $_.Extent.Text })
    # An argument is "dynamic" when its value is only known at run time ($var, (expr), "text $var").
    $dynamicArgs = $false
    foreach ($e in ($c.CommandElements | Select-Object -Skip 1)) {
        if ($e -is [System.Management.Automation.Language.CommandParameterAst]) { continue }
        if ($e -is [System.Management.Automation.Language.StringConstantExpressionAst]) { continue }
        if ($e -is [System.Management.Automation.Language.ExpandableStringExpressionAst] -and $e.NestedExpressions.Count -eq 0) { continue }
        if ($e -is [System.Management.Automation.Language.ConstantExpressionAst]) { continue }
        $dynamicArgs = $true
    }
    $piped = ($c.Parent -is [System.Management.Automation.Language.PipelineAst]) -and ($c.Parent.PipelineElements.IndexOf($c) -gt 0)
    [void]$commands.Add(@{ name = $name; resolved = $resolved; kind = $kind; path = $path; args = $cmdArgs; dynamicArgs = $dynamicArgs; piped = $piped })
}
$members = New-Object System.Collections.ArrayList
$memberAsts = $ast.FindAll({ param($a) $a -is [System.Management.Automation.Language.InvokeMemberExpressionAst] }, $true)
foreach ($m in $memberAsts) {
    $memberName = $null
    if ($m.Member -is [System.Management.Automation.Language.StringConstantExpressionAst]) { $memberName = $m.Member.Value }
    [void]$members.Add(@{ name = $memberName; target = $m.Expression.Extent.Text })
}
$errorText = @($parseErrors | ForEach-Object { $_.Message })
$result = @{ errors = $errorText; commands = $commands.ToArray(); members = $members.ToArray() }
[Console]::Out.Write(($result | ConvertTo-Json -Depth 6 -Compress))
"""

# Cmdlets whose verb deletes, minus the ones that only tidy the PowerShell session itself.
DELETE_VERBS = ("remove-", "clear-", "uninstall-", "unregister-")
SESSION_ONLY = {
    "remove-variable", "remove-module", "remove-job", "remove-psdrive", "remove-typedata",
    "remove-event", "remove-pssession", "remove-psbreakpoint", "clear-host", "clear-variable",
    "clear-history",
}
DELETE_CMDLETS = {"format-volume", "initialize-disk", "reset-physicaldisk"}
# Built-in aliases that delete, in case alias lookup fails on some machine.
DELETE_ALIASES = {"rm", "del", "erase", "rd", "rmdir", "ri", "rp", "clc", "cli", "clp"}
DYNAMIC_CODE_CMDLETS = {"invoke-expression", "add-type"}
SHELLS = {"powershell", "pwsh"}
# Bare (unquoted) words that make an external program delete something: "docker rm", "winget remove".
DELETE_WORDS = {
    "rm", "rmi", "rmdir", "rd", "del", "delete", "remove", "prune", "purge", "uninstall",
    "erase", "destroy", "wipe", "drop", "truncate", "clean", "unlink", "shred", "rimraf", "unregister",
}
DELETE_EXES = {"diskpart", "sdelete", "sdelete64", "fsutil", "format", "rimraf", "shred", "cleanmgr"}
# Programs whose arguments are search text or help topics, not actions.
TEXT_TOOLS = {"echo", "findstr", "find", "grep", "rg", "where", "help", "man", "tldr"}
# Programs that run code given to them as text or as a file of any name.
INTERPRETERS = {"powershell", "pwsh", "cmd", "bash", "sh", "wsl", "python", "python3", "py", "pythonw", "node",
                "deno", "bun", "ruby", "perl", "php", "cscript", "wscript", "mshta", "rundll32", "regsvr32",
                "msbuild", "installutil", "csi", "dotnet-script", "osascript", "conhost"}
# Commands that make new command names at run time, which the checker can't follow.
ALIAS_MAKERS = {"set-alias", "new-alias", "import-alias"}
LAUNCHERS = {"start-process", "invoke-command", "start-job", "start-threadjob", "invoke-item"}

# --- text layer ----------------------------------------------------------------------------------


def _rx(pattern: str, flags: int = re.IGNORECASE) -> re.Pattern[str]:
    return re.compile(pattern, flags)


_SEP = r"(?:^|[\s;&|(){}'\"`,])"  # start of a word in shell text
_ARGS = r"[^\n;|&'\"]*"  # rest of the same command, stopping at quotes so commit messages etc. don't count
_GIT = r"\bgit(?:\.exe)?\s+(?:(?:-C|-c)\s+\S+\s+|--\S+\s+)*"  # git plus global options, up to the subcommand

# Shell-style deletes. In PowerShell/cmd text any word position counts; in program code (.py, .js)
# only inside a string, so Python's `del x` statement is not mistaken for cmd's del.
SHELL_DELETE = _rx(_SEP + r"(del|erase|rd|rmdir|rm|ri|unlink|shred)(\.exe)?\s+\S")
CODE_SHELL_DELETE = _rx(r"['\"`]\s*(del|erase|rd|rmdir|rm|unlink|shred)(\.exe)?\s+\S")

BLOCK_TEXT: list[tuple[re.Pattern[str], str]] = [
    (_rx(r"\b(remove-item|remove-itemproperty|clear-content|clear-item|clear-recyclebin|clear-disk|"
         r"format-volume|remove-partition|initialize-disk|uninstall-(package|module|script|psresource|"
         r"windowsfeature))\b"), "deletes files or data"),
    (_rx(r"\.(delete|deletefile|deletedirectory|deletesubkey|deletesubkeytree|deletevalue|"
         r"movetorecyclebin)\s*\("), "calls a delete method"),
    (_rx(r"\bos\.(remove|unlink|rmdir|removedirs)\b|\bshutil\.rmtree\b|\.unlink\s*\(|\.rmdir\s*\(|"
         r"\bsend2trash\b|\.truncate\s*\("), "deletes files from code"),
    (_rx(r"\bfs(\.promises)?\.(rm|rmsync|unlink|unlinksync|rmdir|rmdirsync|truncate|truncatesync)\b|"
         r"\.(rmsync|unlinksync|rmdirsync|truncatesync)\s*\(|\bfs\b[^\n]*\.(rm|unlink|rmdir)\s*\(|"
         r"\brimraf\b|\bdel-cli\b"), "deletes files from Node"),
    (_rx(r"\bdrop\s+(table|database|schema|view|index|collection)\b|\btruncate\s+table\b|"
         r"\bdelete\s+from\b|\bdeletemany\b|\bdeleteone\b|\bflushall\b|\bflushdb\b"), "deletes database data"),
    (_rx(_GIT + r"(clean|rm|restore)\b|" + _GIT + r"reset\b" + _ARGS + r"--hard|" +
         _GIT + r"push\b" + _ARGS + r"\s(--force\S*|-f|--delete|-d|--mirror|--prune)(\s|$)|" +
         _GIT + r"branch\b" + _ARGS + r"\s(-d|--delete)(\s|$)|" + _GIT + r"stash\s+(drop|clear)\b|" +
         _GIT + r"checkout\b" + _ARGS + r"\s(--(\s|$)|\.(\s|$)|-f\b)|" +
         _GIT + r"(reflog\s+expire|gc\b" + _ARGS + r"--prune|filter-branch|filter-repo|update-ref\s+-d)"),
     "throws away git history or changes"),
    (_rx(r"\b(vssadmin|wbadmin|wmic|bcdedit)\b" + _ARGS + r"\b(delete|/deletevalue)\b|\bcall\s+uninstall\b|"
         r"\bcipher\b" + _ARGS + r"\s/w|\bformat(\.com)?\s+[a-z]:|\bdiskpart\b|\bsdelete(64)?\b|"
         r"\bfsutil\b|\bcleanmgr\b"), "wipes disks, backups or data"),
    (_rx(r"\brobocopy\b" + _ARGS + r"\s/(mir|purge|mov|move)\b"), "robocopy option that deletes files"),
    (_rx(r"\breg(\.exe)?\s+(delete|unload)\b"), "deletes registry entries"),
    (_rx(r"\bmsiexec\b" + _ARGS + r"\s[/-](x|uninstall)\b"), "uninstalls software"),
    (_rx(r"\binvokeverb(ex)?\s*\(\s*['\"]?delete"), "deletes through the Windows shell"),
    (_rx(r"\b(docker|podman|kubectl|helm|aws|az|gcloud|gh|npm|pnpm|yarn|pip|pip3|pipx|uv|conda|winget|choco|"
         r"scoop|wsl|terraform|pulumi|firebase|vercel|heroku|supabase|dotnet|cargo)\b" + _ARGS +
         r"\s(rm|rmi|prune|delete|remove|uninstall|destroy|purge|unregister|--unregister|deregister|clean)(\s|$)"),
     "deletes through a command-line tool"),
    (_rx(r"\b(iex|invoke-expression)\b|\[scriptblock\]::create|\bnew-object\b[^\n]*scriptblock|"
         r"\b(alias|function):\\?[a-z0-9_-]+|\$\{function:"),
     "runs code built from text, which can't be checked"),
    (_rx(_SEP + r"-(e|ec|en|enc|enco|encod|encode|encoded|encodedc\w*)\s+['\"]?[a-z0-9+/=]{16,}"),
     "runs an encoded command, which can't be checked"),
    (_rx(r"\bstart-process\b[^\n;|]*-verb\s+['\"]?runas|" + _SEP + r"(runas(\.exe)?|sudo|gsudo)\s"),
     "asks for admin rights, which this agent doesn't use"),
]

_NET = r"(^|[\s;&|(){}'\"`])"
APPROVE_TEXT: list[tuple[re.Pattern[str], str]] = [
    # installs
    (_rx(r"\b(winget|choco|scoop)\b" + _ARGS + r"\s(install|upgrade|update|import)\b"), "install"),
    (_rx(_NET + r"(pip|pip3|pipx|uv|poetry|conda|mamba|gem|cargo|go|dotnet|npm|pnpm|yarn|bun|deno|composer|"
         r"nuget|vcpkg)(\.exe)?\s+(-\S+\s+)*(install|i|add|ci|update|upgrade|sync|restore|tool\s+install)(\s|$)"),
     "install"),
    (_rx(r"\b-m\s+pip\s+install\b"), "install"),
    (_rx(r"\b(install-module|install-package|install-script|install-psresource|update-module|"
         r"add-appxpackage|add-appprovisionedpackage|add-windowscapability|enable-windowsoptionalfeature|"
         r"install-windowsfeature|install-language)\b"), "install"),
    (_rx(r"\bmsiexec\b|\.(msi|msix|msixbundle|appx|appxbundle)\b|"
         r"(^|[\\/\s'\"])[^\\/\s'\"]*(setup|install)[^\\/\s'\"]*\.exe\b|\bwsl\b" + _ARGS + r"--install"),
     "install"),
    # sending data off the laptop
    (_rx(r"\b(invoke-webrequest|invoke-restmethod|iwr|irm)\b[^\n;|]*\s-(method\s+['\"]?(post|put|patch|delete)|"
         r"body|infile|form)\b"), "send"),
    (_rx(r"\bcurl(\.exe)?\b[^\n;|]*\s(-d|-F|-T|--data\S*|--form\S*|--upload-file|--json|"
         r"-X\s*['\"]?(POST|PUT|PATCH|DELETE|post|put|patch|delete)|--request\s+\S*(POST|PUT|PATCH|post|put|patch))\b",
         0), "send"),
    (_rx(r"\bsend-mailmessage\b|" + _NET + r"(scp|sftp|ftp|pscp|psftp|rsync|rclone|ssh|plink|telnet|nc|ncat|"
         r"netcat)(\.exe)?\s"), "send"),
    (_rx(_GIT + r"(push|send-email|request-pull)\b"), "send"),
    (_rx(r"\bgh(\.exe)?\s+(gist|release|pr|issue|repo\s+create|api)\b"), "send"),
    (_rx(r"\b(aws|az|gcloud|gsutil|azcopy)\b" + _ARGS + r"\s(cp|sync|upload|mv|put)\b"), "send"),
    (_rx(r"\bstart-bitstransfer\b[^\n]*upload|\.(upload(file|data|string|values)(async|taskasync)?|"
         r"postasync|putasync|patchasync|sendasync|getrequeststream)\s*\("), "send"),
    (_rx(r"\b(invoke-command|enter-pssession|new-pssession|copy-item)\b[^\n;|]*-(computername|tosession|hostname)\b"),
     "send"),
    (_rx(r"(^|[\s'\"(=,])\\\\[a-z0-9_$-][a-z0-9._$-]*\\"), "send"),  # network share \\server\share
    (_rx(r"\bnet\s+use\b"), "send"),
    # system settings
    (_rx(r"\b(set-executionpolicy|set-mppreference|add-mppreference|set-netfirewall\w*|new-netfirewall\w*|"
         r"enable-netfirewall\w*|disable-netfirewall\w*|set-net\w+|new-net\w+|set-dnsclient\w*|"
         r"set-service|new-service|stop-service|start-service|restart-service|suspend-service|"
         r"register-scheduledtask|set-scheduledtask|enable-scheduledtask|disable-scheduledtask|start-scheduledtask|"
         r"set-date|set-timezone|rename-computer|restart-computer|stop-computer|add-computer|"
         r"new-localuser|set-localuser|enable-localuser|disable-localuser|add-localgroupmember|new-localgroup|"
         r"enable-netadapter\w*|disable-netadapter\w*|set-netadapter\w*|enable-psremoting|disable-psremoting|"
         r"enable-computerrestore|disable-computerrestore|enable-bitlocker|disable-bitlocker|"
         r"set-culture|set-winuserlanguagelist|set-winsystemlocale|set-winhomelocation|set-winuilanguageoverride|"
         r"checkpoint-computer|set-processmitigation|set-acl)\b"), "system"),
    (_rx(r"\b(set-itemproperty|new-itemproperty|new-item|set-item|rename-itemproperty|copy-itemproperty|"
         r"move-itemproperty|sp|ni|si)\b[^\n;|]*\b(hklm|hkcu|hkcr|hku|hkcc|registry::)"), "system"),
    (_rx(r"\breg(\.exe)?\s+(add|import|copy|restore|load|save)\b|\bregedit\b|\bregini\b"), "system"),
    (_rx(r"\bnetsh\b|\broute(\.exe)?\s+(add|change|-p)\b|\bipconfig\b" + _ARGS + r"/(release|renew|flushdns)|"
         r"\bsc(\.exe)?\s+(config|create|stop|start|failure|sdset)\b|\bnet\s+(stop|start|user|localgroup|share)\b|"
         r"\bschtasks\b" + _ARGS + r"/(create|change|run|end)\b|\b(powercfg|setx|icacls|takeown|attrib|"
         r"manage-bde|dism|sfc|gpupdate|secedit|auditpol|wevtutil|bcdedit)\b|\bshutdown(\.exe)?\b|\blogoff\b|"
         r"\bwsl\b" + _ARGS + r"--(shutdown|set-default)"), "system"),
    (_rx(r"\[environment\]::setenvironmentvariable\b|\\start menu\\programs\\startup|"
         r"\\currentversion\\(run|runonce)\b|\bshell:startup\b"), "system"),
]

CATEGORY_TEXT = {
    "install": "installs software",
    "send": "sends data off the laptop",
    "system": "changes a system setting",
    "screen": "uses the mouse and keyboard on the laptop's screen",
}


@dataclass
class Verdict:
    decision: str = ALLOW
    reasons: list[str] = field(default_factory=list)
    categories: set[str] = field(default_factory=set)

    def block(self, reason: str) -> None:
        self.decision = BLOCK
        if reason not in self.reasons:
            self.reasons.append(reason)

    def need_approval(self, category: str, detail: str) -> None:
        self.categories.add(category)
        if self.decision != BLOCK:
            self.decision = APPROVE
        reason = f"{CATEGORY_TEXT[category]} ({detail})"
        if reason not in self.reasons:
            self.reasons.append(reason)

    def merge(self, other: "Verdict") -> None:
        for r in other.reasons:
            if r not in self.reasons:
                self.reasons.append(r)
        self.categories |= other.categories
        if other.decision == BLOCK:
            self.decision = BLOCK
        elif other.decision == APPROVE and self.decision == ALLOW:
            self.decision = APPROVE

    def as_dict(self) -> dict:
        return {"decision": self.decision, "reasons": self.reasons, "categories": sorted(self.categories)}


def _snippet(match: re.Match[str]) -> str:
    text = " ".join(match.group(0).split())
    return text if len(text) <= 60 else text[:57] + "..."


def scan_text(text: str, verdict: Verdict, origin: str = "", code: bool = False) -> None:
    """Regex layer. code=True for program source (.py, .js ...), where shell words only count inside strings.

    Also scans a copy with cmd's ^ and PowerShell's ` escape characters removed, so d^el and `r`m don't slip by.
    """
    _scan_once(text, verdict, origin, code)
    plain = text.replace("^", "").replace("`", "")
    if plain != text:
        _scan_once(plain, verdict, origin, code)


def _scan_once(text: str, verdict: Verdict, origin: str, code: bool) -> None:
    where = f" in {origin}" if origin else ""
    shell_delete = CODE_SHELL_DELETE if code else SHELL_DELETE
    m = shell_delete.search(text)
    if m:
        verdict.block(f"deletes files{where}: '{_snippet(m)}'")
    for pattern, reason in BLOCK_TEXT:
        m = pattern.search(text)
        if m:
            verdict.block(f"{reason}{where}: '{_snippet(m)}'")
    for pattern, category in APPROVE_TEXT:
        m = pattern.search(text)
        if m:
            verdict.need_approval(category, f"'{_snippet(m)}'{where}")


def _strip_quotes(text: str) -> str:
    text = text.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "'\"":
        return text[1:-1]
    return text


def _is_quoted(text: str) -> bool:
    return text[:1] in ("'", '"', "@")


def _script_files(args: list[str], cwd: Path, path: str | None, any_extension: bool = False) -> list[Path]:
    """Script files a command will run: the command itself if it is a script, plus script-looking args.
    any_extension: for interpreters (python notes.txt runs a .txt), every existing file argument counts."""
    found: list[Path] = []
    candidates = ([path] if path else []) + [_strip_quotes(a) for a in args]
    for item in candidates:
        if not item or item.startswith("-") or len(item) > 400 or "$" in item:
            continue
        try:
            p = Path(os.path.expandvars(os.path.expanduser(item)))
            if not p.is_absolute():
                p = cwd / p
            wanted = any_extension or p.suffix.lower() in SCRIPT_EXTENSIONS
            if wanted and p.suffix.lower() not in (".exe", ".dll", ".com") and p.is_file():
                resolved = p.resolve()
                if resolved not in found:
                    found.append(resolved)
        except (OSError, ValueError):
            continue
    return found


def _read_script(p: Path) -> str | None:
    try:
        if p.stat().st_size > MAX_SCRIPT_BYTES:
            return None
        data = p.read_bytes()
    except OSError:
        return None
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return data.decode("utf-16", errors="replace")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("latin-1")


def _check_command(cmd: dict, verdict: Verdict) -> None:
    name = cmd.get("name")
    resolved = (cmd.get("resolved") or name or "").lower()
    stem = Path(resolved).stem.lower() if resolved else ""
    args = [str(a) for a in (cmd.get("args") or [])]

    if not name:
        verdict.block("runs a command whose name is built at run time, which can't be checked")
        return
    if resolved.startswith(DELETE_VERBS) and resolved not in SESSION_ONLY:
        verdict.block(f"deletes: {cmd.get('resolved') or name}")
    if name.lower() in DELETE_ALIASES:
        verdict.block(f"deletes: {name}")
    if resolved in DELETE_CMDLETS:
        verdict.block(f"wipes a disk: {resolved}")
    if resolved in DYNAMIC_CODE_CMDLETS:
        verdict.block(f"runs code built from text, which can't be checked: {resolved}")
    if stem in DELETE_EXES:
        verdict.block(f"deletes or wipes data: {stem}")
    if resolved in ALIAS_MAKERS:
        verdict.block(f"makes a new command name at run time ({resolved}), which can't be checked")
    if resolved in ("foreach-object", "where-object") and any(
            _strip_quotes(a).lower().startswith(("delete", "movetorecyclebin")) for a in args):
        verdict.block("calls a delete method through ForEach-Object")
    if stem in INTERPRETERS:
        if cmd.get("piped"):
            verdict.block(f"feeds text into {stem} to run as code, which can't be checked")
        if cmd.get("dynamicArgs"):
            verdict.block(f"gives {stem} code that is only known at run time, which can't be checked")
    if resolved in LAUNCHERS and cmd.get("dynamicArgs"):
        launched = " ".join(args).lower()
        if any(re.search(rf"\b{re.escape(i)}(\.exe)?\b", launched) for i in INTERPRETERS):
            verdict.block(f"{resolved} starts a shell with arguments only known at run time, which can't be checked")

    if cmd.get("kind") in ("Application", "Unknown") and stem not in TEXT_TOOLS:
        bare = [a.lower() for a in args if not _is_quoted(a)]
        words = {w.lstrip("-/") for a in bare for w in a.split()}
        hit = sorted(words & DELETE_WORDS)
        if hit:
            verdict.block(f"'{stem or name}' is given a delete-type option: {', '.join(hit)}")
        if stem in SHELLS and any(a in ("-encodedcommand", "-enc", "-e", "-ec") for a in bare):
            verdict.block("runs an encoded PowerShell command, which can't be checked")


def _check_member(member: dict, verdict: Verdict) -> None:
    name = member.get("name")
    if name is None:
        verdict.block("calls a .NET method whose name is built at run time, which can't be checked")
        return
    low = name.lower()
    target = str(member.get("target") or "").lower()
    if low.startswith("delete") or low in ("movetorecyclebin", "truncate", "setlength"):
        verdict.block(f"calls a delete method: .{name}()")
    if low == "create" and "scriptblock" in target:
        verdict.block("builds code from text ([scriptblock]::Create), which can't be checked")
    if low in ("invokeverb", "invokeverbex"):
        verdict.block(f"uses a Windows shell verb that can't be checked: .{name}()")
    if low in ("invokescript", "newscriptblock", "expandstring", "invokecommand") or "delete" in target:
        verdict.block(f"runs code or a delete method in a way that can't be checked: .{name}()")


def _ast_report(source: str, cwd: Path) -> dict:
    result = run_powershell(ANALYZER, cwd=cwd, timeout=30, max_output=20_000_000, stdin_text=source)
    if result["timed_out"]:
        raise RuntimeError("the command checker timed out, so the command was not run")
    try:
        report = json.loads(result["stdout"])
    except json.JSONDecodeError as exc:
        detail = (result["stderr"] or result["stdout"])[:300]
        raise RuntimeError(f"the command checker failed, so the command was not run: {detail}") from exc
    if not isinstance(report, dict) or "commands" not in report:
        raise RuntimeError("the command checker returned bad output, so the command was not run")
    return report


def analyze_powershell(source: str, cwd: Path, verdict: Verdict | None = None, depth: int = 0,
                       origin: str = "") -> Verdict:
    verdict = verdict or Verdict()
    scan_text(source, verdict, origin)
    try:
        report = _ast_report(source, cwd)
    except RuntimeError as exc:
        verdict.block(str(exc))  # fail closed
        return verdict

    if report.get("errors"):
        where = f" ({origin})" if origin else ""
        verdict.block(f"PowerShell can't parse this{where}: " + "; ".join(report["errors"][:3]))
    for cmd in report.get("commands") or []:
        _check_command(cmd, verdict)
        # Look inside a script the command names by path (.\x.ps1, C:\t\x.bat), not inside installed
        # tools found on PATH by bare name (npm, choco): those are launchers, not the AI's own code.
        name = str(cmd.get("name") or "")
        named_by_path = any(ch in name for ch in "\\/") or Path(name).suffix.lower() in SCRIPT_EXTENSIONS
        own_path = cmd.get("path") if named_by_path else None
        stem = Path(str(cmd.get("resolved") or name)).stem.lower()
        for script in _script_files(cmd.get("args") or [], cwd, own_path, any_extension=stem in INTERPRETERS):
            _check_script(script, verdict, depth, shell_like=stem in ("cmd", "bash", "sh", "wsl"))
    for member in report.get("members") or []:
        _check_member(member, verdict)
    return verdict


def _check_script(script: Path, verdict: Verdict, depth: int, shell_like: bool = False) -> None:
    label = script.name
    if depth >= MAX_DEPTH:
        verdict.block(f"scripts call each other too deeply to check ({label})")
        return
    text = _read_script(script)
    if text is None:
        verdict.block(f"script is too big or unreadable to check: {label}")
        return
    suffix = script.suffix.lower()
    if suffix in POWERSHELL_SCRIPTS:
        analyze_powershell(text, script.parent, verdict, depth + 1, origin=label)
    elif suffix in SHELL_SCRIPTS or shell_like:
        scan_text(text, verdict, origin=label, code=False)
    else:
        scan_text(text, verdict, origin=label, code=True)


def analyze_command(command: str, cwd: Path) -> Verdict:
    """Check one PowerShell command line (or several lines) before running it."""
    verdict = Verdict()
    if len(command) > MAX_COMMAND_CHARS:
        verdict.block(f"command is longer than {MAX_COMMAND_CHARS} characters; save it as a .ps1 with "
                      "write_file and run that instead")
        return verdict
    if "\x00" in command:
        verdict.block("command contains a NUL character")
        return verdict
    return analyze_powershell(command, cwd, verdict)


def analyze_path_write(path: Path) -> Verdict:
    """write_file / download_file: writing into autostart places or saving installers needs approval."""
    verdict = Verdict()
    low = str(path).lower()
    if "\\start menu\\programs\\startup" in low or low.endswith("profile.ps1"):
        verdict.need_approval("system", f"writes to a place that runs at startup: {path}")
    if path.suffix.lower() in (".msi", ".msix", ".appx", ".msixbundle", ".appxbundle"):
        verdict.need_approval("install", f"saves an installer: {path.name}")
    return verdict
