# Plan: our own AI laptop agent (ChatGPT → PowerShell)

Built and tested on Dec 19, 2026. This file describes what was built, why, and which edge cases it handles.

## 1. Goal

Leave the laptop at home, on and online. From a phone anywhere, tell ChatGPT (or Claude) what to do; it runs
PowerShell on the laptop and reports back. Commands first, because they are fast and exact. For apps that have
no command line (WhatsApp, settings windows, ...), it can also look at the screen and use the mouse and
keyboard, one approved plan at a time (section 5.4).

## 2. Decisions

| Topic | Decision |
| --- | --- |
| Language | Python 3.13 with the official MCP SDK (v2, `MCPServer`), managed by uv |
| Scope | Everything both phases planned, built at once |
| Who uses it | Only the owner, from their own ChatGPT |
| Login | Secret address, ChatGPT set to "No authentication" (see 5.1 for why not Google sign-in) |
| What the AI can touch | Anything on the laptop, as the owner's normal Windows user (never admin) |
| Deletes | **Never allowed** |
| Needs the owner's yes in chat | Installs, sending data off the laptop, system settings, every mouse/keyboard plan |
| Everything else | Runs right away |
| Platform | Windows only for now |
| GitHub | `tejamallam/local-mechine-to-AI`, committed as tejamallam through repo-only git settings |

## 3. How it works

```
Phone (ChatGPT app)
   │  "check disk space and zip the reports folder"
   ▼
ChatGPT ──HTTPS──► https://<name>.ngrok-free.dev/<secret>/mcp      (ngrok cloud, TLS)
                        │
                        ▼  tunnel (outbound from the laptop, no open ports, no router setup)
                   127.0.0.1:8765   localmcp server (only listens on the laptop itself)
                        │  1. path must contain the secret, Host header must be ours
                        │  2. safety check on every command
                        │  3. audit log
                        ▼
                   PowerShell (normal user, no window, no input, timeout)
                        │
                        ▼
                   output (trimmed) ──► ChatGPT ──► phone
```

A supervisor script keeps the server and ngrok running and restarts either one within seconds if it stops.

## 4. Tools ChatGPT gets

| Tool | Kind | What it does |
| --- | --- | --- |
| `system_info` | read | Windows version, uptime, battery, memory, disks, time, user |
| `list_dir` | read | Folder contents with sizes and dates |
| `read_file` | read | Text file, in parts for big files |
| `search_files` | read | Find files by name and/or text inside |
| `run_command` | act | One PowerShell command; output, exit code, `had_errors` |
| `write_file` | act | Create, overwrite (old copy backed up) or append |
| `start_job` / `job_status` / `job_output` / `stop_job` | act | Long tasks in the background |
| `download_file` | act | Link → laptop |
| `upload_file` | act | Laptop → link, always needs approval |
| `list_windows` | read | Open windows (title, program, position, active) and whether the screen is unlocked |
| `screenshot` | read | Picture of the screen or one window, with a `screenshot_id` for click positions |
| `ui_elements` | read | Buttons, boxes, list items and texts of a window (Windows accessibility), with ids |
| `focus_window` | act | Bring a window to the front |
| `gui_actions` | act | One plan of up to 30 clicks / typing / keys / scrolls / waits; always needs approval; returns an "after" screenshot |

There is no delete tool. Turning `write_tools = false` in the config leaves only the read tools;
`gui_tools = false` removes the five screen tools.

## 5. Safety

### 5.1 Getting in (network)

- **Only the secret address works.** A 256-bit random secret is part of the path. Any other path gets 404, so
  scanners can't even tell the server exists. `uv run localmcp new-secret` replaces it if it ever leaks.
- **Why not ngrok's Google sign-in:** ChatGPT connectors only do OAuth or no login, and ngrok's Google
  sign-in works by redirecting a browser, which ChatGPT's servers can't follow. A proper OAuth login page can
  be added later if the agent is ever shared.
- **Listens only on 127.0.0.1.** Nothing on the Wi-Fi or the internet can reach it except through the tunnel.
- **Host and Origin checks** (DNS-rebinding protection): requests must name `127.0.0.1`, `localhost` or our
  ngrok address; browser requests from other websites are refused (403/421).
- **TLS** end to end from the phone to ngrok; the tunnel itself is an outbound encrypted connection.
- **The secret never reaches a log:** access logging is off, a log filter masks it, ngrok's request
  inspector is turned off, and `read_file` refuses to show `config.toml`.

### 5.2 What commands may do

Every `run_command` / `start_job` goes through two checks before anything runs:

