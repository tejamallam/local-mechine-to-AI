"""Desktop control: windows, screenshots, UI elements (Windows UI Automation), mouse and keyboard.

Design notes
- Coordinates. Clicks are given in the pixels of a screenshot the AI has seen (screenshot_id + x, y), or as
  an element id from ui_elements. The server maps them to real screen pixels, so screen scaling (DPI),
  several monitors and shrunk screenshots never make a click land in the wrong place.
- Never click blind. Before each click the element under the point is looked up. The click is refused if
  the window moved since the screenshot, if the element is gone, or if it is a delete-type control.
- No deletes by keyboard either: Delete / Shift+Delete / Ctrl+D in File Explorer are refused, and text typed
  into a terminal, the Run box or Explorer's address bar goes through the same check as run_command.
- One worker thread does all desktop work (one mouse, one keyboard; COM needs its own thread). If a hung app
  makes it stall, the worker is replaced so the server keeps answering.
- Modifier keys are always released, even when a step fails, so Ctrl or Alt never stays "held down".
"""

from __future__ import annotations

import concurrent.futures
import ctypes
import io
import re
import secrets
import threading
import time
from ctypes import wintypes
from dataclasses import dataclass, field

from .files import ToolError

# --- Win32 plumbing --------------------------------------------------------------------------------

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
dwmapi = ctypes.WinDLL("dwmapi")

HWND = wintypes.HWND
ULONG_PTR = ctypes.c_size_t


def _sig(fn, restype, *argtypes):
    fn.restype = restype
    fn.argtypes = argtypes
    return fn


EnumWindowsProc = ctypes.WINFUNCTYPE(wintypes.BOOL, HWND, wintypes.LPARAM)
_sig(user32.EnumWindows, wintypes.BOOL, EnumWindowsProc, wintypes.LPARAM)
_sig(user32.IsWindowVisible, wintypes.BOOL, HWND)
_sig(user32.IsWindow, wintypes.BOOL, HWND)
_sig(user32.IsIconic, wintypes.BOOL, HWND)
_sig(user32.IsZoomed, wintypes.BOOL, HWND)
_sig(user32.GetWindowTextLengthW, ctypes.c_int, HWND)
_sig(user32.GetWindowTextW, ctypes.c_int, HWND, wintypes.LPWSTR, ctypes.c_int)
_sig(user32.GetClassNameW, ctypes.c_int, HWND, wintypes.LPWSTR, ctypes.c_int)
_sig(user32.GetWindowThreadProcessId, wintypes.DWORD, HWND, ctypes.POINTER(wintypes.DWORD))
_sig(user32.GetWindowRect, wintypes.BOOL, HWND, ctypes.POINTER(wintypes.RECT))
_sig(user32.GetForegroundWindow, HWND)
_sig(user32.SetForegroundWindow, wintypes.BOOL, HWND)
_sig(user32.BringWindowToTop, wintypes.BOOL, HWND)
_sig(user32.ShowWindow, wintypes.BOOL, HWND, ctypes.c_int)
_sig(user32.GetWindow, HWND, HWND, wintypes.UINT)
_sig(user32.GetWindowLongW, wintypes.LONG, HWND, ctypes.c_int)
_sig(user32.GetAncestor, HWND, HWND, wintypes.UINT)
_sig(user32.WindowFromPoint, HWND, wintypes.POINT)
_sig(user32.AttachThreadInput, wintypes.BOOL, wintypes.DWORD, wintypes.DWORD, wintypes.BOOL)
_sig(user32.AllowSetForegroundWindow, wintypes.BOOL, wintypes.DWORD)
_sig(user32.SetCursorPos, wintypes.BOOL, ctypes.c_int, ctypes.c_int)
_sig(user32.GetCursorPos, wintypes.BOOL, ctypes.POINTER(wintypes.POINT))
_sig(user32.GetSystemMetrics, ctypes.c_int, ctypes.c_int)
_sig(user32.GetDoubleClickTime, wintypes.UINT)
_sig(user32.MapVirtualKeyW, wintypes.UINT, wintypes.UINT, wintypes.UINT)
_sig(user32.VkKeyScanW, ctypes.c_short, wintypes.WCHAR)
_sig(user32.OpenInputDesktop, wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
_sig(user32.CloseDesktop, wintypes.BOOL, wintypes.HANDLE)
_sig(user32.GetUserObjectInformationW, wintypes.BOOL, wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
     wintypes.DWORD, ctypes.POINTER(wintypes.DWORD))
_sig(kernel32.GetCurrentThreadId, wintypes.DWORD)
_sig(kernel32.GetCurrentProcessId, wintypes.DWORD)
_sig(kernel32.OpenProcess, wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
_sig(kernel32.CloseHandle, wintypes.BOOL, wintypes.HANDLE)
_sig(kernel32.QueryFullProcessImageNameW, wintypes.BOOL, wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
     ctypes.POINTER(wintypes.DWORD))
_sig(kernel32.ProcessIdToSessionId, wintypes.BOOL, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD))
_sig(kernel32.SetThreadExecutionState, wintypes.DWORD, wintypes.DWORD)
_sig(advapi32.OpenProcessToken, wintypes.BOOL, wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE))
_sig(advapi32.GetTokenInformation, wintypes.BOOL, wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
     ctypes.POINTER(wintypes.DWORD))
_sig(dwmapi.DwmGetWindowAttribute, ctypes.c_long, HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD)


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG), ("mouseData", wintypes.DWORD),
                ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD), ("dwExtraInfo", ULONG_PTR)]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ULONG_PTR)]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [("uMsg", wintypes.DWORD), ("wParamL", wintypes.WORD), ("wParamH", wintypes.WORD)]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]


class INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUTUNION)]


_sig(user32.SendInput, wintypes.UINT, wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int)

