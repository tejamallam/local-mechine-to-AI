# localmcp

Control this Windows laptop from ChatGPT on your phone. ChatGPT calls an MCP server on the laptop through an
ngrok tunnel, and the server runs PowerShell for it.

```
Phone (ChatGPT) --HTTPS--> https://<your-name>.ngrok-free.app/<secret>/mcp --> ngrok --> 127.0.0.1:8765 --> PowerShell
```

The full design, the safety rules and the edge cases are in [plane.md](plane.md).

## Set up (once)

You need [uv](https://docs.astral.sh/uv/) and [ngrok](https://ngrok.com/download) with your authtoken
(`ngrok config add-authtoken <token>`).

1. Double-click `scripts\start.cmd` (or run it in a normal, non-admin PowerShell window).
   The first run creates the config with a new secret, finds your free fixed ngrok address, starts
   everything, checks the public address end to end, and prints the address to paste into ChatGPT.
2. In ChatGPT: **Settings → Apps → Advanced settings → Developer mode** on, then **Create app**
   (the menu names can move; look for "Connectors" or "Apps"):
   - URL: the address `start.cmd` printed (it ends in `/mcp`)
   - Authentication: **No authentication**
3. Optional: `scripts\autostart.cmd -On` to start it whenever you sign in to Windows.

Keep the address private. Anyone who has it can run commands on the laptop. If it leaks, run
`uv run localmcp new-secret`, then `scripts\stop.cmd` and `scripts\start.cmd`, and paste the new address
into ChatGPT. The old one stops working.

## Every day

| What | How |
| --- | --- |
| Start | `scripts\start.cmd` |
| Stop everything now (kill switch) | `scripts\stop.cmd` |
| Show the ChatGPT address | `uv run localmcp url` |
| Test what the safety check says about a command | `uv run localmcp check "winget install git"` |
| See what ChatGPT did | `%LOCALAPPDATA%\localmcp\audit.log` |
| Old versions of overwritten files | `%LOCALAPPDATA%\localmcp\backups\` |

Stop it from the phone: in the ngrok dashboard (dashboard.ngrok.com → Agents) you can end the tunnel
session, which cuts ChatGPT off until the laptop restarts it. Removing the app in ChatGPT also works.

## Safety rules

- **Deletes: never.** There is no delete tool, and commands that delete are refused.
- **Installs, sending data off the laptop, system settings, mouse/keyboard plans: ask first.** ChatGPT shows you the exact
  command and runs it only after you say yes in the chat.
- **Everything else runs right away**, as your normal Windows user (never as admin).

## Screen control (apps without a command line)

ChatGPT can also see the screen and use the mouse and keyboard, for apps like WhatsApp:
`list_windows`, `screenshot`, `ui_elements` (reads a window's buttons and text), `focus_window`, and
`gui_actions` (one plan of clicks, typing and keys).

- Every `gui_actions` plan asks you first, in plain words ("click the 'Send' button; type 'Hi'").
- Deletes are refused on screen too: delete/remove/trash-style buttons, the Delete key in File Explorer, and
  delete commands typed into terminals or the Run box.
- It stops instead of guessing if the screen changes, the window moves, or you touch the mouse.
- The laptop must be unlocked with the display on. Screenshots are sent to ChatGPT.
- Turn it off with `gui_tools = false` in the config.

## Settings

`%LOCALAPPDATA%\localmcp\config.toml`:

| Setting | Default | Meaning |
| --- | --- | --- |
| `public_host` | found by `start.cmd` | your ngrok address |
| `port` | 8765 | local port (only 127.0.0.1) |
| `write_tools` | true | false = look-around tools only |
| `gui_tools` | true | false = no screen, mouse or keyboard tools |
| `command_timeout` | 60 | seconds before `run_command` is stopped |
| `max_output_bytes` | 20000 | biggest output sent back |
| `keep_awake` | true | stop Windows sleeping while running |

## Development

```
uv sync
uv run pytest
```
