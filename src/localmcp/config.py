"""Settings, kept in a TOML file outside the repo (it holds the secret)."""

from __future__ import annotations

import os
import secrets
import tomllib
from dataclasses import dataclass, fields
from pathlib import Path

MIN_SECRET_LENGTH = 32


def home_dir() -> Path:
    """Where config, the audit log, backups and job logs live."""
    override = os.environ.get("LOCALMCP_HOME")
    if override:
        return Path(override)
    base = os.environ.get("LOCALAPPDATA") or str(Path.home())
    return Path(base) / "localmcp"


CONFIG_TEMPLATE = """\
# localmcp settings.
# Keep this file private: the secret is the only lock on the server.
# Anyone with the full address (which contains the secret) can run commands on this laptop.

secret = "{secret}"

# Your fixed ngrok address, for example "your-name.ngrok-free.app".
public_host = "{public_host}"

port = 8765

# false = only the look-around tools (system_info, list_dir, read_file, search_files).
write_tools = true

# Seconds before run_command is stopped. Use start_job for longer work.
command_timeout = 60

# Biggest command output sent back to ChatGPT, in bytes.
max_output_bytes = 20000

# Stop Windows from sleeping while the agent runs (closing the lid can still sleep it).
keep_awake = true

# Screen tools: list_windows, screenshot, ui_elements (look) and focus_window, gui_actions (act; every
# gui_actions plan needs your yes). Screenshots are sent to ChatGPT. false = no screen access at all.
gui_tools = true
"""


class ConfigError(RuntimeError):
    pass


@dataclass(frozen=True)
class Settings:
    home: Path
    secret: str
    public_host: str = ""
    host: str = "127.0.0.1"
    port: int = 8765
    write_tools: bool = True
    command_timeout: int = 60
    max_command_timeout: int = 600
    max_output_bytes: int = 20_000
    max_read_bytes: int = 100_000
    max_transfer_mb: int = 500
    max_jobs: int = 5
    approval_ttl_seconds: int = 600
    shell: str = "auto"
    keep_awake: bool = True
    gui_tools: bool = True

    @property
    def config_path(self) -> Path:
        return self.home / "config.toml"

    @property
    def audit_path(self) -> Path:
        return self.home / "audit.log"

    @property
    def backups_dir(self) -> Path:
        return self.home / "backups"

    @property
    def jobs_dir(self) -> Path:
        return self.home / "jobs"

    @property
    def mcp_path(self) -> str:
        return f"/{self.secret}/mcp"

    @property
    def public_url(self) -> str:
        if not self.public_host:
            return ""
        return f"https://{self.public_host}{self.mcp_path}"


def config_path(home: Path | None = None) -> Path:
    return (home or home_dir()) / "config.toml"


def init_config(public_host: str = "", home: Path | None = None) -> tuple[Path, bool]:
    """Create the config file with a fresh secret. Returns (path, created)."""
    path = config_path(home)
    if path.exists():
        return path, False
    path.parent.mkdir(parents=True, exist_ok=True)
    text = CONFIG_TEMPLATE.format(secret=secrets.token_urlsafe(32), public_host=_clean_host(public_host))
    path.write_text(text, encoding="utf-8")
    return path, True


def load_settings(home: Path | None = None) -> Settings:
    home = home or home_dir()
    path = config_path(home)
    if not path.exists():
        raise ConfigError(f"No config at {path}. Run: uv run localmcp init")
    with path.open("rb") as fh:
        raw = tomllib.load(fh)

    known = {f.name for f in fields(Settings)} - {"home"}
    unknown = sorted(set(raw) - known)
    if unknown:
        raise ConfigError(f"Unknown setting(s) in {path}: {', '.join(unknown)}")

    secret = str(raw.get("secret", ""))
    if len(secret) < MIN_SECRET_LENGTH or not all(c.isalnum() or c in "-_" for c in secret):
        raise ConfigError(
            f"'secret' in {path} must be at least {MIN_SECRET_LENGTH} URL-safe characters. "
            "Delete the line and the file, then run: uv run localmcp init"
        )
    raw["public_host"] = _clean_host(str(raw.get("public_host", "")))
    settings = Settings(home=home, **raw)
    if settings.host not in ("127.0.0.1", "localhost", "::1"):
        raise ConfigError("host must stay 127.0.0.1: ngrok is the only way in from outside.")
    return settings


def new_secret(home: Path | None = None) -> None:
    """Replace the secret (use if the address leaked). The old address stops working at the next restart."""
    path = config_path(home)
    if not path.exists():
        init_config(home=home)
        return
    secret = secrets.token_urlsafe(32)
    lines = path.read_text(encoding="utf-8").splitlines()
    lines = [f'secret = "{secret}"' if line.strip().startswith("secret") else line for line in lines]
    if not any(line.startswith("secret =") for line in lines):
        lines.insert(0, f'secret = "{secret}"')
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def set_public_host(public_host: str, home: Path | None = None) -> str:
    """Save the ngrok address into config.toml, keeping everything else as it is."""
    host = _clean_host(public_host)
    if not host or not all(c.isalnum() or c in ".-" for c in host) or "." not in host:
        raise ConfigError(f"{public_host!r} doesn't look like a host name such as your-name.ngrok-free.app")
    path = config_path(home)
    if not path.exists():
        init_config(host, home)
        return host
    lines = path.read_text(encoding="utf-8").splitlines()
    replaced = False
    for i, line in enumerate(lines):
        if line.strip().startswith("public_host"):
            lines[i] = f'public_host = "{host}"'
            replaced = True
    if not replaced:
        lines.append(f'public_host = "{host}"')
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return host


def _clean_host(value: str) -> str:
    value = value.strip().lower()
    for prefix in ("https://", "http://"):
        if value.startswith(prefix):
            value = value[len(prefix):]
    return value.split("/")[0]
