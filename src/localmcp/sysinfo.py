"""system_info: read straight from Windows (no PowerShell), so it is fast and works even when PowerShell is slow."""

from __future__ import annotations

import ctypes
import getpass
import os
import platform
import shutil
import socket
import string
from ctypes import wintypes
from datetime import datetime, timedelta


class _MemoryStatus(ctypes.Structure):
    _fields_ = [
        ("dwLength", wintypes.DWORD), ("dwMemoryLoad", wintypes.DWORD),
        ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
        ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
        ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
        ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
    ]


class _PowerStatus(ctypes.Structure):
    _fields_ = [
        ("ACLineStatus", ctypes.c_ubyte), ("BatteryFlag", ctypes.c_ubyte),
        ("BatteryLifePercent", ctypes.c_ubyte), ("SystemStatusFlag", ctypes.c_ubyte),
        ("BatteryLifeTime", wintypes.DWORD), ("BatteryFullLifeTime", wintypes.DWORD),
    ]


def _gb(n: int) -> float:
    return round(n / 1024**3, 1)


def _memory() -> dict:
    status = _MemoryStatus()
    status.dwLength = ctypes.sizeof(_MemoryStatus)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
        return {}
    return {"total_gb": _gb(status.ullTotalPhys), "free_gb": _gb(status.ullAvailPhys),
            "used_percent": status.dwMemoryLoad}


def _battery() -> dict:
    status = _PowerStatus()
    if not ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(status)):
        return {}
    if status.BatteryFlag == 128:
        return {"present": False, "plugged_in": status.ACLineStatus == 1}
    return {
        "present": True,
        "percent": None if status.BatteryLifePercent == 255 else status.BatteryLifePercent,
        "plugged_in": {0: False, 1: True}.get(status.ACLineStatus),
        "charging": bool(status.BatteryFlag & 8),
        "minutes_left": None if status.BatteryLifeTime == 0xFFFFFFFF else status.BatteryLifeTime // 60,
    }


def _disks() -> list[dict]:
    mask = ctypes.windll.kernel32.GetLogicalDrives()
    disks = []
    for i, letter in enumerate(string.ascii_uppercase):
        if not mask & (1 << i):
            continue
        root = f"{letter}:\\"
        kind = ctypes.windll.kernel32.GetDriveTypeW(root)
        if kind not in (2, 3):  # 2 = removable, 3 = fixed; skip network, CD and RAM drives (they can hang)
            continue
        try:
            usage = shutil.disk_usage(root)
        except OSError:
            continue
        disks.append({"drive": root, "total_gb": _gb(usage.total), "free_gb": _gb(usage.free),
                      "used_percent": round(usage.used * 100 / usage.total, 1) if usage.total else None,
                      "removable": kind == 2})
    return disks


def _is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except OSError:
        return False


def system_info() -> dict:
    tick = ctypes.windll.kernel32.GetTickCount64
    tick.restype = ctypes.c_ulonglong  # the default (int) would wrap after 24 days
    uptime = timedelta(milliseconds=tick())
    now = datetime.now().astimezone()
    return {
        "computer": socket.gethostname(),
        "user": getpass.getuser(),
        "windows": f"{platform.system()} {platform.release()} (build {platform.version()})",
        "running_as_admin": _is_admin(),
        "local_time": now.isoformat(timespec="seconds"),
        "time_zone": now.tzname(),
        "uptime": str(uptime - timedelta(microseconds=uptime.microseconds)),
        "cpu_cores": os.cpu_count(),
        "memory": _memory(),
        "battery": _battery(),
        "disks": _disks(),
        "home_folder": os.path.expanduser("~"),
    }