INPUT_MOUSE, INPUT_KEYBOARD = 0, 1
MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP = 0x0002, 0x0004
MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP = 0x0008, 0x0010
MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP = 0x0020, 0x0040
MOUSEEVENTF_WHEEL = 0x0800
KEYEVENTF_EXTENDEDKEY, KEYEVENTF_KEYUP, KEYEVENTF_UNICODE = 0x0001, 0x0002, 0x0004
SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN, SM_CXVIRTUALSCREEN, SM_CYVIRTUALSCREEN = 76, 77, 78, 79
SM_SWAPBUTTON = 23
SW_RESTORE = 9
GW_OWNER = 4
GA_ROOT = 2
GWL_EXSTYLE = -20
WS_EX_TOOLWINDOW = 0x00000080
DWMWA_EXTENDED_FRAME_BOUNDS, DWMWA_CLOAKED = 9, 14
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
TOKEN_QUERY = 0x0008
TOKEN_ELEVATION = 20
UOI_NAME = 2
DESKTOP_SWITCHDESKTOP = 0x0100
ES_DISPLAY_REQUIRED, ES_SYSTEM_REQUIRED = 0x00000002, 0x00000001


def _set_dpi_awareness() -> None:
    """Work in real screen pixels everywhere. Must happen before any window work in this process."""
    try:
        if user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):  # per-monitor aware v2
            return
    except AttributeError:
        pass
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except (AttributeError, OSError):
        user32.SetProcessDPIAware()


_set_dpi_awareness()

# --- limits and rules ------------------------------------------------------------------------------

MAX_STEPS = 30
MAX_TYPE_CHARS = 2_000
MAX_WAIT_MS = 10_000
PLAN_SECONDS = 90
SNAPSHOT_TTL = 15 * 60
KEEP_SNAPSHOTS = 30
CALL_TIMEOUT = 60

# Controls that delete. Clicking them is refused, like delete commands.
DELETE_LABEL = re.compile(
    r"\b(delete|remove|trash|recycle|erase|clear|uninstall|discard|wipe|format|destroy|purge|empty)\b", re.I)
# Programs where typed text becomes a command.
COMMAND_SURFACES = {
    "cmd.exe", "powershell.exe", "pwsh.exe", "windowsterminal.exe", "wt.exe", "conhost.exe", "openconsole.exe",
    "bash.exe", "wsl.exe", "wslhost.exe", "mintty.exe", "explorer.exe", "taskmgr.exe", "code.exe", "cursor.exe",
    "powershell_ise.exe", "python.exe", "pythonw.exe", "node.exe", "git-bash.exe", "alacritty.exe",
    "wezterm-gui.exe", "tabby.exe", "putty.exe", "mobaxterm.exe",
}
FILE_MANAGERS = {"explorer.exe"}

CONTROL_TYPES = {
    50000: "Button", 50001: "Calendar", 50002: "CheckBox", 50003: "ComboBox", 50004: "Edit", 50005: "Hyperlink",
    50006: "Image", 50007: "ListItem", 50008: "List", 50009: "Menu", 50010: "MenuBar", 50011: "MenuItem",
    50012: "ProgressBar", 50013: "RadioButton", 50014: "ScrollBar", 50015: "Slider", 50016: "Spinner",
    50017: "StatusBar", 50018: "Tab", 50019: "TabItem", 50020: "Text", 50021: "ToolBar", 50022: "ToolTip",
    50023: "Tree", 50024: "TreeItem", 50025: "Custom", 50026: "Group", 50027: "Thumb", 50028: "DataGrid",
    50029: "DataItem", 50030: "Document", 50031: "SplitButton", 50032: "Window", 50033: "Pane", 50034: "Header",
    50035: "HeaderItem", 50036: "Table", 50037: "TitleBar", 50038: "Separator", 50039: "SemanticZoom",
    50040: "AppBar",
}
CLICKABLE = {"Button", "CheckBox", "ComboBox", "Edit", "Hyperlink", "ListItem", "MenuItem", "RadioButton",
             "TabItem", "TreeItem", "SplitButton", "DataItem", "Document", "HeaderItem"}
SKIP_TYPES = {"ScrollBar", "Thumb", "Separator", "ToolTip", "TitleBar"}

VK = {
    "enter": 0x0D, "return": 0x0D, "tab": 0x09, "esc": 0x1B, "escape": 0x1B, "backspace": 0x08,
    "delete": 0x2E, "del": 0x2E, "insert": 0x2D, "home": 0x24, "end": 0x23, "pageup": 0x21, "pagedown": 0x22,
    "up": 0x26, "down": 0x28, "left": 0x25, "right": 0x27, "space": 0x20, "capslock": 0x14,
    "printscreen": 0x2C, "apps": 0x5D, "menu": 0x5D, "volumeup": 0xAF, "volumedown": 0xAE, "mute": 0xAD,
    "playpause": 0xB3, "nexttrack": 0xB0, "prevtrack": 0xB1,
}
MODIFIERS = {"ctrl": 0x11, "control": 0x11, "alt": 0x12, "shift": 0x10, "win": 0x5B, "windows": 0x5B}
EXTENDED = {0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E, 0x5B, 0x5D}
for _n in range(1, 25):
    VK[f"f{_n}"] = 0x6F + _n


# --- small helpers --------------------------------------------------------------------------------

def _text(fn, hwnd) -> str:
    n = 512
    buf = ctypes.create_unicode_buffer(n)
    fn(hwnd, buf, n)
    return buf.value


def _title(hwnd) -> str:
    length = user32.GetWindowTextLengthW(hwnd)
    if length <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(length + 1)
    user32.GetWindowTextW(hwnd, buf, length + 1)
    return buf.value


def _pid(hwnd) -> int:
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return pid.value


def _process_name(pid: int) -> str:
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ""
    try:
        size = wintypes.DWORD(1024)
        buf = ctypes.create_unicode_buffer(size.value)
        if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return buf.value.rsplit("\\", 1)[-1].lower()
        return ""
    finally:
        kernel32.CloseHandle(handle)