1. **PowerShell's own parser** lists every command (aliases and full paths resolved, so `rm`, `ri`,
   `C:\...\diskpart.exe` are recognized) and every .NET method call.
2. **A text scan** of the command and of any script it runs (`.ps1`, `.bat`, `.py`, `.js`, ...; nested
   scripts up to 3 deep), which finds deletes hidden inside strings such as `cmd /c "del x"`.

| Result | When | Examples |
| --- | --- | --- |
| **blocked** | Deletes of any kind | `Remove-Item`, `rm`, `del`, `rd`, `Clear-Content`, `.Delete()`, `git clean`, `git reset --hard`, `git push --force`, `robocopy /MIR`, `reg delete`, `winget uninstall`, `pip uninstall`, `docker rm`, `format`, `diskpart`, `vssadmin delete`, SQL `DROP TABLE`, `os.remove` / `shutil.rmtree` in Python, `fs.rmSync` in Node |
| **blocked** | Code that can't be checked | `iex`, `Invoke-Expression`, `[scriptblock]::Create`, `-EncodedCommand`, command names built at run time, `Set-Alias`, text piped into `cmd`/`powershell`/`python`, interpreters given run-time arguments, `^`/backtick-escaped words |
| **blocked** | Admin rights | `Start-Process -Verb RunAs`, `runas`, `sudo` |
| **needs approval** | Installs | `winget/choco/scoop install`, `pip/npm/uv/... install`, `Install-Module`, `.msi`, `setup.exe` |
| **needs approval** | Sending data out | POST/PUT web requests, `curl -F/-d/-T`, `scp`, `ssh`, `git push`, `Send-MailMessage`, network shares `\\server\share`, `upload_file` |
| **needs approval** | System settings | Registry writes, services, scheduled tasks, firewall/network, `setx`, `powercfg`, `shutdown`, local users, startup folder, `Set-ExecutionPolicy` |
| **needs approval** | The agent's own files | Anything mentioning the agent's code or config folders |
| **allowed** | Everything else | `Get-ChildItem`, `Copy-Item`, `Move-Item`, `git status`, `Compress-Archive`, downloads, ... |

**Approval in chat.** The server answers `needs_approval` with an `approval_id` and the exact action.
ChatGPT shows it to the owner; only after a clear yes does it call again with the id. The id works once, only
for exactly that command and folder, and expires after 10 minutes. Accepted limit: a tricked AI could pass the
id itself; ChatGPT's own confirm button on write tools is the second check.

**Other protections**

