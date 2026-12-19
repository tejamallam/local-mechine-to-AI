"""Command line: uv run localmcp <init|serve|url|check|config-get>."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .config import ConfigError, init_config, load_settings, new_secret, set_public_host


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(prog="localmcp", description="Let ChatGPT run PowerShell on this laptop.")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_init = sub.add_parser("init", help="create the config file with a new secret (does nothing if it exists)")
    p_init.add_argument("--public-host", default="", help="your fixed ngrok address, e.g. name.ngrok-free.app")
    sub.add_parser("serve", help="run the server on 127.0.0.1")
    sub.add_parser("url", help="print the address to paste into ChatGPT")
    p_check = sub.add_parser("check", help="show what the safety check says about a command, without running it")
    p_check.add_argument("command")
    p_get = sub.add_parser("config-get", help="print one setting (used by the scripts)")
    p_get.add_argument("key", choices=["port", "public_host", "home", "write_tools"])
    p_host = sub.add_parser("set-public-host", help="save your ngrok address in the config")
    p_host.add_argument("host")
    sub.add_parser("new-secret", help="make a new secret (if the address leaked); restart and update ChatGPT")
    args = parser.parse_args(argv)

    try:
        if args.cmd == "init":
            path, created = init_config(args.public_host)
            print(f"{'Created' if created else 'Already set up:'} {path}")
            return 0
        if args.cmd == "set-public-host":
            print(f"Saved public_host = {set_public_host(args.host)}")
            return 0
        if args.cmd == "new-secret":
            new_secret()
            print("New secret saved. Run scripts\\stop.cmd then scripts\\start.cmd, and paste the new address "
                  "into ChatGPT. The old address stops working.")
            return 0
        settings = load_settings()
        if args.cmd == "serve":
            from .server import PortInUse, serve
            try:
                serve(settings)
            except PortInUse as exc:
                print(str(exc), file=sys.stderr)
                return 3
        elif args.cmd == "url":
            if not settings.public_url:
                print(f"Set public_host in {settings.config_path} first (your ngrok address).", file=sys.stderr)
                return 1
            print(settings.public_url)
        elif args.cmd == "check":
            from .policy import analyze_command
            print(json.dumps(analyze_command(args.command, Path.cwd()).as_dict(), indent=2, ensure_ascii=False))
        elif args.cmd == "config-get":
            value = getattr(settings, args.key)
            print(str(value).lower() if isinstance(value, bool) else value)
    except ConfigError as exc:
        print(f"Config problem: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
