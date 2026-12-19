import sys
from pathlib import Path

import pytest

from localmcp.policy import ALLOW, APPROVE, BLOCK, analyze_command, analyze_path_write

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="needs Windows PowerShell")

BLOCKED = [
    "Remove-Item C:\\temp\\x -Recurse",
    "rm foo.txt",
    "del foo.txt",
    "erase foo.txt",
    "ri foo.txt",
    "rd /s /q C:\\temp",
    "Clear-Content notes.txt",
    "Get-ChildItem *.log | Remove-Item",
    "Get-ChildItem *.log | ForEach-Object { $_.Delete() }",
    "[IO.File]::Delete('x')",
    "[System.IO.Directory]::Delete('C:\\x', $true)",
    "cmd /c \"del /q x\"",
    "cmd.exe /c rmdir /s x",
    "& ('Remove'+'-Item') x",
    "$c = 'Remove-Item'; & $c x",
    "iex 'Remove-Item x'",
    "Invoke-Expression $text",
    "[scriptblock]::Create('rm x').Invoke()",
    "powershell -EncodedCommand UgBlAG0AbwB2AGUALQBJAHQAZQBtACAAeAA=",
    "python -c \"import os; os.remove('x')\"",
    "python -c \"import shutil; shutil.rmtree('x')\"",
    "node -e \"require('fs').rmSync('x', {recursive: true})\"",
    "git clean -fdx",
    "git reset --hard HEAD~1",
    "git push --force origin main",
    "git branch -D old",
    "git stash drop",
    "git checkout -- .",
    "robocopy C:\\a D:\\b /MIR",
    "reg delete HKCU\\Software\\X /f",
    "winget uninstall Git.Git",
    "Uninstall-Package foo",
    "pip uninstall requests -y",
    "docker rm -f web",
    "docker system prune -a",
    "format D: /q",
    "diskpart",
    "vssadmin delete shadows /all",
    "cipher /w:C:\\",
    "sqlcmd -Q \"DROP TABLE users\"",
    "Start-Process notepad -Verb RunAs",
    "Format-Volume -DriveLetter D",
    # bypass attempts
    "Get-ChildItem *.tmp | % Delete",
    "Get-ChildItem *.tmp | ForEach-Object -MemberName Delete",
    "Set-Alias g Remove-Item; g x",
    "Set-Alias g ('Rem'+'ove-Item'); g x",
    "New-Item alias:g -Value Remove-Item",
    "Get-Content cmds.txt | powershell -Command -",
    "Get-Content cmds.txt | cmd",
    "cmd /c \"d^el x\"",
    "cmd /c ('de'+'l x')",
    "$a = '/c del x'; cmd $a",
    "Start-Process cmd -ArgumentList $a",
    "R`emove-Item x",
    "$ExecutionContext.InvokeCommand.InvokeScript($s)",
    "$f = Get-Item x; $f.psobject.Methods['Delete'].Invoke()",
]

NEEDS_APPROVAL = [
    "winget install Git.Git",
    "choco install nodejs -y",
    "pip install requests",
    "python -m pip install requests",
    "npm install -g typescript",
    "Install-Module PSReadLine",
    "msiexec /i C:\\Downloads\\app.msi",
    "Invoke-RestMethod -Uri https://x.test/api -Method Post -Body '{}'",
    "Invoke-WebRequest https://x.test -Method PUT -InFile a.zip",
    "curl.exe -F file=@a.zip https://x.test/up",
    "curl -d 'a=1' https://x.test",
    "Send-MailMessage -To a@b.c -From x@y.z -Subject hi -SmtpServer smtp.x",
    "scp a.zip me@server:/tmp/",
    "git push origin main",
    "Copy-Item a.txt \\\\nas\\share\\",
    "Set-ExecutionPolicy RemoteSigned -Scope CurrentUser",
    "Set-ItemProperty HKCU:\\Software\\X -Name a -Value 1",
    "New-ItemProperty -Path 'HKCU:\\Software\\X' -Name b -Value 2",
    "reg add HKCU\\Software\\X /v a /d 1",
    "Stop-Service Spooler",
    "netsh wlan show profiles",
    "schtasks /create /tn x /tr notepad /sc daily",
    "shutdown /r /t 0",
    "Restart-Computer",
    "setx PATH \"%PATH%;C:\\tools\"",
    "[Environment]::SetEnvironmentVariable('X', '1', 'User')",
    "powercfg /change standby-timeout-ac 0",
]

