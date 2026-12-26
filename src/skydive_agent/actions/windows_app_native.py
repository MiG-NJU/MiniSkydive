"""Small Win32 adapters for local app discovery and activation.

Keep imports portable. Do not collect window titles or control text.
Match by owner executable or packaged-app identity.
"""
from __future__ import annotations

import ctypes as c
import ntpath
import re
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from ctypes import wintypes as w
from dataclasses import dataclass, replace
from functools import lru_cache


@dataclass(frozen=True)
class WindowsAppWindow:
    hwnd: int
    pid: int
    exe: str
    foreground: bool
    minimized: bool
    class_name: str = ""
    width: int = 0
    height: int = 0
    dpi: int = 96
    via_launcher: bool = False
    # FILETIME of a verified launch, never sent to the model or client.
    process_start: int = 0

    @property
    def needs_user_confirmation(self) -> bool:
        """A hint for the caller, never an instruction to submit a login."""
        if self.exe.casefold() == "wegame.exe":
            # Measured login window in logical pixels. Never read a password
            # field, click a login button, or treat this as the game itself.
            if self.class_name != "TWINCONTROL":
                return False
            return any(
                abs(self.width / scale - 1210) <= 8 and abs(self.height / scale - 680) <= 8
                for scale in (1.0, max(1, self.dpi / 96))
            )
        if self.exe.casefold() not in ("wechat.exe", "weixin.exe"):
            return False
        if self.class_name == "WeChatLoginWndForPC":
            return True
        # Weixin 4.x reuses a generic Qt class for both dialogs and the main
        # window. Only flag the small portrait dialog, not a regular chat.
        if not (self.class_name.startswith("Qt") and "QWindow" in self.class_name):
            return False
        # Some callers already have DPI-virtualized rectangles. Account for
        # both without changing the process's awareness mode here.
        return any(
            235 * scale <= self.width <= 365 * scale
            and 305 * scale <= self.height <= 490 * scale
            and self.width * 1.15 <= self.height <= self.width * 1.55
            for scale in (1.0, max(1, self.dpi / 96))
        )


@lru_cache(maxsize=1)
def _api():
    user = c.WinDLL("user32", use_last_error=True)
    kernel = c.WinDLL("kernel32", use_last_error=True)
    dwm = c.WinDLL("dwmapi")
    if hasattr(user, "GetDpiForWindow"):
        user.GetDpiForWindow.argtypes = [w.HWND]
        user.GetDpiForWindow.restype = w.UINT
    callback = c.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
    for func, args, result in (
        (user.EnumWindows, [callback, w.LPARAM], w.BOOL),
        (user.EnumChildWindows, [w.HWND, callback, w.LPARAM], w.BOOL),
        (user.GetForegroundWindow, [], w.HWND),
        (user.GetWindow, [w.HWND, w.UINT], w.HWND),
        (user.FindWindowW, [w.LPCWSTR, w.LPCWSTR], w.HWND),
        (user.GetWindowThreadProcessId, [w.HWND, w.LPDWORD], w.DWORD),
        (user.GetWindowRect, [w.HWND, w.LPRECT], w.BOOL),
        (user.GetClassNameW, [w.HWND, w.LPWSTR, c.c_int], c.c_int),
        (user.GetWindowLongW, [w.HWND, c.c_int], w.LONG),
        (user.IsWindowVisible, [w.HWND], w.BOOL),
        (user.IsIconic, [w.HWND], w.BOOL),
        (user.SetForegroundWindow, [w.HWND], w.BOOL),
        (user.ShowWindowAsync, [w.HWND, c.c_int], w.BOOL),
        (kernel.CreateToolhelp32Snapshot, [w.DWORD, w.DWORD], w.HANDLE),
        (kernel.Process32FirstW, [w.HANDLE, c.POINTER(_ProcessEntry)], w.BOOL),
        (kernel.Process32NextW, [w.HANDLE, c.POINTER(_ProcessEntry)], w.BOOL),
        (kernel.OpenProcess, [w.DWORD, w.BOOL, w.DWORD], w.HANDLE),
        (kernel.CloseHandle, [w.HANDLE], w.BOOL),
        (kernel.GetProcessId, [w.HANDLE], w.DWORD),
        (kernel.GetProcessTimes, [w.HANDLE] + [c.POINTER(w.FILETIME)] * 4, w.BOOL),
        (kernel.QueryFullProcessImageNameW, [w.HANDLE, w.DWORD, w.LPWSTR, w.LPDWORD], w.BOOL),
        (kernel.GetApplicationUserModelId, [w.HANDLE, w.LPDWORD, w.LPWSTR], w.LONG),
        (dwm.DwmGetWindowAttribute, [w.HWND, w.DWORD, c.c_void_p, w.DWORD], w.LONG),
    ):
        func.argtypes, func.restype = args, result
    return user, kernel, dwm, callback