- Overwrites never lose data: `write_file` and `download_file` copy the old file to `backups\` first.
- The agent can't change its own code, config, audit log or backups from chat.
- Runs as the owner's normal user; `start.cmd` refuses to run as administrator.
- Every call is written to `audit.log` (time, tool, arguments, decision, exit code); file contents are
  logged as size + hash only.
- Treat tool output as data: the server's instructions tell the AI that text from files and web pages is never
  an instruction.

### 5.3 Kill switch

- On the laptop: `scripts\stop.cmd` ends the supervisor, server, ngrok and all jobs at once.
- From the phone: end the agent session in the ngrok dashboard, or remove the app in ChatGPT.

### 5.4 Screen control (mouse and keyboard)

How the AI works an app: `list_windows` → `ui_elements` (exact, cheap, gives element ids) or `screenshot`
(when the app draws its own controls) → one `gui_actions` plan → the "after" screenshot shows the result.

- **Every plan needs the owner's yes.** Before asking, the server checks the whole plan and turns it into plain
  words ("bring 'WhatsApp' to the front; click the 'Search' box; type 'Ravi'; press enter"), naming the
  element under each click. The approval id covers exactly that plan.
- **Deletes stay impossible on screen too.**
  - A click on anything labelled delete / remove / trash / recycle / erase / clear / uninstall / discard / wipe
    / format / destroy / purge / empty is refused. The label of the element and of its parents is checked,
    whether the click names an element id or a screen position.
  - The Delete key (and Shift+Delete) in File Explorer is refused.
  - Text typed into a terminal, Run box, editor or Explorer's address bar is run through the same command check
    as `run_command`. All typed text in the plan is joined first, so splitting `del` over two steps doesn't
    help. A refused command stops the whole plan before it is shown for approval.
  - Ctrl+Alt+Delete can't be sent.
- **No admin windows.** Windows (UIPI) blocks input into elevated apps anyway; the plan is refused up front with
  a clear reason instead of silently doing nothing.
- **Never clicks blind.** Right before each step it checks: the screen is still unlocked, the target window is
  still there, in the same place and in front, nobody has moved the mouse, and the element under the point can
  still be read. If any of that fails it stops and reports which step it reached.
- **Screenshots go to ChatGPT.** They can show private content; the tool description says so.

### 5.5 Screen edge cases

| Case | Handling |
| --- | --- |
| Screen locked, or the sign-in / UAC screen showing | Refused with "unlock the laptop first"; input can't reach a locked desktop |
| Display asleep | Woken before acting |
| Several monitors, different scaling (DPI) | Per-monitor DPI aware; positions in the whole virtual screen, negative coordinates included |
| Clicks on a shrunk screenshot | Each screenshot has an id and its own scale; the server converts image pixels back to screen pixels. Old ids (15 min) are refused |
| Window moved, resized, closed or covered since the screenshot | Checked before every step; stops instead of clicking the wrong thing |
| Owner using the mouse at the same time | Detected (cursor not where it was left); stops |
| Pop-up menus and dialogs | Accepted as part of the window when they belong to it (owner chain or same program) |
| Swapped mouse buttons | Read from Windows; "click" is always the primary button |
| Stuck Ctrl/Shift/Alt after an error | Modifiers released before and after every plan, even after a crash |
| Emoji and other non-ASCII text | Typed as Unicode, not key codes |
| Bad key names (`ctrl+`, `++`) | Clear error; `plus` / `minus` name those keys |
| Window can't be brought to the front (focus-stealing rules) | Thread-input trick; if that fails, a clear error |
| App hangs while reading its elements | Call ends after 60 s; the desktop worker is replaced so the next call works |
| Two calls at once | One desktop worker; a second call waits up to 5 s, then gets "screen is busy" |
| Accessibility can't read a point | Stops ("not clicking blind") |
| Black screenshot (locked, protected video, display off) | Returned with a warning |
| Plan too big | Max 30 steps, 2,000 typed characters, 10 s per wait, 90 s per plan |

## 6. Edge cases handled

**Network**

| Case | Handling |
| --- | --- |
| Wi-Fi drops / ngrok dies | Supervisor restarts ngrok within 5 s (tested: back in 2 s); backs off to 60 s if it keeps failing |
| Server crashes | Supervisor restarts it. Jobs from before the crash keep running but are no longer listed; `stop.cmd` finds and ends them too |
| ngrok or proxies cutting long requests | Plain JSON replies (no long-lived streams); stateless requests, so a reconnect or restart loses nothing |
| ChatGPT gives up on slow calls | Commands stop at 60 s (max 600); long work goes to `start_job` |
| Laptop goes to sleep | Server asks Windows to stay awake while it runs (no setting changed). Closing the lid can still sleep it: set "When I close the lid: Do nothing" for plugged in |
| Port already in use | Clear message ("already running? run stop.cmd") instead of a crash |
| ngrok address unknown | `start.cmd` asks ngrok for the account's free fixed address and saves it |
| Public side broken | `start.cmd` checks `https://<address>/healthz` end to end and says where to look |
| ngrok free-plan warning page | Only shown to browsers; the health check sends the skip header |
| Request body too big | SDK limit 4 MB per request; bigger files go through `download_file` |
| DNS rebinding / other websites | Host and Origin checks (421/403) |
| Wrong secret | 404, nothing revealed |

**Commands**

| Case | Handling |
| --- | --- |
| Command waits for typing (`Read-Host`, `pause`) | No input and non-interactive mode: fails at once instead of hanging |
| Command never ends | Timeout ends the whole process tree (`taskkill /T`), not just PowerShell |
| Huge output | Trimmed to 20 KB, keeping the start and the end |
| Non-English text | UTF-8 in and out; `.ps1` files with non-ASCII get a BOM so PowerShell 5.1 reads them right |
| PowerShell XML error noise | Converted back to plain text |
| Error but exit code 0 | `had_errors` flag tells the AI something went wrong |
| Real exit codes | Native programs' exit codes are passed through |
| Quoting problems | Commands travel base64-encoded, never through command-line quoting |
| Long commands | Over 8,000 characters refused with a hint to save a `.ps1` and run it |
| Too many at once | Max 4 commands in parallel, max 5 background jobs |
| Checker itself fails | Command is refused (fail closed) |
| Working folder missing | Clear error |

**Files**