def _is_elevated(pid: int) -> bool | None:
    """True if the process runs as admin. Windows blocks our clicks and keys there (UIPI)."""
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return None
    try:
        token = wintypes.HANDLE()
        if not advapi32.OpenProcessToken(handle, TOKEN_QUERY, ctypes.byref(token)):
            return True  # access denied to a token: in practice an elevated process
        try:
            elevation = wintypes.DWORD()
            size = wintypes.DWORD()
            if advapi32.GetTokenInformation(token, TOKEN_ELEVATION, ctypes.byref(elevation),
                                            ctypes.sizeof(elevation), ctypes.byref(size)):
                return bool(elevation.value)
            return None
        finally:
            kernel32.CloseHandle(token)
    finally:
        kernel32.CloseHandle(handle)


def _rect(hwnd) -> tuple[int, int, int, int]:
    """Visible window bounds (left, top, right, bottom), without the invisible resize border."""
    r = wintypes.RECT()
    if dwmapi.DwmGetWindowAttribute(hwnd, DWMWA_EXTENDED_FRAME_BOUNDS, ctypes.byref(r), ctypes.sizeof(r)) != 0:
        user32.GetWindowRect(hwnd, ctypes.byref(r))
    return r.left, r.top, r.right, r.bottom


def _cloaked(hwnd) -> bool:
    value = wintypes.DWORD()
    if dwmapi.DwmGetWindowAttribute(hwnd, DWMWA_CLOAKED, ctypes.byref(value), ctypes.sizeof(value)) != 0:
        return False
    return value.value != 0


def virtual_screen() -> tuple[int, int, int, int]:
    """All monitors together: left, top, width, height (left/top can be negative)."""
    return (user32.GetSystemMetrics(SM_XVIRTUALSCREEN), user32.GetSystemMetrics(SM_YVIRTUALSCREEN),
            user32.GetSystemMetrics(SM_CXVIRTUALSCREEN), user32.GetSystemMetrics(SM_CYVIRTUALSCREEN))


def desktop_state() -> str | None:
    """None when the desktop can be used; otherwise a plain explanation."""
    session = wintypes.DWORD()
    if kernel32.ProcessIdToSessionId(kernel32.GetCurrentProcessId(), ctypes.byref(session)) and session.value == 0:
        return "the agent runs as a background service, which has no desktop. Start it with scripts\\start.cmd."
    desk = user32.OpenInputDesktop(0, False, DESKTOP_SWITCHDESKTOP)
    if not desk:
        return ("the laptop's screen is locked (or a sign-in or admin prompt is showing), so the desktop can't be "
                "seen or used. Someone has to unlock it at the laptop.")
    try:
        buf = ctypes.create_unicode_buffer(64)
        needed = wintypes.DWORD()
        user32.GetUserObjectInformationW(desk, UOI_NAME, buf, ctypes.sizeof(buf), ctypes.byref(needed))
        if buf.value.lower() != "default":
            return f"the secure desktop ('{buf.value}') is showing: the screen is locked or an admin prompt is open."
    finally:
        user32.CloseDesktop(desk)
    return None


def _require_desktop() -> None:
    problem = desktop_state()
    if problem:
        raise ToolError(f"Can't use the screen: {problem}")
    kernel32.SetThreadExecutionState(ES_DISPLAY_REQUIRED | ES_SYSTEM_REQUIRED)  # wake the display


# --- windows ---------------------------------------------------------------------------------------

@dataclass
class WindowInfo:
    hwnd: int
    title: str
    process: str
    pid: int
    rect: tuple[int, int, int, int]
    minimized: bool
    maximized: bool
    foreground: bool

    def as_dict(self) -> dict:
        left, top, right, bottom = self.rect
        return {"window": f"0x{self.hwnd:x}", "title": self.title, "process": self.process,
                "minimized": self.minimized, "maximized": self.maximized, "active": self.foreground,
                "x": left, "y": top, "width": right - left, "height": bottom - top}


def list_windows() -> list[WindowInfo]:
    """Visible top-level app windows, front to back."""
    handles: list[int] = []

    def collect(hwnd, _):
        if not user32.IsWindowVisible(hwnd) or _cloaked(hwnd):
            return True
        if user32.GetWindowLongW(hwnd, GWL_EXSTYLE) & WS_EX_TOOLWINDOW:
            return True
        if user32.GetWindow(hwnd, GW_OWNER) and not _title(hwnd):
            return True
        if not _title(hwnd):
            return True
        handles.append(hwnd)
        return True

    callback = EnumWindowsProc(collect)
    user32.EnumWindows(callback, 0)
    foreground = user32.GetForegroundWindow()
    result = []
    for hwnd in handles:
        pid = _pid(hwnd)
        result.append(WindowInfo(hwnd=int(hwnd), title=_title(hwnd), process=_process_name(pid), pid=pid,
                                 rect=_rect(hwnd), minimized=bool(user32.IsIconic(hwnd)),
                                 maximized=bool(user32.IsZoomed(hwnd)), foreground=hwnd == foreground))
    return result


def _info(hwnd: int) -> WindowInfo:
    pid = _pid(hwnd)
    return WindowInfo(hwnd=int(hwnd), title=_title(hwnd), process=_process_name(pid), pid=pid, rect=_rect(hwnd),
                      minimized=bool(user32.IsIconic(hwnd)), maximized=bool(user32.IsZoomed(hwnd)),
                      foreground=user32.GetForegroundWindow() == hwnd)


def find_window(spec: str) -> WindowInfo:
    """A window by handle ('0x1a2b'), exact title, part of the title, or process name ('whatsapp')."""
    spec = (spec or "").strip()
    if not spec:
        raise ToolError("window is empty")
    if re.fullmatch(r"0x[0-9a-fA-F]+|\d+", spec):
        hwnd = int(spec, 16) if spec.lower().startswith("0x") else int(spec)
        if not user32.IsWindow(hwnd):
            raise ToolError(f"window {spec} no longer exists; call list_windows again")
        return _info(hwnd)
    windows = list_windows()
    low = spec.lower()
    proc = low if low.endswith(".exe") else low + ".exe"
    for test in (lambda w: w.title.lower() == low,
                 lambda w: w.process == proc,
                 lambda w: low in w.title.lower()):
        matches = [w for w in windows if test(w)]
        if matches:
            return matches[0]  # front-most
    names = ", ".join(f"'{w.title}'" for w in windows[:15]) or "none"
    raise ToolError(f"no open window matches '{spec}'. Open windows: {names}")