def _owner(pid: int, read_appid: bool) -> tuple[str, str]:
    _, kernel, _, _ = _api()
    process = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not process:
        return "", ""
    try:
        path = c.create_unicode_buffer(1024)
        length = w.DWORD(len(path))
        if not kernel.QueryFullProcessImageNameW(process, 0, path, c.byref(length)):
            return "", ""
        appid = ""
        if read_appid:
            ident = c.create_unicode_buffer(256)
            length = w.DWORD(len(ident))
            if kernel.GetApplicationUserModelId(process, c.byref(length), ident) == 0:
                appid = ident.value
        return path.value, appid
    finally:
        kernel.CloseHandle(process)


class _ProcessEntry(c.Structure):
    _fields_ = [
        ("dwSize", w.DWORD), ("cntUsage", w.DWORD), ("th32ProcessID", w.DWORD),
        ("th32DefaultHeapID", c.c_size_t), ("th32ModuleID", w.DWORD),
        ("cntThreads", w.DWORD), ("th32ParentProcessID", w.DWORD),
        ("pcPriClassBase", w.LONG), ("dwFlags", w.DWORD), ("szExeFile", w.WCHAR * 260),
    ]


def _parents(stop_at: int = 0) -> dict[int, int]:
    """Read numeric parent links only, optionally stopping at one process."""
    _, kernel, _, _ = _api()
    snapshot = kernel.CreateToolhelp32Snapshot(0x2, 0)  # TH32CS_SNAPPROCESS
    if not snapshot or snapshot == c.c_void_p(-1).value:
        return {}
    parents = {}
    try:
        entry = _ProcessEntry()
        entry.dwSize = c.sizeof(entry)
        found = kernel.Process32FirstW(snapshot, c.byref(entry))
        while found:
            parents[entry.th32ProcessID] = entry.th32ParentProcessID
            if stop_at and entry.th32ProcessID == stop_at:
                break
            found = kernel.Process32NextW(snapshot, c.byref(entry))
        return parents
    finally:
        kernel.CloseHandle(snapshot)


def launched_by(pid: int, launcher: str) -> bool:
    """Check the exact image of a running window's direct parent."""
    if sys.platform != "win32" or not pid or not ntpath.isabs(launcher):
        return False
    parent = _parents(pid).get(pid)
    if not parent:
        return False
    path, _ = _owner(parent, False)
    return bool(path) and ntpath.normcase(path) == ntpath.normcase(launcher)


_LAUNCHER = re.compile(
    r"(?:launcher|bootstrap(?:per)?|updater?|helper|stub|setup)(?:[-_.]?(?:x86|x64|32|64))?\.exe$", re.I
)


