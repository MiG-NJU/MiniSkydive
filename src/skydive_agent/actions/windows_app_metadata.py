"""Read Windows application metadata without opening applications or resolving links.

Shortcut arguments are private local launch data. Never use them as aliases,
append them to a command string or send them to the model.
"""
from __future__ import annotations

import ctypes as c
import ntpath
import os
import re
import stat
import struct
import sys
from contextlib import ExitStack, contextmanager
from ctypes import wintypes as w
from dataclasses import dataclass
from functools import lru_cache

from .windows_app_native import _apartment, _guid, _method, _ref


@dataclass(frozen=True, repr=False)
class ShortcutMetadata:
    target: str
    arguments: str = ""
    cwd: str = ""
    icon: str = ""


@contextmanager
def metadata_session():
    """Keep one COM apartment alive on the scanning thread across many links."""
    with ExitStack() as stack:
        if sys.platform == "win32":
            try:
                stack.enter_context(_apartment())
            except OSError:
                pass  # Individual reads still fail closed if COM is unavailable.
        yield


@lru_cache(maxsize=1)
def _drive_type():
    fn = c.WinDLL("kernel32").GetDriveTypeW
    fn.argtypes, fn.restype = (w.LPCWSTR,), w.UINT
    return fn


def local_path(value: str) -> str:
    """Reject device, UNC, alternate stream and mapped drive paths before file I/O."""
    if not isinstance(value, str) or not value:
        return ""
    if value.startswith('"') and value.endswith('"'):
        value = value[1:-1]
    if "%" in value:
        value = ntpath.expandvars(value)
    if not re.fullmatch(r'[a-zA-Z]:[\\/][^"<>|:*?\x00-\x1f]*', value):
        return ""
    path = ntpath.normpath(value)
    if re.search(r"\\(?:aux|con|nul|prn|com[1-9]|lpt[1-9])(?:[.\\]|$)|[. ](?:\\|$)", path, re.I):
        return ""
    if sys.platform == "win32" and _drive_type()(path[:3]) not in (2, 3, 6):  # removable, fixed, RAM
        return ""
    return path


def _regular_file(path: str) -> bool:
    # Don't traverse a junction to a share, or hydrate an offline placeholder.
    current = path[:3]
    for part in path[3:].split("\\"):
        current = ntpath.join(current, part)
        info = os.lstat(current)
        if info.st_file_attributes & (stat.FILE_ATTRIBUTE_REPARSE_POINT | stat.FILE_ATTRIBUTE_OFFLINE):
            return False
    return stat.S_ISREG(info.st_mode)


def shortcut_metadata(path: str) -> ShortcutMetadata | None:
    """Read IShellLinkW metadata only. Never call Resolve or load the icon."""
    if sys.platform != "win32":
        return None
    try:
        path = local_path(path)
        if not path.casefold().endswith(".lnk") or not _regular_file(path):
            return None
        with _apartment() as ole, _ref() as link, _ref() as file:
            clsid = _guid("00021401-0000-0000-C000-000000000046")  # CLSID_ShellLink
            iid = _guid("000214F9-0000-0000-C000-000000000046")  # IID_IShellLinkW
            persist = _guid("0000010b-0000-0000-C000-000000000046")  # IID_IPersistFile
            ole.CoCreateInstance(c.byref(clsid), None, 1, c.byref(iid), c.byref(link))
            if _method(link, 0, c.c_void_p, c.c_void_p)(link, c.byref(persist), c.byref(file)) < 0:
                return None
            if _method(file, 5, w.LPCWSTR, w.DWORD)(file, path, 0) < 0:  # IPersistFile::Load
                return None

            text = (w.LPWSTR, c.c_int)
            buf = c.create_unicode_buffer(260)
            get_path = _method(link, 3, *text, c.c_void_p, w.DWORD)
            if get_path(link, buf, len(buf), None, 4) != 0 or buf[-2] != "\0":  # SLGP_RAWPATH
                return None
            target = local_path(buf.value)
            if not target.casefold().endswith(".exe"):
                return None
            # GetArguments can silently truncate; reject a full buffer rather
            # than interpreting a partial argument list as another app.
            args = c.create_unicode_buffer(32768)
            if _method(link, 10, *text)(link, args, len(args)) != 0 or args[-2] != "\0":
                return None
            directory = c.create_unicode_buffer(32768)
            if _method(link, 8, *text)(link, directory, len(directory)) != 0 or directory[-2] != "\0":
                return None
            cwd = local_path(directory.value)
            if directory.value and not cwd:
                return None
            icon = c.create_unicode_buffer(260)
            index = c.c_int()
            status = _method(link, 16, *text, c.POINTER(c.c_int))(link, icon, len(icon), c.byref(index))
            image = local_path(icon.value) if status == 0 and icon[-2] == "\0" else ""
            return ShortcutMetadata(target, args.value, cwd, image)
    except (OSError, ValueError):
        return None