def focus(hwnd: int) -> bool:
    """Bring a window to the front. Windows limits focus stealing, so attach to the current foreground
    thread first (the usual workaround). Returns True if the window ended up in front."""
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, SW_RESTORE)
    current = user32.GetForegroundWindow()
    if current == hwnd:
        return True
    our_thread = kernel32.GetCurrentThreadId()
    fg_thread = user32.GetWindowThreadProcessId(current, None) if current else 0
    attached = bool(fg_thread and fg_thread != our_thread and user32.AttachThreadInput(our_thread, fg_thread, True))
    try:
        user32.AllowSetForegroundWindow(0xFFFFFFFF)
        user32.BringWindowToTop(hwnd)
        user32.SetForegroundWindow(hwnd)
    finally:
        if attached:
            user32.AttachThreadInput(our_thread, fg_thread, False)
    deadline = time.monotonic() + 1.5
    while time.monotonic() < deadline:
        if user32.GetForegroundWindow() == hwnd:
            time.sleep(0.15)  # let it repaint before anyone takes a screenshot
            return True
        time.sleep(0.05)
    return False


def _root_window_at(x: int, y: int) -> int:
    hwnd = user32.WindowFromPoint(wintypes.POINT(x, y))
    return int(user32.GetAncestor(hwnd, GA_ROOT) or 0) if hwnd else 0


def _belongs(found: int, expected: int) -> bool:
    """Is the window at a point the expected one, or one of its own pop-ups (menus, dialogs)?"""
    if not found:
        return False
    if found == expected:
        return True
    owner = found
    for _ in range(5):
        owner = int(user32.GetWindow(owner, GW_OWNER) or 0)
        if not owner:
            break
        if owner == expected:
            return True
    return _pid(found) == _pid(expected)


# --- input -----------------------------------------------------------------------------------------

def _send(inputs: list[INPUT]) -> None:
    if not inputs:
        return
    array = (INPUT * len(inputs))(*inputs)
    sent = user32.SendInput(len(inputs), array, ctypes.sizeof(INPUT))
    if sent != len(inputs):
        raise ToolError("Windows refused the input (another program may be blocking it, or the screen locked)")


def _key_input(vk: int, up: bool) -> INPUT:
    flags = KEYEVENTF_KEYUP if up else 0
    if vk in EXTENDED:
        flags |= KEYEVENTF_EXTENDEDKEY
    inp = INPUT(type=INPUT_KEYBOARD)
    inp.ki = KEYBDINPUT(wVk=vk, wScan=user32.MapVirtualKeyW(vk, 0), dwFlags=flags, time=0, dwExtraInfo=0)
    return inp


def _unicode_input(unit: int, up: bool) -> INPUT:
    inp = INPUT(type=INPUT_KEYBOARD)
    inp.ki = KEYBDINPUT(wVk=0, wScan=unit, dwFlags=KEYEVENTF_UNICODE | (KEYEVENTF_KEYUP if up else 0), time=0,
                        dwExtraInfo=0)
    return inp


def _mouse_input(flags: int, data: int = 0) -> INPUT:
    inp = INPUT(type=INPUT_MOUSE)
    inp.mi = MOUSEINPUT(dx=0, dy=0, mouseData=data & 0xFFFFFFFF, dwFlags=flags, time=0, dwExtraInfo=0)
    return inp


def release_modifiers() -> None:
    _send([_key_input(vk, True) for vk in (0x10, 0x11, 0x12, 0x5B, 0xA0, 0xA1, 0xA2, 0xA3, 0xA4, 0xA5)])


def parse_keys(combo: str) -> tuple[list[int], int | None, str]:
    """'ctrl+shift+k' -> ([ctrl, shift], K, normalized). A lone modifier like 'win' is allowed."""
    raw = (combo or "").strip()
    if raw.endswith("+") or raw.startswith("+") or "++" in raw.replace(" ", ""):
        raise ToolError(f"bad key combination {combo!r}; for the plus key write 'plus' (e.g. 'ctrl+plus')")
    parts = [p.strip().lower() for p in re.split(r"\s*\+\s*", raw) if p.strip()]
    parts = ["+" if p == "plus" else "-" if p == "minus" else p for p in parts]
    if not parts or len(parts) > 4:
        raise ToolError(f"bad key combination {combo!r}; use names like 'enter', 'ctrl+f', 'alt+tab'")
    mods, key = [], None
    for i, part in enumerate(parts):
        last = i == len(parts) - 1
        if part in MODIFIERS and not last:
            mods.append(MODIFIERS[part])
        elif last:
            if part in MODIFIERS:
                key = MODIFIERS[part]
            elif part in VK:
                key = VK[part]
            elif len(part) == 1:
                scan = user32.VkKeyScanW(part)
                if scan == -1:
                    raise ToolError(f"no key for {part!r} on this keyboard layout")
                key = scan & 0xFF
            else:
                raise ToolError(f"unknown key {part!r}")
        else:
            raise ToolError(f"{part!r} must come last in {combo!r}")
    return mods, key, "+".join(parts)


def press_keys(combo: str) -> None:
    mods, key, normalized = parse_keys(combo)
    if normalized in ("ctrl+alt+delete", "ctrl+alt+del"):
        raise ToolError("Ctrl+Alt+Delete can't be sent by programs")
    try:
        _send([_key_input(m, False) for m in mods] + ([_key_input(key, False), _key_input(key, True)] if key else []))
    finally:
        _send([_key_input(m, True) for m in reversed(mods)])


