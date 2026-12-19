"""File tools: list, read, search, write. No delete tool exists, on purpose.

Every overwrite or append first copies the old file into the backups folder, so writing can't lose data.
"""

from __future__ import annotations

import fnmatch
import os
import shutil
import stat
import time
from datetime import datetime
from pathlib import Path

SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", "$recycle.bin",
             "system volume information", ".cache", ".tox", ".mypy_cache", ".pytest_cache"}
SEARCH_SECONDS = 20
SEARCH_MAX_FILE_BYTES = 5_000_000
MAX_LIST = 500


class ToolError(Exception):
    """A problem to report back to ChatGPT as a plain message."""


def resolve(path: str, base: Path | None = None) -> Path:
    if not path or not path.strip():
        raise ToolError("path is empty")
    raw = os.path.expandvars(os.path.expanduser(path.strip().strip('"').strip("'")))
    p = Path(raw)
    if not p.is_absolute():
        p = (base or Path.home()) / p
    try:
        return p.resolve(strict=False)
    except OSError as exc:
        raise ToolError(f"bad path {path!r}: {exc}") from exc


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts).astimezone().isoformat(timespec="seconds")


def _is_hidden(entry: os.DirEntry) -> bool:
    if entry.name.startswith("."):
        return True
    try:
        attrs = entry.stat(follow_symlinks=False).st_file_attributes
        return bool(attrs & (stat.FILE_ATTRIBUTE_HIDDEN | stat.FILE_ATTRIBUTE_SYSTEM))
    except (OSError, AttributeError):
        return False


def list_dir(path: str, show_hidden: bool = False, limit: int = 200) -> dict:
    folder = resolve(path)
    if not folder.exists():
        raise ToolError(f"not found: {folder}")
    if not folder.is_dir():
        raise ToolError(f"not a folder: {folder}")
    limit = max(1, min(limit, MAX_LIST))
    entries, skipped_hidden, errors = [], 0, 0
    try:
        with os.scandir(folder) as it:
            for entry in it:
                if not show_hidden and _is_hidden(entry):
                    skipped_hidden += 1
                    continue
                try:
                    st = entry.stat(follow_symlinks=False)
                    is_dir = entry.is_dir(follow_symlinks=False)
                    entries.append({
                        "name": entry.name,
                        "type": "link" if entry.is_symlink() else ("folder" if is_dir else "file"),
                        "size": None if is_dir else st.st_size,
                        "modified": _iso(st.st_mtime),
                    })
                except OSError:
                    errors += 1
    except PermissionError as exc:
        raise ToolError(f"no permission to open {folder}") from exc
    entries.sort(key=lambda e: (e["type"] != "folder", e["name"].lower()))
    total = len(entries)
    return {
        "folder": str(folder),
        "count": total,
        "shown": min(total, limit),
        "entries": entries[:limit],
        "hidden_skipped": skipped_hidden,
        "unreadable": errors,
        "note": f"Only the first {limit} entries are shown." if total > limit else "",
    }


def _decode(data: bytes) -> tuple[str, str]:
    if data.startswith(b"\xef\xbb\xbf"):
        return data[3:].decode("utf-8", errors="replace"), "utf-8-sig"
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return data.decode("utf-16", errors="replace"), "utf-16"
    try:
        return data.decode("utf-8"), "utf-8"
    except UnicodeDecodeError as exc:
        # A cut in the middle of a multi-byte character at the end of a chunk is still UTF-8.
        if exc.start >= len(data) - 3:
            return data[: exc.start].decode("utf-8"), "utf-8"
        return data.decode("cp1252", errors="replace"), "cp1252"