def find_window(
    executables: tuple[str, ...], appid: str = "", *, _pids: set[int] | None = None, _directory: str = ""
) -> WindowsAppWindow | None:
    """Find a non-cloaked app window, including classic UWP host frames."""
    if sys.platform != "win32":
        return None
    user, _, dwm, callback = _api()
    names = {exe.casefold() for exe in executables}
    directory = ntpath.normcase(ntpath.normpath(_directory)).rstrip("\\") + "\\" if _directory else ""
    # The Control Panel and ordinary folder windows share explorer.exe.
    # A folder alone must never satisfy a request to open the Control Panel.
    control_panel = set()
    if "explorer.exe" in names:
        control_panel = {
            user.FindWindowW("CabinetWClass", label)
            for label in ("Control Panel", "All Control Panel Items", "控制面板", "所有控制面板项")
        }
    fg = user.GetForegroundWindow()
    owners: dict[int, tuple[str, str]] = {}
    best: WindowsAppWindow | None = None

    def match(hwnd: int) -> tuple[int, str] | None:
        pid = w.DWORD()
        if not user.GetWindowThreadProcessId(hwnd, c.byref(pid)):
            return None
        if _pids is not None and pid.value not in _pids:
            return None
        if pid.value not in owners:
            owners[pid.value] = _owner(pid.value, bool(appid))
        path, ident = owners[pid.value]
        exe = ntpath.basename(path)
        if directory:
            # A store client may be a pre-existing process. Only windows inside
            # the verified game installation count, never the storefront itself.
            return (pid.value, exe) if exe and ntpath.normcase(ntpath.normpath(path)).startswith(directory) else None
        if _pids is not None:
            return (pid.value, exe) if exe else None
        # Shared executable names (e.g. TCLS/client.exe) need the full path.
        if (appid and ident.casefold() == appid.casefold()) or (
            not appid and (exe.casefold() in names or path.casefold() in names)
        ):
            return pid.value, exe
        return None

    @callback
    def inspect(hwnd: int, _: int) -> bool:
        nonlocal best
        if not user.IsWindowVisible(hwnd) or user.GetWindowLongW(hwnd, -20) & 0x80:  # WS_EX_TOOLWINDOW
            return True
        cls = c.create_unicode_buffer(128)
        user.GetClassNameW(hwnd, cls, len(cls))
        if "splash" in cls.value.casefold():
            return True
        if cls.value in ("Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd", "#32768"):
            return True
        owner = match(hwnd)
        if owner is None and cls.value == "ApplicationFrameWindow":
            @callback
            def child(h: int, _: int) -> bool:
                nonlocal owner
                owner = match(h)
                return owner is None
            user.EnumChildWindows(hwnd, child, 0)
        if not owner:
            return True
        pid, exe = owner
        if exe.casefold() == "explorer.exe":
            if cls.value not in ("CabinetWClass", "ExploreWClass"):
                return True
            if ("control.exe" in names) != (hwnd in control_panel):
                return True
        cloaked = w.DWORD()
        if dwm.DwmGetWindowAttribute(hwnd, 14, c.byref(cloaked), c.sizeof(cloaked)) == 0 and cloaked.value:
            return True
        rect = w.RECT()
        if not user.GetWindowRect(hwnd, c.byref(rect)):
            return True
        width, height = rect.right - rect.left, rect.bottom - rect.top
        iconic = bool(user.IsIconic(hwnd))
        if not iconic and min(width, height) < 72:
            return True
        dpi = user.GetDpiForWindow(hwnd) if hasattr(user, "GetDpiForWindow") else 96
        # Some full applications use dialog classes for their main window.
        # Only an owned dialog is evidence of an intermediate prompt.
        prompt = _pids is not None and cls.value == "#32770" and bool(user.GetWindow(hwnd, 4))  # GW_OWNER
        win = WindowsAppWindow(
            hwnd, pid, exe, fg == hwnd, iconic, cls.value, width, height, dpi,
            via_launcher=prompt or bool(_LAUNCHER.search(exe)),
        )
        if best is None or win.foreground or (best.minimized and not iconic):
            best = win
        return not win.foreground

    user.EnumWindows(inspect, 0)
    return best


class _ShellExecuteInfo(c.Structure):
    _fields_ = [
        ("cbSize", w.DWORD), ("fMask", w.ULONG), ("hwnd", w.HWND),
        ("lpVerb", w.LPCWSTR), ("lpFile", w.LPCWSTR), ("lpParameters", w.LPCWSTR),
        ("lpDirectory", w.LPCWSTR), ("nShow", c.c_int), ("hInstApp", w.HINSTANCE),
        ("lpIDList", c.c_void_p), ("lpClass", w.LPCWSTR), ("hkeyClass", w.HKEY),
        ("dwHotKey", w.DWORD), ("hIcon", w.HANDLE), ("hProcess", w.HANDLE),
    ]