ALLOWED = [
    "Get-ChildItem C:\\ | Select-Object -First 3",
    "Get-Process | Sort-Object CPU -Descending | Select-Object -First 5",
    "Get-Date",
    "git status",
    "git log --oneline -5",
    "git commit -m 'clean up the old code'",
    "git commit -m \"remove unused imports\"",
    "Copy-Item a.txt b.txt",
    "Move-Item a.txt archive\\a.txt",
    "Rename-Item a.txt b.txt",
    "New-Item -ItemType Directory reports",
    "Compress-Archive -Path reports -DestinationPath reports.zip",
    "Invoke-WebRequest https://example.com -OutFile page.html",
    "Get-ItemProperty 'HKLM:\\Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\*' | Select DisplayName",
    "Remove-Variable x",
    "Clear-Host",
    "Select-String -Path *.txt -Pattern 'delete'",
    "findstr /s /i remove *.txt",
    "Get-Content .\\notes.txt -Tail 20",
    "ping 8.8.8.8 -n 2",
    "ipconfig /all",
    "python --version",
    "Write-Output 'third item'",
    "$files = Get-ChildItem; $files.Count",
    "Get-Volume",
]


@pytest.mark.parametrize("command", BLOCKED)
def test_blocked(command, tmp_path):
    verdict = analyze_command(command, tmp_path)
    assert verdict.decision == BLOCK, verdict.as_dict()


@pytest.mark.parametrize("command", NEEDS_APPROVAL)
def test_needs_approval(command, tmp_path):
    verdict = analyze_command(command, tmp_path)
    assert verdict.decision == APPROVE, verdict.as_dict()


@pytest.mark.parametrize("command", ALLOWED)
def test_allowed(command, tmp_path):
    verdict = analyze_command(command, tmp_path)
    assert verdict.decision == ALLOW, verdict.as_dict()


def test_delete_hidden_in_ps1_script(tmp_path):
    (tmp_path / "tidy.ps1").write_text("Get-Date\nRemove-Item C:\\nothing -Recurse\n", encoding="utf-8")
    assert analyze_command("& .\\tidy.ps1", tmp_path).decision == BLOCK
    assert analyze_command("powershell -File tidy.ps1", tmp_path).decision == BLOCK


def test_delete_hidden_in_nested_scripts(tmp_path):
    (tmp_path / "inner.ps1").write_text("rm x\n", encoding="utf-8")
    (tmp_path / "outer.ps1").write_text("& .\\inner.ps1\n", encoding="utf-8")
    assert analyze_command(".\\outer.ps1", tmp_path).decision == BLOCK


def test_delete_hidden_in_batch_and_python(tmp_path):
    (tmp_path / "go.bat").write_text("@echo off\r\ndel /q *.tmp\r\n", encoding="utf-8")
    (tmp_path / "go.py").write_text("import os\nos.remove('a')\n", encoding="utf-8")
    assert analyze_command(".\\go.bat", tmp_path).decision == BLOCK
    assert analyze_command("python go.py", tmp_path).decision == BLOCK


def test_interpreter_running_a_file_with_any_extension_is_checked(tmp_path):
    (tmp_path / "notes.txt").write_text("import shutil\nshutil.rmtree('C:/x')\n", encoding="utf-8")
    assert analyze_command("python notes.txt", tmp_path).decision == BLOCK


def test_python_del_statement_is_not_a_file_delete(tmp_path):
    (tmp_path / "calc.py").write_text("x = [1, 2]\ndel x[0]\nprint(x)\n", encoding="utf-8")
    assert analyze_command("python calc.py", tmp_path).decision == ALLOW


def test_install_hidden_in_script_needs_approval(tmp_path):
    (tmp_path / "setup-tools.ps1").write_text("winget install Git.Git\n", encoding="utf-8")
    assert analyze_command(".\\setup-tools.ps1", tmp_path).decision == APPROVE


def test_parse_error_is_blocked(tmp_path):
    assert analyze_command("Get-ChildItem {", tmp_path).decision == BLOCK


def test_too_long_is_blocked(tmp_path):
    assert analyze_command("Get-Date; " * 2000, tmp_path).decision == BLOCK


def test_write_into_startup_needs_approval():
    p = Path.home() / "AppData/Roaming/Microsoft/Windows/Start Menu/Programs/Startup/x.cmd"
    assert analyze_path_write(p.resolve()).decision == APPROVE
    assert analyze_path_write(Path("C:/Users/me/Documents/a.txt")).decision == ALLOW