@lru_cache(maxsize=1)
def _version_api():
    version = c.WinDLL("version", winmode=0x800)  # LOAD_LIBRARY_SEARCH_SYSTEM32
    for func, args, result in (
        (version.GetFileVersionInfoSizeW, (w.LPCWSTR, w.LPDWORD), w.DWORD),
        (version.GetFileVersionInfoW, (w.LPCWSTR, w.DWORD, w.DWORD, c.c_void_p), w.BOOL),
        (version.VerQueryValueW, (c.c_void_p, w.LPCWSTR, c.POINTER(c.c_void_p), w.PUINT), w.BOOL),
    ):
        func.argtypes, func.restype = args, result
    return version


def executable_labels(path: str) -> tuple[str, ...]:
    """Read FileDescription and ProductName across VERSIONINFO translations."""
    if sys.platform != "win32":
        return ()
    try:
        path = local_path(path)
        if not path.casefold().endswith(".exe") or not _regular_file(path):
            return ()
        api = _version_api()
        size = api.GetFileVersionInfoSizeW(path, None)
        if not 0 < size <= 1024 * 1024:
            return ()
        blob = c.create_string_buffer(size)
        if not api.GetFileVersionInfoW(path, 0, size, blob):
            return ()

        def query(key: str, unit: int) -> bytes:
            pointer = c.c_void_p()
            count = w.UINT()
            if not api.VerQueryValueW(blob, key, c.byref(pointer), c.byref(count)) or not pointer.value:
                return b""
            # VerQueryValue returns an address inside the version block.
            offset = pointer.value - c.addressof(blob)
            end = offset + count.value * unit
            return blob[offset:end] if 0 <= offset < end <= size else b""

        raw = query(r"\VarFileInfo\Translation", 1)
        if len(raw) % 4 or len(raw) > 4096:
            return ()
        pairs = list(struct.iter_unpack("<HH", raw)) or [(0x0409, 1200), (0x0409, 1252)]
        labels: dict[str, str] = {}
        for field in ("FileDescription", "ProductName"):
            for lang, page in dict.fromkeys(pairs):
                key = rf"\StringFileInfo\{lang:04x}{page:04x}\{field}"
                data = query(key, 2)  # String sizes are UTF-16 code units.
                label = data.decode("utf-16-le", "replace").rstrip("\0").strip()
                if label and len(label) <= 128 and label.isprintable() and "\ufffd" not in label:
                    labels.setdefault(label.casefold(), label)
        return tuple(labels.values())
    except (OSError, ValueError):
        return ()


@dataclass(frozen=True, repr=False)
class GameInstall:
    title: str
    alternate: str
    client: str
    directory: str


def _installed_title(directory: str, ident: str) -> str:
    """Corroborate the install with a local app manifest. Never parse launch options."""
    if not re.fullmatch(r"[1-9][0-9]{0,9}", ident) or int(ident) > 0xffffffff:
        return ""
    directory = local_path(directory)
    common = ntpath.dirname(directory)
    parent = ntpath.dirname(common)
    if ntpath.basename(common).casefold() != "common" or ntpath.basename(parent).casefold() != "steamapps":
        return ""
    manifest = ntpath.join(parent, f"appmanifest_{ident}.acf")
    try:
        if not _regular_file(manifest) or not os.path.isdir(directory):
            return ""
        info = os.lstat(directory)
        if info.st_file_attributes & (stat.FILE_ATTRIBUTE_REPARSE_POINT | stat.FILE_ATTRIBUTE_OFFLINE):
            return ""
        with open(manifest, "rb") as source:
            data = source.read(1024 * 1024 + 1)
        if len(data) > 1024 * 1024:
            return ""
        text = data.decode("utf-8-sig")
        fields = {}
        for k, v in re.findall(r'(?im)^[ \t]*"(appid|installdir|name)"[ \t]+"([^"\r\n]{1,256})"[ \t]*\r?$', text):
            k = k.casefold()
            if k in fields:
                return ""
            fields[k] = v
        if fields.get("appid") != ident or fields.get("installdir", "").casefold() != ntpath.basename(directory).casefold():
            return ""
        return fields.get("name", "")
    except (OSError, UnicodeError):
        return ""


def steam_install(ident: str) -> GameInstall | None:
    """Use only installed numeric titles, never a .url, uninstall command or raw game path."""
    if sys.platform != "win32" or not re.fullmatch(r"[1-9][0-9]{0,9}", ident):
        return None
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as root:
            client = local_path(winreg.QueryValueEx(root, "SteamExe")[0])
            if ntpath.basename(client).casefold() != "steam.exe" or not _regular_file(client):
                return None
            with winreg.OpenKey(root, "Apps\\" + ident) as item:
                if winreg.QueryValueEx(item, "Installed")[0] != 1:
                    return None
        subkey = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\Steam App " + ident
        for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
            try:
                with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, subkey, 0, winreg.KEY_READ | view) as item:
                    title = winreg.QueryValueEx(item, "DisplayName")[0]
                    folder = local_path(winreg.QueryValueEx(item, "InstallLocation")[0])
                if isinstance(title, str) and title and (alternate := _installed_title(folder, ident)):
                    return GameInstall(title, alternate, client, folder)
            except OSError:
                continue
    except (OSError, ValueError):
        pass
    return None