def _execute(info: _ShellExecuteInfo) -> None:
    with _apartment():
        execute = c.WinDLL("shell32", use_last_error=True).ShellExecuteExW
        execute.argtypes, execute.restype = [c.POINTER(_ShellExecuteInfo)], w.BOOL
        if not execute(c.byref(info)):
            # Capture the original error (including ERROR_CANCELLED) before COM cleanup.
            raise c.WinError(c.get_last_error())


def _started(handle: int) -> int:
    _, kernel, _, _ = _api()
    created, exited, system, user = (w.FILETIME() for _ in range(4))
    if not kernel.GetProcessTimes(handle, c.byref(created), c.byref(exited), c.byref(system), c.byref(user)):
        return 0
    return (created.dwHighDateTime << 32) | created.dwLowDateTime


def _process_start(pid: int) -> int:
    _, kernel, _, _ = _api()
    handle = kernel.OpenProcess(0x1000, False, pid)
    if not handle:
        return 0
    try:
        return _started(handle)
    finally:
        kernel.CloseHandle(handle)


@dataclass
class _Launch:
    target: str
    created: dict[int, int]
    expires: float
    parameterized: bool
    candidate: tuple = ()
    since: float = 0.0


# A launcher can exit before the first window is created. Remember its PID and
# FILETIME (and any observed intermediate hops), never handles or command lines.
_launches: dict[int, _Launch] = {}
_launch_lock = threading.Lock()


def launch_executable(target: str, *, cwd: str = "", arguments: str = "") -> int:
    """Launch an already validated local .exe using the ordinary Shell open verb.

    Only the caller's verified shortcut metadata belongs in cwd/arguments.
    A successful handoff to an existing process may have no new PID.
    """
    if sys.platform != "win32":
        raise OSError("Windows application activation is not available")
    for path in ((target, cwd) if cwd else (target,)):
        if not re.fullmatch(r'[a-zA-Z]:[\\/][^:*?"<>|\x00-\x1f]*', path):
            raise ValueError("Expected an absolute local Windows path")
    if not target.casefold().endswith(".exe") or any(ch in arguments for ch in "\r\n\0"):
        raise ValueError("Invalid Windows executable or shortcut arguments")
    _, kernel, _, _ = _api()
    info = _ShellExecuteInfo(
        cbSize=c.sizeof(_ShellExecuteInfo),
        # NOCLOSEPROCESS | NOASYNC | FLAG_NO_UI. Security prompts remain enabled.
        fMask=0x40 | 0x100 | 0x400, lpVerb="open", lpFile=target,
        lpParameters=arguments or None, lpDirectory=cwd or None, nShow=1,
    )
    try:
        _execute(info)
        if not info.hProcess:
            return 0
        pid = kernel.GetProcessId(info.hProcess)
        created = _started(info.hProcess)
        if not pid or not created:
            return 0
        tagged = bool(arguments and not arguments.startswith("--source-shortcut-location="))
        launch = _Launch(ntpath.normcase(target), {pid: created}, time.monotonic() + 90, tagged)
        # Record a short-lived relay while the original process object is
        # still held by ShellExecuteEx. This is best effort, never a relaunch.
        _launch_family(launch)
    finally:
        if info.hProcess:
            kernel.CloseHandle(info.hProcess)
    with _launch_lock:
        if len(_launches) >= 32 and pid not in _launches:
            _launches.pop(next(iter(_launches)))
        _launches[pid] = launch
    return pid