def type_text(text: str) -> None:
    """Type any text, in any language or emoji, independent of the keyboard layout."""
    batch: list[INPUT] = []
    for ch in text.replace("\r\n", "\n").replace("\r", "\n"):
        if ch == "\n":
            batch += [_key_input(0x0D, False), _key_input(0x0D, True)]
        elif ch == "\t":
            batch += [_key_input(0x09, False), _key_input(0x09, True)]
        else:
            data = ch.encode("utf-16-le")
            for i in range(0, len(data), 2):  # emoji are two UTF-16 units
                unit = int.from_bytes(data[i:i + 2], "little")
                batch += [_unicode_input(unit, False), _unicode_input(unit, True)]
        if len(batch) >= 40:
            _send(batch)
            batch = []
            time.sleep(0.01)  # don't flood slow apps
    _send(batch)


def _cursor() -> tuple[int, int]:
    p = wintypes.POINT()
    user32.GetCursorPos(ctypes.byref(p))
    return p.x, p.y


def click(x: int, y: int, button: str = "left", count: int = 1) -> None:
    if user32.GetSystemMetrics(SM_SWAPBUTTON) and button in ("left", "right"):
        button = "right" if button == "left" else "left"  # left-handed mouse setting
    down, up = {"left": (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP),
                "right": (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP),
                "middle": (MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP)}[button]
    if not user32.SetCursorPos(x, y):
        raise ToolError(f"couldn't move the mouse to {x},{y}")
    time.sleep(0.03)
    gap = min(user32.GetDoubleClickTime(), 500) / 4000
    for i in range(count):
        _send([_mouse_input(down), _mouse_input(up)])
        if i + 1 < count:
            time.sleep(gap)


def scroll(x: int, y: int, notches: int) -> None:
    user32.SetCursorPos(x, y)
    time.sleep(0.03)
    _send([_mouse_input(MOUSEEVENTF_WHEEL, 120 * notches)])


# --- UI Automation (in the worker thread only) -----------------------------------------------------

class _UIA:
    def __init__(self) -> None:
        import comtypes
        import comtypes.client
        try:
            comtypes.CoInitialize()  # this worker thread's own COM setup (comtypes only does the importing thread)
        except OSError:
            pass  # already set up on this thread
        self.mod = comtypes.client.GetModule("UIAutomationCore.dll")
        self.uia = comtypes.client.CreateObject(self.mod.CUIAutomation, interface=self.mod.IUIAutomation)
        self.walker = self.uia.ControlViewWalker

    @staticmethod
    def describe(el) -> dict:
        r = el.CurrentBoundingRectangle
        return {"name": (el.CurrentName or "").strip()[:200],
                "type": CONTROL_TYPES.get(el.CurrentControlType, "Other"),
                "automation_id": (el.CurrentAutomationId or "")[:80],
                "rect": (r.left, r.top, r.right, r.bottom),
                "enabled": bool(el.CurrentIsEnabled),
                "offscreen": bool(el.CurrentIsOffscreen),
                "pid": el.CurrentProcessId}

    def at(self, x: int, y: int) -> tuple[dict, list[str]]:
        """The element at a screen point, plus the names of up to 3 parents (a button's label is often there)."""
        el = self.uia.ElementFromPoint(wintypes.POINT(x, y))
        info = self.describe(el)
        names = [info["name"], info["automation_id"]]
        parent = el
        for _ in range(3):
            try:
                parent = self.walker.GetParentElement(parent)
            except Exception:
                break
            if not parent:
                break
            try:
                if CONTROL_TYPES.get(parent.CurrentControlType) in ("Window", "Pane", "Document"):
                    break
                names.append((parent.CurrentName or "")[:200])
            except Exception:
                break
        return info, [n for n in names if n]

    def elements(self, hwnd: int, limit: int, seconds: float) -> list[dict]:
        root = self.uia.ElementFromHandle(hwnd)
        out: list[dict] = []
        deadline = time.monotonic() + seconds
        stack = [(root, 0)]
        visited = 0
        while stack and len(out) < limit and visited < 5000 and time.monotonic() < deadline:
            el, depth = stack.pop()
            visited += 1
            try:
                info = self.describe(el)
            except Exception:
                continue
            l, t, r, b = info["rect"]
            visible = not info["offscreen"] and r > l and b > t
            if visible and depth > 0 and info["type"] not in SKIP_TYPES and (
                    info["name"] or info["type"] in CLICKABLE):
                out.append(info)
            if depth >= 40:
                continue
            children = []
            try:
                child = self.walker.GetFirstChildElement(el)
                while child and len(children) < 500:
                    children.append(child)
                    child = self.walker.GetNextSiblingElement(child)
            except Exception:
                pass
            stack.extend((c, depth + 1) for c in reversed(children))
        return out


# --- snapshots (what the AI has seen) --------------------------------------------------------------

@dataclass
class Shot:
    origin: tuple[int, int]
    scale: float
    size: tuple[int, int]
    hwnd: int | None
    window_rect: tuple[int, int, int, int] | None
    created: float = field(default_factory=time.monotonic)


@dataclass
class ElementSet:
    hwnd: int
    window_rect: tuple[int, int, int, int]
    items: dict[str, dict]
    created: float = field(default_factory=time.monotonic)


def _is_delete_label(names: list[str]) -> str | None:
    for name in names:
        if DELETE_LABEL.search(name or ""):
            return name
    return None


def _center(rect: tuple[int, int, int, int]) -> tuple[int, int]:
    l, t, r, b = rect
    return (l + r) // 2, (t + b) // 2


