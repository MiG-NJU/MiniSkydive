"""Opt-in, local UI Automation hit testing. No browser or backend integration."""
import ctypes
from ctypes import wintypes
import json
import os
import subprocess
import threading

# Run the provider out of process. A hung UIA provider must not block the Tk loop.
_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
Add-Type -AssemblyName UIAutomationClient,UIAutomationTypes,WindowsBase
$point = [System.Windows.Point]::new(__X__, __Y__)
$el = [System.Windows.Automation.AutomationElement]::FromPoint($point)
if ($el.Current.IsPassword) {
    @{password=$true} | ConvertTo-Json -Compress
} else {
    $type = $el.Current.ControlType.ProgrammaticName.Split('.')[-1]
    if ($type -eq 'Pane' -and $el.Current.ClassName -eq 'Button') { $type = 'Button' }
    $name = if ($type -in 'Button','MenuItem','CheckBox','RadioButton','TabItem') { $el.Current.Name } else { '' }
    $name = ([string]$name).Substring(0, [Math]::Min(128, ([string]$name).Length))
    @{type=$type; name=([string]$name -replace '\s+', ' ').Trim()} | ConvertTo-Json -Compress
}
"""


def _native_password(point):
    # Generic UIA providers can return a Pane even for native password edits.
    if os.name != "nt":
        return False
    user = ctypes.WinDLL("user32")
    user.WindowFromPhysicalPoint.argtypes = [wintypes.POINT]
    user.WindowFromPhysicalPoint.restype = wintypes.HWND
    hwnd = user.WindowFromPhysicalPoint(wintypes.POINT(*point))
    if not hwnd:
        return False
    name = ctypes.create_unicode_buffer(128)
    user.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user.GetClassNameW(hwnd, name, len(name))
    user.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
    return ("edit" in name.value.lower()
            and bool(user.GetWindowLongW(hwnd, -16) & 0x20))  # GWL_STYLE, ES_PASSWORD


def probe(run=subprocess.run, *, point=None):
    shell = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"),
                         "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
    try:
        if point is None:
            cursor = wintypes.POINT()
            if not ctypes.windll.user32.GetPhysicalCursorPos(ctypes.byref(cursor)):
                return None
            point = cursor.x, cursor.y
        if _native_password(point):
            return {"password": True}
        script = _SCRIPT.replace("__X__", str(int(point[0]))).replace("__Y__", str(int(point[1])))
        result = run([shell, "-NoProfile", "-NonInteractive", "-Command", script],
                     stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                     timeout=4, check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        data = json.loads(result.stdout.decode("utf-8-sig"))
        if isinstance(data, dict) and (data.get("password") or data.get("type")):
            return data
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    return None


def describe(data, private):
    if data.get("password"):
        return private
    if data.get("type") not in {"Button", "MenuItem", "CheckBox", "RadioButton", "TabItem"}:
        return str(data["type"])
    label = " ".join(str(data.get("name") or "").split())[:72]
    return " · ".join(filter(None, (str(data["type"]), label)))


def add_probe(app, body):
    t = app._t
    row = app._row(app._group(body, "probe_title"), height=64)
    result = app._label(row, size=12, anchor="w", width=1, justify="left", wraplength=app._sp(278))
    result.configure(text=t("probe_help"))

    def start():
        if getattr(app, "_probe_busy", False):
            return
        app._probe_busy = True
        result.configure(text=t("probe_move"), fg=app.p["action"])

        def finish(data):
            app._probe_busy = False
            if result.winfo_exists():
                result.configure(text=describe(data, t("probe_private")) if data else t("probe_error"),
                                 fg=app.p["fg" if data else "amber"])

        def worker():
            data = probe()
            app.ui_queue.put(("ui_callback", lambda: finish(data)))

        def inspect():
            if result.winfo_exists():
                threading.Thread(target=worker, daemon=True).start()
            else:
                app._probe_busy = False

        app.root.after(3000, inspect)

    app._button(row, t("probe_button"), start, kind="primary").pack(side="right")
    result.pack(side="left", fill="x", expand=True)