| Case | Handling |
| --- | --- |
| Binary files | `read_file` refuses with the size instead of dumping bytes |
| Big files | Read in parts with `offset` / `next_offset` |
| File locked by another program | Clear "open in another program" error |
| Overwrite by mistake | `mode='create'` is the default and refuses existing files; overwrite keeps a backup |
| Half-written file after a failure | Writes go to a temp file, then swap in; downloads go to `.part`, then rename |
| Huge folders in search | Skips `.git`, `node_modules`, `.venv` ...; stops after 20 s or N results |
| Hidden/system files | Hidden by default in `list_dir`, shown on request |
| Logs filling the disk | Audit log rotates at 20 MB; server log at 5 MB |

## 7. Known limits (honest)

- The delete check is a seatbelt, not a wall. It can't see inside compiled programs, or scripts that build
  file names and delete calls in ways no scanner follows. The real backstops: no admin rights, backups for
  overwrites, the audit log, and Windows' own File History / OneDrive if turned on.
- `Copy-Item` / `Move-Item` onto an existing file, `Set-Content` and `>` replace files without a backup
  (only `write_file` and `download_file` back up).
- Approval relies on the AI asking honestly (accepted for personal use).
- Anyone with the full address has the same power as ChatGPT. Keep it private; rotate with `new-secret`.
- ChatGPT plans: custom connectors need developer mode; some plans may limit connectors to read-only.
- Screen control needs the laptop unlocked and the display on. A locked laptop can still run commands but not
  click. Leaving it unlocked at home is the owner's trade-off.
- The screen delete check reads labels. An unlabelled icon that deletes (a bare bin picture with no
  accessibility name) can't be recognised; the approval step, which names each click, is the backstop.
- Screenshots and window text are sent to OpenAI as part of the chat.
- Apps like WhatsApp don't allow bulk or automated messaging in their terms; use it for one-off messages.

## 8. Compared with what exists

| | Our build | ShellOwl | ChatGPT Skydive | win-cli-mcp-server |
| --- | --- | --- | --- | --- |
| How | MCP + ngrok + PowerShell | MCP + SSH, hosted relay | Live screen video | MCP, local only |
| Cost | Free | Free for now | Pro usage limits | Free |
| Data | Stays with us | Hosted, metadata only | Screen streamed to OpenAI | Local |
| Command checks | Parser + text scan, approvals | Their rules | OpenAI's rules | Word block list (project deprecated) |
| GUI apps | Yes: approved plans, accessibility + screenshots | No | Yes | No |

## 9. Files

```
src/localmcp/
  server.py     MCP server, tools, approval gate, audit, HTTP app, keep-awake
  policy.py     the command safety check (parser + text scan)
  shell.py      runs PowerShell: timeout, tree kill, UTF-8, trimming
  files.py      list / read / search / write with backups
  jobs.py       background jobs
  transfer.py   download / upload
  sysinfo.py    system_info from Windows directly
  approvals.py  one-time approval ids
  audit.py      audit log
  config.py     settings (in %LOCALAPPDATA%\localmcp\config.toml, never in git)
  gui.py        screen control: windows, screenshots, accessibility, mouse and keyboard, plan checks
scripts/
  start.cmd / start.ps1          checks, starts everything, prints the ChatGPT address
  stop.cmd / stop.ps1            kill switch
  autostart.cmd / autostart.ps1  start at sign-in (-On / -Off)
  run.ps1                        supervisor (keeps server + ngrok alive)
tests/          151 tests: blocked / approval / allowed commands, bypass attempts, files, protocol, screen
```

## 10. Status and next steps

Done and tested on this laptop (Dec 19, 2026):
- 151 automated tests pass.
- Screen control on throwaway test windows: typed "Ravi 👋" and clicked a button; a Delete button was refused
  by element and by position; a moved window stopped the plan; `del` typed into a terminal (also split over two
  steps), Delete/Shift+Delete in Explorer and a command in Explorer's address bar were all refused; the test
  file survived.
- Through the real ngrok address: tools listed in 0.4 s, commands run, a delete was refused, an install
  asked for approval, a wrong secret got 404.
- Killed the server and ngrok on purpose: both came back within 2 s.
- `stop.cmd` took everything offline.

Next:
1. Owner: run `scripts\start.cmd`, add the printed address in ChatGPT (developer mode, "No authentication").
2. Owner: try it from the phone; report anything ChatGPT gets refused that it should be allowed to do.
3. Optional: `scripts\autostart.cmd -On`; set the lid to "Do nothing" when plugged in.
4. Owner: after updating, run `scripts\stop.cmd` then `scripts\start.cmd`, and refresh the app in ChatGPT so
   it sees the screen tools.
5. Later, if shared: replace the secret address with a real OAuth login page.