class Desktop:
    """All desktop work goes through one worker thread."""

    def __init__(self) -> None:
        self._executor = self._new_executor()
        self._lock = threading.Lock()
        self._busy = threading.Lock()  # one screen task at a time: there is only one mouse and keyboard
        self._shots: dict[str, Shot] = {}
        self._elements: dict[str, ElementSet] = {}
        self._local = threading.local()

    @staticmethod
    def _new_executor() -> concurrent.futures.ThreadPoolExecutor:
        return concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="desktop")

    def run(self, fn, *args, timeout: float = CALL_TIMEOUT):
        # Wait briefly for another screen task to finish, rather than queueing behind it: a queued call's timer
        # would run out while the other task is legitimately busy, and wrongly replace a healthy worker.
        if not self._busy.acquire(timeout=5):
            raise ToolError("the screen is busy with another task (for example a gui_actions plan); try again shortly")
        try:
            with self._lock:
                future = self._executor.submit(fn, *args)
            try:
                return future.result(timeout=timeout)
            except concurrent.futures.TimeoutError:
                with self._lock:  # a hung app froze the worker: leave it behind, start a fresh one
                    self._executor.shutdown(wait=False, cancel_futures=True)
                    self._executor = self._new_executor()
                raise ToolError(f"the desktop didn't respond within {timeout:.0f}s (an app may be frozen); try again")
        finally:
            self._busy.release()

    def _uia(self) -> _UIA:
        uia = getattr(self._local, "uia", None)
        if uia is None:
            uia = self._local.uia = _UIA()
        return uia

    def _prune(self) -> None:
        now = time.monotonic()
        for store in (self._shots, self._elements):
            for key in [k for k, v in store.items() if now - v.created > SNAPSHOT_TTL]:
                del store[key]
            while len(store) > KEEP_SNAPSHOTS:
                del store[min(store, key=lambda k: store[k].created)]

    # -- read side --

    def windows(self) -> dict:
        def work():
            problem = desktop_state()
            return {"screen": f"not usable: {problem}" if problem else "unlocked, ready",
                    "windows": [w.as_dict() for w in list_windows()]}
        return self.run(work)

    def screenshot(self, window: str | None, max_width: int) -> tuple[dict, bytes]:
        return self.run(self._screenshot, window, max_width)

    def _screenshot(self, window: str | None, max_width: int, bring_to_front: bool = True) -> tuple[dict, bytes]:
        from PIL import Image, ImageGrab

        _require_desktop()
        vx, vy, vw, vh = virtual_screen()
        info = None
        if window:
            info = find_window(window)
            if info.minimized or bring_to_front:
                focus(info.hwnd)
                info = _info(info.hwnd)
            if info.minimized:
                raise ToolError(f"'{info.title}' is minimized and couldn't be restored")
        try:
            full = ImageGrab.grab(all_screens=True, include_layered_windows=True)
        except OSError as exc:
            problem = desktop_state() or str(exc)
            raise ToolError(f"Couldn't capture the screen: {problem}") from exc
        fx, fy = full.width / max(vw, 1), full.height / max(vh, 1)  # 1.0 unless Windows scales the capture

        if info:
            l, t, r, b = info.rect
            l, t, r, b = max(l, vx), max(t, vy), min(r, vx + vw), min(b, vy + vh)
            if r <= l or b <= t:
                raise ToolError(f"'{info.title}' is off screen")
            region = (l, t, r, b)
        else:
            region = (vx, vy, vx + vw, vy + vh)
        crop = full.crop((round((region[0] - vx) * fx), round((region[1] - vy) * fy),
                          round((region[2] - vx) * fx), round((region[3] - vy) * fy)))
        shrink = min(1.0, max_width / crop.width)
        width = max(1, round(crop.width * shrink))
        height = max(1, round(crop.height * shrink))
        scale = fx * shrink  # image pixels per screen pixel, used to map clicks back to the screen
        image = crop.resize((width, height), Image.LANCZOS) if shrink < 1.0 else crop
        lo, hi = image.convert("L").getextrema()
        buf = io.BytesIO()
        image.save(buf, format="JPEG", quality=70, optimize=True)

        shot_id = "s" + secrets.token_hex(3)
        self._shots[shot_id] = Shot(origin=(region[0], region[1]), scale=scale, size=(width, height),
                                    hwnd=info.hwnd if info else None, window_rect=info.rect if info else None)
        self._prune()
        meta = {
            "screenshot_id": shot_id,
            "image_width": width,
            "image_height": height,
            "shows": f"window '{info.title}' ({info.process})" if info else "the whole screen (all monitors)",
            "how_to_click": f"Use screenshot_id '{shot_id}' with x, y measured in this image's pixels.",
        }
        if hi < 12:
            meta["warning"] = "The image is almost black: the display may be off, or the window is still drawing."
        return meta, buf.getvalue()

    def ui_elements(self, window: str, limit: int) -> dict:
        def work():
            _require_desktop()
            info = find_window(window)
            if info.minimized:
                focus(info.hwnd)
                info = _info(info.hwnd)
            found = self._uia().elements(info.hwnd, limit, seconds=10)
            set_id = "u" + secrets.token_hex(2)
            items, listed = {}, []
            for i, el in enumerate(found, start=1):
                eid = f"{set_id}:e{i}"
                items[eid] = el
                l, t, r, b = el["rect"]
                listed.append({"id": eid, "name": el["name"], "type": el["type"],
                               **({"automation_id": el["automation_id"]} if el["automation_id"] else {}),
                               **({} if el["enabled"] else {"enabled": False}),
                               "x": l, "y": t, "width": r - l, "height": b - t})
            self._elements[set_id] = ElementSet(hwnd=info.hwnd, window_rect=info.rect, items=items)
            self._prune()
            return {"window": info.as_dict(), "count": len(listed), "elements": listed,
                    "note": ("Click one with gui_actions using its id, e.g. {\"action\": \"click\", \"element\": "
                             f"\"{listed[0]['id'] if listed else set_id + ':e1'}\"}}. Text elements also show what "
                             "the window says." + (" List was cut at the limit." if len(listed) >= limit else ""))}
        return self.run(work)

    def focus_window(self, window: str) -> dict:
        def work():
            _require_desktop()
            info = find_window(window)
            ok = focus(info.hwnd)
            info = _info(info.hwnd)
            elevated = _is_elevated(info.pid)
            result = {"focused": ok, **info.as_dict()}
            if not ok:
                result["note"] = "Windows didn't let it come to the front; try clicking on it with gui_actions."
            if elevated:
                result["warning"] = ("This window runs as administrator. Windows blocks clicks and typing from "
                                     "normal programs into it.")
            return result
        return self.run(work)

    # -- planning: check a plan before asking the user, and describe it in plain words --

    def plan(self, window: str | None, steps: list[dict]) -> tuple[list[str], list[str]]:
        """Returns (description lines, reasons to refuse). Nothing is clicked or typed."""
        return self.run(self._plan, window, steps)

    def _point(self, step: dict) -> tuple[int, int, str]:
        """Screen point for a step, from an element id or screenshot coordinates."""
        if step.get("element"):
            eid = str(step["element"])
            set_id = eid.split(":")[0]
            group = self._elements.get(set_id)
            if not group or eid not in group.items:
                raise ToolError(f"unknown or expired element {eid}; call ui_elements again")
            el = group.items[eid]
            x, y = _center(el["rect"])
            return x, y, f"'{el['name'] or el['type']}' ({el['type']})"
        shot_id = str(step.get("screenshot_id") or "")
        shot = self._shots.get(shot_id)
        if not shot:
            raise ToolError(f"unknown or expired screenshot_id {shot_id!r}; take a new screenshot")
        try:
            ix, iy = float(step["x"]), float(step["y"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ToolError("a click needs 'element', or 'screenshot_id' with 'x' and 'y'") from exc
        if not (0 <= ix < shot.size[0] and 0 <= iy < shot.size[1]):
            raise ToolError(f"point {ix:.0f},{iy:.0f} is outside screenshot {shot_id} "
                            f"({shot.size[0]}x{shot.size[1]})")
        x = shot.origin[0] + round(ix / shot.scale)
        y = shot.origin[1] + round(iy / shot.scale)
        return x, y, f"point {ix:.0f},{iy:.0f} of screenshot {shot_id}"

    def _plan(self, window: str | None, steps: list[dict]) -> tuple[list[str], list[str]]:
        _require_desktop()
        lines, refusals = [], []
        if not isinstance(steps, list) or not steps:
            raise ToolError("steps must be a non-empty list")
        if len(steps) > MAX_STEPS:
            raise ToolError(f"at most {MAX_STEPS} steps per plan")
        target = find_window(window) if window else None
        if target:
            lines.append(f"bring '{target.title}' ({target.process}) to the front")
            if _is_elevated(target.pid):
                refusals.append(f"'{target.title}' runs as administrator; Windows blocks input into it")
        typed_for_commands = []
        for n, step in enumerate(steps, start=1):
            if not isinstance(step, dict):
                raise ToolError(f"step {n} must be an object")
            action = str(step.get("action", "")).lower()
            if action in ("click", "double_click", "right_click", "middle_click", "move", "scroll"):
                x, y, where = self._point(step)
                what = ""
                try:
                    el, names = self._uia().at(x, y)
                    what = f" on '{el['name'] or el['type']}' ({el['type']}, {_process_name(el['pid'])})"
                    bad = _is_delete_label(names)
                    if bad and action != "move" and action != "scroll":
                        refusals.append(f"step {n}: '{bad}' looks like a delete control; deleting is never allowed")
                    if _is_elevated(el["pid"]):
                        refusals.append(f"step {n}: the target runs as administrator; Windows blocks input into it")
                except ToolError:
                    raise
                except Exception:
                    what = " (couldn't identify what is there)"
                extra = f" by {int(step.get('amount', 3))} notches" if action == "scroll" else ""
                lines.append(f"{action.replace('_', ' ')}{extra} at {where}{what}")
            elif action == "type":
                text = str(step.get("text", ""))
                if not text:
                    raise ToolError(f"step {n}: 'type' needs text")
                if len(text) > MAX_TYPE_CHARS:
                    raise ToolError(f"step {n}: at most {MAX_TYPE_CHARS} characters per type step")
                shown = text if len(text) <= 300 else text[:300] + f"... ({len(text)} chars)"
                lines.append(f"type: {shown!r}")
                typed_for_commands.append(text)
            elif action == "key":
                _, _, normalized = parse_keys(str(step.get("keys", "")))
                lines.append(f"press {normalized}")
                if normalized in ("enter", "return"):
                    typed_for_commands.append("\n")
            elif action == "wait":
                ms = int(step.get("ms", 500))
                if not 0 <= ms <= MAX_WAIT_MS:
                    raise ToolError(f"step {n}: wait between 0 and {MAX_WAIT_MS} ms")
                lines.append(f"wait {ms} ms")
            else:
                raise ToolError(f"step {n}: unknown action {action!r}. Use click, double_click, right_click, "
                                "middle_click, move, scroll, type, key or wait")
        # Typed text that could run as a command is checked like run_command (only matters in a terminal,
        # the Run box or Explorer's address bar; checked again at run time against the real window).
        from .policy import Verdict, scan_text
        verdict = Verdict()
        scan_text("".join(typed_for_commands), verdict)
        if verdict.decision == "block":
            if target and target.process in COMMAND_SURFACES:
                # Refuse the whole plan up front, so not even part of the text gets typed.
                refusals.append(f"the text to type into {target.process} would run a refused command: "
                                + "; ".join(verdict.reasons[:2]))
            else:
                lines.append("(typed text would be refused if it goes into a terminal, Run box or Explorer)")
        return lines, refusals

    # -- doing --

    def perform(self, window: str | None, steps: list[dict], max_width: int) -> tuple[dict, bytes | None]:
        return self.run(self._perform, window, steps, max_width, timeout=PLAN_SECONDS + 15)

    def _perform(self, window: str | None, steps: list[dict], max_width: int) -> tuple[dict, bytes | None]:
        from .policy import Verdict, scan_text

        _require_desktop()
        started = time.monotonic()
        done: list[str] = []
        stop_reason = None
        target = find_window(window) if window else None
        expected_cursor: tuple[int, int] | None = None
        typed: dict[int, str] = {}  # per window: text typed so far, checked as a whole

        try:
            release_modifiers()
            if target and not focus(target.hwnd):
                raise _Stop(f"couldn't bring '{target.title}' to the front")
            for n, step in enumerate(steps, start=1):
                if time.monotonic() - started > PLAN_SECONDS:
                    raise _Stop(f"plan took longer than {PLAN_SECONDS}s")
                problem = desktop_state()
                if problem:
                    raise _Stop(f"screen became unusable: {problem}")
                if expected_cursor and _distance(_cursor(), expected_cursor) > 3:
                    raise _Stop("the mouse moved by itself: someone may be using the laptop, so the plan stopped")
                if target and user32.GetForegroundWindow() != target.hwnd:
                    if not focus(target.hwnd):
                        raise _Stop(f"another window took the front and '{target.title}' couldn't get it back")
                action = str(step.get("action", "")).lower()

                if action in ("click", "double_click", "right_click", "middle_click", "move", "scroll"):
                    x, y, where = self._point(step)
                    self._check_still_there(step, x, y, n)
                    try:
                        el, names = self._uia().at(x, y)
                    except Exception as exc:
                        raise _Stop(f"step {n}: couldn't tell what is under the pointer ({type(exc).__name__}); "
                                    "not clicking blind") from exc
                    bad = _is_delete_label(names)
                    if bad and action not in ("move", "scroll"):
                        raise _Stop(f"step {n}: '{bad}' looks like a delete control; deleting is never allowed")
                    if _is_elevated(el["pid"]):
                        raise _Stop(f"step {n}: the target runs as administrator; Windows blocks input into it")
                    if action == "move":
                        user32.SetCursorPos(x, y)
                    elif action == "scroll":
                        scroll(x, y, max(-20, min(20, int(step.get("amount", 3)))))
                    else:
                        button = {"right_click": "right", "middle_click": "middle"}.get(action, "left")
                        click(x, y, button, 2 if action == "double_click" else 1)
                    expected_cursor = (x, y)
                    done.append(f"{action} at {where} on '{el['name'] or el['type']}'")
                    time.sleep(0.12)
                elif action in ("type", "key"):
                    fg = user32.GetForegroundWindow()
                    fg_info = _info(fg) if fg else None
                    if fg_info and _is_elevated(fg_info.pid):
                        raise _Stop(f"step {n}: '{fg_info.title}' runs as administrator; Windows blocks typing into it")
                    process = fg_info.process if fg_info else ""
                    if action == "type":
                        text = str(step["text"])
                        addition = text
                    else:
                        _, _, normalized = parse_keys(str(step["keys"]))
                        if process in FILE_MANAGERS and normalized in ("delete", "del", "shift+delete", "shift+del",
                                                                       "ctrl+d", "ctrl+delete"):
                            raise _Stop(f"step {n}: {normalized} in File Explorer deletes files; never allowed")
                        addition = "\n" if normalized in ("enter", "return") else ""
                    if process in COMMAND_SURFACES and addition:
                        so_far = typed.get(fg, "") + addition
                        verdict = Verdict()
                        scan_text(so_far, verdict)
                        if verdict.decision == "block":
                            raise _Stop(f"step {n}: text typed into {process} would run a refused command: "
                                        + "; ".join(verdict.reasons[:2]))
                        typed[fg] = so_far
                    if action == "type":
                        type_text(text)
                        done.append(f"typed {len(text)} characters into '{fg_info.title if fg_info else '?'}'")
                    else:
                        press_keys(str(step["keys"]))
                        done.append(f"pressed {normalized}")
                    time.sleep(0.08)
                elif action == "wait":
                    time.sleep(int(step.get("ms", 500)) / 1000)
                    done.append(f"waited {int(step.get('ms', 500))} ms")
        except _Stop as stop:
            stop_reason = str(stop)
        except ToolError as exc:
            stop_reason = str(exc)
        except Exception as exc:  # never leave keys held or skip the "after" picture
            stop_reason = f"unexpected error: {type(exc).__name__}: {exc}"
        finally:
            try:
                release_modifiers()
            except ToolError:
                pass

        time.sleep(0.4)  # let the app react before the "after" picture
        result = {"status": "stopped" if stop_reason else "done", "steps_done": len(done), "log": done}
        if stop_reason:
            result["stopped_because"] = stop_reason
        image = None
        try:
            meta, image = self._screenshot(window, max_width, bring_to_front=False)
            result["after"] = meta
        except ToolError as exc:
            result["after"] = {"error": str(exc)}
        return result, image

    def _check_still_there(self, step: dict, x: int, y: int, n: int) -> None:
        """Refuse to click if the window moved since the screenshot, or the element changed."""
        if step.get("element"):
            eid = str(step["element"])
            group = self._elements[eid.split(":")[0]]
            if user32.IsWindow(group.hwnd) and _rect(group.hwnd) != group.window_rect:
                raise _Stop(f"step {n}: the window moved or resized since ui_elements; call it again")
            el, names = self._uia().at(x, y)
            want = group.items[eid]
            # The hit can be a part inside the element (an icon or label), so compare with its parents too.
            if want["name"] and want["name"] not in names:
                raise _Stop(f"step {n}: '{want['name']}' is no longer at that spot (found '{el['name']}'); "
                            "call ui_elements again")
            return
        shot = self._shots[str(step.get("screenshot_id"))]
        if shot.hwnd:
            if not user32.IsWindow(shot.hwnd):
                raise _Stop(f"step {n}: the window from the screenshot was closed")
            if _rect(shot.hwnd) != shot.window_rect:
                raise _Stop(f"step {n}: the window moved or resized since the screenshot; take a new one")
            if not _belongs(_root_window_at(x, y), shot.hwnd):
                raise _Stop(f"step {n}: another window is covering that spot now; take a new screenshot")


class _Stop(Exception):
    pass


def _distance(a: tuple[int, int], b: tuple[int, int]) -> int:
    return max(abs(a[0] - b[0]), abs(a[1] - b[1]))
