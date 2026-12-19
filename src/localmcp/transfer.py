"""Move files between the laptop and the internet.

download_file: link -> laptop. Streams to a .part file, then renames, so a dropped connection never
               leaves a half file under the real name. An existing file is backed up before it is replaced.
upload_file:   laptop -> link. Always needs the user's approval (it sends data off the laptop).
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
from urllib.parse import urlparse

import httpx

from .files import ToolError, backup

CHUNK = 1024 * 256
TIMEOUT = httpx.Timeout(connect=15.0, read=60.0, write=60.0, pool=15.0)
USER_AGENT = "localmcp/0.1"


def _check_url(url: str) -> str:
    url = (url or "").strip()
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ToolError("only http:// and https:// links are supported")
    return url


def download_file(url: str, dest: Path, overwrite: bool, backups_dir: Path, max_bytes: int) -> dict:
    url = _check_url(url)
    if dest.exists() and dest.is_dir():
        raise ToolError(f"{dest} is a folder; give a full file path")
    if dest.exists() and not overwrite:
        raise ToolError(f"{dest} already exists. Pass overwrite=true to replace it (a backup is kept).")
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    digest = hashlib.sha256()
    size = 0
    try:
        with httpx.stream("GET", url, follow_redirects=True, timeout=TIMEOUT,
                          headers={"User-Agent": USER_AGENT}) as resp:
            if resp.status_code >= 400:
                raise ToolError(f"the server answered {resp.status_code} {resp.reason_phrase}")
            declared = resp.headers.get("content-length")
            if declared and declared.isdigit() and int(declared) > max_bytes:
                raise ToolError(f"file is {int(declared):,} bytes; the limit is {max_bytes:,}")
            with part.open("wb") as fh:
                for chunk in resp.iter_bytes(CHUNK):
                    size += len(chunk)
                    if size > max_bytes:
                        raise ToolError(f"download passed the {max_bytes:,}-byte limit and was stopped")
                    digest.update(chunk)
                    fh.write(chunk)
            content_type = resp.headers.get("content-type", "")
            final_url = str(resp.url)
    except httpx.HTTPError as exc:
        _discard(part)
        raise ToolError(f"download failed: {type(exc).__name__}: {exc}") from exc
    except BaseException:
        _discard(part)
        raise

    saved = backup(dest, backups_dir) if dest.exists() else None
    os.replace(part, dest)
    return {"path": str(dest), "bytes": size, "sha256": digest.hexdigest(), "content_type": content_type,
            "final_url": final_url, "backup": str(saved) if saved else None}


def _discard(part: Path) -> None:
    """Remove our own unfinished .part file (never a user file)."""
    try:
        part.unlink(missing_ok=True)
    except OSError:
        pass


def upload_file(path: Path, url: str, method: str, form_field: str | None, max_bytes: int) -> dict:
    url = _check_url(url)
    method = (method or "PUT").upper()
    if method not in ("PUT", "POST"):
        raise ToolError("method must be PUT or POST")
    if not path.is_file():
        raise ToolError(f"not a file: {path}")
    size = path.stat().st_size
    if size > max_bytes:
        raise ToolError(f"file is {size:,} bytes; the limit is {max_bytes:,}")
    try:
        with path.open("rb") as fh:
            if form_field:
                resp = httpx.request(method, url, files={form_field: (path.name, fh)}, timeout=TIMEOUT,
                                     headers={"User-Agent": USER_AGENT}, follow_redirects=False)
            else:
                chunks = iter(lambda: fh.read(CHUNK), b"")
                resp = httpx.request(method, url, content=chunks, timeout=TIMEOUT, follow_redirects=False,
                                     headers={"User-Agent": USER_AGENT, "Content-Length": str(size)})
    except httpx.HTTPError as exc:
        raise ToolError(f"upload failed: {type(exc).__name__}: {exc}") from exc
    return {"path": str(path), "bytes": size, "url": url, "status": resp.status_code,
            "response": resp.text[:2000]}