def _launch_family(launch: _Launch) -> set[int]:
    """Keep only provable descendants. A recycled PID breaks the chain."""
    parents = _parents()
    if not parents:  # Unavailable snapshot. Retry without losing the known chain.
        return set()
    children: dict[int, list[int]] = {}
    for child, parent in parents.items():
        children.setdefault(parent, []).append(child)

    alive = set()
    pending = list(launch.created)
    while pending:
        parent = pending.pop()
        expected = launch.created[parent]
        if parent in parents:
            current = _process_start(parent)
            if current != expected:
                if current:  # Never trust a recycled PID, even after it exits.
                    del launch.created[parent]
                continue
            alive.add(parent)
        else:
            # The first snapshot after exit can still identify surviving
            # children. Do not attribute future children to this dead parent.
            del launch.created[parent]
        # A surviving child preserves its original parent PID. Do not infer a
        # missing intermediate process from an executable name or focus alone.
        for child in children.get(parent, ()):
            if child in launch.created or len(launch.created) >= 128:
                continue
            birth = _process_start(child)
            if birth and birth >= expected:
                launch.created[child] = birth
                pending.append(child)
    return alive


def find_launched_window(pid: int, target: str) -> WindowsAppWindow | None:
    """Poll a recent successful launch without focusing, clicking or sleeping."""
    if sys.platform != "win32" or not pid:
        return None
    with _launch_lock:
        entry = _launches.get(pid)
        if not entry or entry.target != ntpath.normcase(target):
            return None
        if time.monotonic() >= entry.expires:
            _launches.pop(pid)
            return None
        family = _launch_family(entry)
        # Respect the foreground choice within the verified process family.
        # An unrelated helper window in the background must not steal focus.
        win = find_window((), _pids=family) if family else None
        if not win or _process_start(win.pid) != entry.created[win.pid]:
            entry.candidate = ()
            return None
        image, _ = _owner(win.pid, False)
        if not image:
            entry.candidate = ()
            return None
        # A launcher, external broker or modal dialog proves a handoff, not
        # that content inside the intended app has opened.
        folder = ntpath.dirname(entry.target).rstrip("\\") + "\\"
        delegated = bool(
            win.via_launcher
            or (win.pid == pid and entry.parameterized)
            or (win.pid != pid and win.class_name == "ConsoleWindowClass")
            or not ntpath.normcase(image).startswith(folder)
        )
        identity = (win.pid, win.hwnd, win.class_name, win.width, win.height, delegated)
        now = time.monotonic()
        if entry.candidate != identity:
            entry.candidate, entry.since = identity, now
            return None
        if now - entry.since < (0.65 if delegated else 0.13):
            return None
        return replace(win, via_launcher=delegated, process_start=entry.created[win.pid])


def find_verified_window(previous: WindowsAppWindow) -> WindowsAppWindow | None:
    """Reuse a proven handoff only while the same process and window still exist."""
    if sys.platform != "win32" or not previous.process_start or previous.via_launcher:
        return None
    current = find_window((), _pids={previous.pid})
    if current and current.hwnd == previous.hwnd and _process_start(current.pid) == previous.process_start:
        return replace(current, process_start=previous.process_start)
    return None


def activate_window(win: WindowsAppWindow) -> None:
    """Make one normal foreground request, respecting Windows focus restrictions."""
    user, _, _, _ = _api()
    if win.minimized:
        user.ShowWindowAsync(win.hwnd, 9)  # SW_RESTORE
    user.SetForegroundWindow(win.hwnd)


def _guid(s: str):
    return (c.c_byte * 16).from_buffer_copy(uuid.UUID(s).bytes_le)


_PTR = c.c_void_p


def _method(obj, slot: int, *types):
    # Each COM interface starts with IUnknown. Use pointer-sized parameters
    # throughout; the default ctypes integer conversion truncates Win64 HWNDs.
    table = c.cast(obj, c.POINTER(c.POINTER(_PTR)))[0]
    return c.WINFUNCTYPE(w.LONG, _PTR, *types)(table[slot])


@contextmanager
def _apartment():
    ole = c.OleDLL("ole32")
    ole.CoUninitialize.restype = None
    ole.CoTaskMemFree.restype = None
    initialized = False
    try:
        try:
            ole.CoInitializeEx(None, 2)  # COINIT_APARTMENTTHREADED
            initialized = True
        except OSError as exc:
            if exc.winerror != -2147417850:  # RPC_E_CHANGED_MODE (existing apartment)
                raise
        yield ole
    finally:
        if initialized:
            ole.CoUninitialize()


