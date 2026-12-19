"""Append-only audit log: one JSON line per tool call (time, tool, arguments, decision, result)."""

from __future__ import annotations

import json
import threading
from datetime import datetime, timezone
from pathlib import Path

MAX_FIELD_CHARS = 2_000
MAX_LOG_BYTES = 20_000_000


class AuditLog:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()
        path.parent.mkdir(parents=True, exist_ok=True)

    def write(self, tool: str, args: dict, **result) -> None:
        entry = {
            "time": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
            "tool": tool,
            "args": {k: _short(v) for k, v in args.items()},
            **{k: _short(v) for k, v in result.items()},
        }
        line = json.dumps(entry, ensure_ascii=False, default=str) + "\n"
        with self._lock:
            self._rotate()
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(line)

    def _rotate(self) -> None:
        """Keep one previous file (audit.log.1) so the log can't fill the disk. Old entries are moved, not lost
        until the next rotation."""
        try:
            if self.path.stat().st_size < MAX_LOG_BYTES:
                return
        except FileNotFoundError:
            return
        self.path.replace(self.path.with_name(self.path.name + ".1"))


def _short(value):
    if isinstance(value, str) and len(value) > MAX_FIELD_CHARS:
        return value[:MAX_FIELD_CHARS] + f"... [{len(value):,} chars]"
    if isinstance(value, (list, tuple)):
        return [_short(v) for v in value][:50]
    if isinstance(value, dict):
        return {k: _short(v) for k, v in list(value.items())[:50]}
    return value
