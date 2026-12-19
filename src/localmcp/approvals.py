"""Approvals asked in chat.

When an action needs the user's yes, the server parks it and returns an approval_id. ChatGPT shows
the user what will happen; if the user agrees, ChatGPT calls the same tool again with that id.

An id is bound to the exact action (tool + arguments), works once, and expires. So an id approved
for "winget install git" can't be reused for anything else, or replayed later.

Known limit (accepted for personal use): the AI itself could pass the id without asking. ChatGPT's
own confirm prompt for write tools is the second check.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import threading
import time
from dataclasses import dataclass

MAX_PENDING = 50


def action_key(tool: str, args: dict) -> str:
    payload = json.dumps([tool, args], sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


@dataclass
class Pending:
    key: str
    expires: float
    summary: str


class ApprovalStore:
    def __init__(self, ttl_seconds: int = 600) -> None:
        self._ttl = ttl_seconds
        self._items: dict[str, Pending] = {}
        self._lock = threading.Lock()

    def request(self, tool: str, args: dict, summary: str) -> str:
        key = action_key(tool, args)
        now = time.monotonic()
        with self._lock:
            self._prune(now)
            # Asking twice for the same action gives the same id instead of piling up.
            for approval_id, item in self._items.items():
                if item.key == key:
                    item.expires = now + self._ttl
                    return approval_id
            if len(self._items) >= MAX_PENDING:
                oldest = min(self._items, key=lambda k: self._items[k].expires)
                self._items.pop(oldest)
            approval_id = secrets.token_hex(4)
            self._items[approval_id] = Pending(key=key, expires=now + self._ttl, summary=summary)
            return approval_id

    def consume(self, approval_id: str | None, tool: str, args: dict) -> bool:
        """True once if approval_id was issued for exactly this action and has not expired."""
        if not approval_id:
            return False
        key = action_key(tool, args)
        now = time.monotonic()
        with self._lock:
            self._prune(now)
            item = self._items.get(approval_id.strip().lower())
            if item is None or not secrets.compare_digest(item.key, key):
                return False
            del self._items[approval_id.strip().lower()]
            return True

    def _prune(self, now: float) -> None:
        for approval_id in [k for k, v in self._items.items() if v.expires <= now]:
            del self._items[approval_id]