def _looks_binary(sample: bytes) -> bool:
    if sample[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return False
    return b"\x00" in sample


def read_file(path: str, offset: int = 0, max_bytes: int = 50_000, limit_cap: int = 100_000) -> dict:
    p = resolve(path)
    if not p.exists():
        raise ToolError(f"not found: {p}")
    if p.is_dir():
        raise ToolError(f"{p} is a folder; use list_dir")
    max_bytes = max(1, min(max_bytes, limit_cap))
    offset = max(0, offset)
    try:
        size = p.stat().st_size
        with p.open("rb") as fh:
            sample = fh.read(8192)
            if _looks_binary(sample):
                raise ToolError(f"{p} looks like a binary file ({size:,} bytes), not text")
            fh.seek(offset)
            data = fh.read(max_bytes)
    except PermissionError as exc:
        raise ToolError(f"no permission to read {p} (it may be open in another program)") from exc
    text, encoding = _decode(data)
    end = offset + len(data)
    return {
        "path": str(p),
        "size": size,
        "encoding": encoding,
        "offset": offset,
        "content": text,
        "next_offset": end if end < size else None,
        "note": f"More to read: call again with offset={end}." if end < size else "",
    }


def search_files(folder: str, name_pattern: str = "*", contains: str | None = None, max_results: int = 50,
                 include_hidden: bool = False) -> dict:
    root = resolve(folder)
    if not root.is_dir():
        raise ToolError(f"not a folder: {root}")
    max_results = max(1, min(max_results, 500))
    pattern = name_pattern.strip() or "*"
    needle = contains.lower() if contains else None
    deadline = time.monotonic() + SEARCH_SECONDS
    results, scanned, stopped = [], 0, ""

    for dirpath, dirnames, filenames in os.walk(root, onerror=lambda e: None):
        dirnames[:] = [d for d in dirnames if d.lower() not in SKIP_DIRS and (include_hidden or not d.startswith("."))]
        for fname in filenames:
            if time.monotonic() > deadline:
                stopped = f"Stopped after {SEARCH_SECONDS}s; search a smaller folder for complete results."
                break
            if not fnmatch.fnmatch(fname.lower(), pattern.lower()):
                continue
            full = Path(dirpath) / fname
            scanned += 1
            if needle is None:
                results.append({"path": str(full)})
            else:
                hit = _find_in_file(full, needle)
                if hit:
                    results.append({"path": str(full), **hit})
            if len(results) >= max_results:
                stopped = f"Stopped at {max_results} results."
                break
        if stopped:
            break
    return {"folder": str(root), "pattern": pattern, "contains": contains, "matches": results,
            "files_checked": scanned, "note": stopped}


def _find_in_file(path: Path, needle: str) -> dict | None:
    try:
        if path.stat().st_size > SEARCH_MAX_FILE_BYTES:
            return None
        with path.open("rb") as fh:
            data = fh.read()
    except OSError:
        return None
    if _looks_binary(data[:8192]):
        return None
    text, _ = _decode(data)
    for number, line in enumerate(text.splitlines(), start=1):
        if needle in line.lower():
            snippet = line.strip()
            return {"line": number, "text": snippet[:200]}
    return None


def backup(path: Path, backups_dir: Path) -> Path:
    """Copy a file into backups/<timestamp>/<drive>/<original path> and return the copy's path."""
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    drive = path.drive.replace(":", "") or "root"
    relative = Path(*path.parts[1:]) if path.is_absolute() else path
    target = backups_dir / stamp / drive / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(path, target)
    return target


def write_file(path: str, content: str, mode: str, backups_dir: Path, protected: list[Path],
               create_folders: bool = True) -> dict:
    p = resolve(path)
    if mode not in ("create", "overwrite", "append"):
        raise ToolError("mode must be 'create', 'overwrite' or 'append'")
    for guard in protected:
        if p == guard or guard in p.parents:
            raise ToolError(f"{p} belongs to this agent's own settings and logs; it can't be changed from chat")
    if p.exists() and p.is_dir():
        raise ToolError(f"{p} is a folder")
    exists = p.exists()
    if exists and mode == "create":
        raise ToolError(f"{p} already exists. Use mode='overwrite' (a backup is kept) or mode='append'.")
    if not p.parent.exists():
        if not create_folders:
            raise ToolError(f"folder does not exist: {p.parent}")
        p.parent.mkdir(parents=True, exist_ok=True)

    saved = None
    try:
        if exists:
            saved = backup(p, backups_dir)
        data = content.encode("utf-8")
        # Windows PowerShell 5.1 reads a .ps1 without a BOM as ANSI, which garbles non-English text.
        if p.suffix.lower() in (".ps1", ".psm1", ".psd1") and not content.isascii() and mode != "append":
            data = b"\xef\xbb\xbf" + data
        if mode == "append":
            with p.open("ab") as fh:
                fh.write(data)
        else:
            # Write to a temporary file next to it, then swap, so a failure never leaves half a file.
            tmp = p.with_name(f".{p.name}.localmcp-tmp")
            with tmp.open("wb") as fh:
                fh.write(data)
            os.replace(tmp, p)
    except PermissionError as exc:
        raise ToolError(f"no permission to write {p} (it may be read-only or open in another program)") from exc
    return {"path": str(p), "bytes_written": len(content.encode("utf-8")), "mode": mode,
            "backup": str(saved) if saved else None}