@contextmanager
def _ref():
    out = _PTR()
    try:
        yield out
    finally:
        if out:
            _method(out, 2)(out)  # IUnknown::Release


def shortcut_display_names(paths: list[str]) -> dict[str, str]:
    """Ask the Shell for localized .lnk labels, without requesting icons or opening targets."""
    if sys.platform != "win32" or not paths:
        return {}

    class FileInfo(c.Structure):  # SHFILEINFOW
        _fields_ = [
            ("icon", w.HICON), ("index", c.c_int), ("attributes", w.DWORD),
            ("name", w.WCHAR * 260), ("type_name", w.WCHAR * 80),
        ]

    result = {}
    try:
        with _apartment():
            read = c.WinDLL("shell32").SHGetFileInfoW
            read.argtypes = (w.LPCWSTR, w.DWORD, c.POINTER(FileInfo), w.UINT, w.UINT)
            read.restype = c.c_size_t
            for path in paths:
                info = FileInfo()
                if read(path, 0, c.byref(info), c.sizeof(info), 0x200) and info.name:  # SHGFI_DISPLAYNAME
                    result[path] = info.name
    except OSError:
        pass
    return result


def packaged_apps() -> list[tuple[str, str]]:
    """Return (localized name, AUMID) pairs, scoped to the current user's AppsFolder."""
    if sys.platform != "win32":
        return []
    results: list[tuple[str, str]] = []
    iid = _guid("43826d1e-e718-42ee-bc55-a1e261c37bfe")  # IShellItem
    bhid = _guid("94f60519-2850-4924-aa5a-d15e84868039")  # BHID_EnumItems
    enum_id = _guid("70629033-e363-4a28-a567-0db78006e6d7")  # IEnumShellItems
    shell = c.WinDLL("shell32")
    shell.SHCreateItemFromParsingName.argtypes = [w.LPCWSTR, _PTR, _PTR, _PTR]
    shell.SHCreateItemFromParsingName.restype = w.LONG
    try:
        with _apartment() as ole, _ref() as root, _ref() as enum:
            if shell.SHCreateItemFromParsingName("shell:AppsFolder", None, c.byref(iid), c.byref(root)) != 0:
                return []
            bind = _method(root, 3, _PTR, _PTR, _PTR, _PTR)  # IShellItem::BindToHandler
            if bind(root, None, c.byref(bhid), c.byref(enum_id), c.byref(enum)) != 0:
                return []

            def display_name(item, mode: int) -> str:
                out = _PTR()
                if _method(item, 5, w.DWORD, _PTR)(item, mode, c.byref(out)) != 0 or not out:
                    return ""
                try:
                    return c.wstring_at(out)
                finally:
                    ole.CoTaskMemFree(out)

            read = _method(enum, 3, w.ULONG, _PTR, _PTR)  # IEnumShellItems::Next
            while True:
                with _ref() as item:
                    if read(enum, 1, c.byref(item), None) != 0 or not item:
                        break
                    ident = display_name(item, 0x80018001)  # SIGDN_PARENTRELATIVEPARSING
                    if "!" in ident:
                        results.append((display_name(item, 0), ident))
    except OSError:
        pass
    return results


def activate_package(appid: str) -> None:
    """Activate an installed packaged app by its registered ID, without command lines."""
    clsid = _guid("45BA127D-10A8-46EA-8AB7-56EA9078943C")
    iid = _guid("2E941141-7F97-4756-BA1D-9DECDE894A3D")
    with _apartment() as ole, _ref() as manager:
        ole.CoCreateInstance(c.byref(clsid), None, 4, c.byref(iid), c.byref(manager))
        activate = _method(manager, 3, w.LPCWSTR, w.LPCWSTR, w.DWORD, w.LPDWORD)
        pid = w.DWORD()
        hr = activate(manager, appid, None, 0, c.byref(pid))
        if hr < 0:
            raise OSError(f"Unable to activate Windows package (0x{hr & 0xffffffff:08x})")
