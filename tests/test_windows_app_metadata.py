"""Offline tests for Windows shortcut and executable resource readers."""
from __future__ import annotations

import ctypes as c
import stat
import struct
from contextlib import contextmanager, nullcontext
from types import SimpleNamespace

import pytest

from skydive_agent.actions import windows_app_metadata as meta


@pytest.fixture
def windows(monkeypatch):
    monkeypatch.setattr(meta, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(meta, "_drive_type", lambda: lambda root: 4 if root == "Z:\\" else 3)
    info = SimpleNamespace(st_file_attributes=0, st_mode=stat.S_IFREG)
    monkeypatch.setattr(meta, "os", SimpleNamespace(lstat=lambda _: info))


def test_import_and_session_without_windows(monkeypatch):
    monkeypatch.setattr(meta, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(meta, "_apartment", lambda: pytest.fail("unexpected COM call"))
    with meta.metadata_session():
        assert meta.shortcut_metadata(r"C:\Example.lnk") is None
        assert meta.executable_labels(r"C:\Example.exe") == ()
        assert meta.local_path("C:/Programs/App.exe") == r"C:\Programs\App.exe"


def test_metadata_session_balances_apartment_on_failure(windows, monkeypatch):
    trace = []

    @contextmanager
    def apartment():
        trace.append("start")
        try:
            yield
        finally:
            trace.append("end")

    monkeypatch.setattr(meta, "_apartment", apartment)
    with pytest.raises(OSError, match="outer"):
        with meta.metadata_session():
            trace.append("work")
            raise OSError("outer")
    assert trace == ["start", "work", "end"]


def test_rejects_invalid_or_remote_inputs_before_io(windows, monkeypatch):
    monkeypatch.setattr(meta.os, "lstat", lambda path: pytest.fail("unexpected file access"))
    for base in ("", "relative", r"\abs", r"C:relative", r"\\server\share\dir", r"\\?\C:\windows",
                 r"\\.\C:\Device", "file:///C:/App", r"Z:\Mapped", r"C:\a:ads", r"C:\nul",
                 r"C:\CON.txt", r"C:\a*\b", r"C:\bad \file", 'C:\\bad"name', "C:\\bad\0name"):
        assert meta.shortcut_metadata(base + ".lnk") is None
        assert meta.executable_labels(base + ".exe") == ()
    assert meta.shortcut_metadata(r"C:\file.exe") is None
    assert meta.executable_labels(r"C:\file.lnk") == ()


def test_does_not_descend_through_reparse_point(windows, monkeypatch):
    paths = []

    def lstat(path):
        paths.append(path)
        return SimpleNamespace(st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)

    monkeypatch.setattr(meta.os, "lstat", lstat)
    assert meta.shortcut_metadata(r"C:\junction\file.lnk") is None
    assert meta.executable_labels(r"C:\junction\file.exe") == ()
    assert paths == [r"C:\junction"] * 2


@pytest.fixture
def link(windows, monkeypatch):
    fields = {
        3: r"%MINI_TEST_DIR%\应用.exe",
        8: r'"C:\App Files"',
        10: '--profile "test fixture" --app-id=synthetic',
        16: r"C:\Icons\Example.ico",
    }
    calls = []

    def method(obj, slot, *types):
        def invoke(this, *args):
            calls.append(slot)
            if slot in (0, 5):
                return 0
            if slot == 3:
                assert args[2:] == (None, 4)  # SLGP_RAWPATH
            assert slot in fields  # never invoke IShellLink::Resolve
            value = fields[slot]
            if value is None:
                return -1
            args[0].value = value
            return 0
        return invoke

    monkeypatch.setenv("MINI_TEST_DIR", r"C:\App Files")
    monkeypatch.setattr(meta, "_method", method)
    monkeypatch.setattr(meta, "_apartment", lambda: nullcontext(SimpleNamespace(CoCreateInstance=lambda *_: None)))
    monkeypatch.setattr(meta, "_ref", lambda: nullcontext(c.c_void_p(1)))
    return fields, calls


def test_local_shortcut_keeps_exact_arguments_and_working_directory(link):
    fields, calls = link
    value = meta.shortcut_metadata(r"C:\Start\Tool.lnk")
    assert value == meta.ShortcutMetadata(r"C:\App Files\应用.exe", fields[10], r"C:\App Files", fields[16])
    assert fields[10] not in repr(value)
    assert calls == [0, 5, 3, 10, 8, 16]


@pytest.mark.parametrize("slot,value", [
    (3, r"\\host\app.exe"), (3, r"Z:\app.exe"), (3, r"C:\script.cmd"),
    (8, r"\\host\working"), (10, None), (10, "x" * 32767),
], ids=("unc", "mapped", "non_executable", "remote_cwd", "argument_error", "argument_truncated"))
def test_shortcut_rejects_unsafe_or_incomplete_fields(link, slot, value):
    fields, _ = link
    fields[slot] = value
    assert meta.shortcut_metadata(r"C:\Example.lnk") is None


def test_remote_icon_ignored_and_arguments_not_cached(link):
    fields, _ = link
    fields[16] = r"\\server\icons\file.ico"
    assert meta.shortcut_metadata(r"C:\Example.lnk").icon == ""
    fields[10] = ""
    assert meta.shortcut_metadata(r"C:\Example.lnk").arguments == ""


@pytest.fixture
def version(windows, monkeypatch):
    translations = struct.pack("<HHHH", 0x0804, 1200, 0x0409, 1252)
    strings = {
        r"\VarFileInfo\Translation": translations,
        r"\StringFileInfo\080404b0\FileDescription": "示例应用",
        r"\StringFileInfo\040904e4\FileDescription": "Example App",
        r"\StringFileInfo\080404b0\ProductName": "EXAMPLE APP",
        r"\StringFileInfo\040904e4\ProductName": "Example Suite",
    }

    def query(block, key, address, length):
        if key not in strings:
            return 0
        data = strings[key]
        if data is None:  # corrupt resource pointer outside the allocated block
            address._obj.value = c.addressof(block) + c.sizeof(block)
            length._obj.value = 100
            return 1
        if isinstance(data, str):
            data = (data + "\0").encode("utf-16-le")
            length._obj.value = len(data) // 2
        else:
            length._obj.value = len(data)
        address._obj.value = c.addressof(block) + 32
        c.memmove(address._obj.value, data, len(data))
        return 1

    api = SimpleNamespace(GetFileVersionInfoSizeW=lambda *_: 1024, GetFileVersionInfoW=lambda *_: 1,
                          VerQueryValueW=query)
    monkeypatch.setattr(meta, "_version_api", lambda: api)
    return strings, api


def test_version_resources_preserve_localized_names_and_deduplicate(version):
    assert meta.executable_labels(r"C:\Tool.EXE") == ("示例应用", "Example App", "Example Suite")


def test_version_fields_are_read_only_inside_the_resource_buffer(version):
    strings, api = version
    strings[r"\StringFileInfo\080404b0\FileDescription"] = None
    strings[r"\StringFileInfo\040904e4\FileDescription"] = "unexpected\nline"
    assert meta.executable_labels(r"C:\Tool.exe") == ("EXAMPLE APP", "Example Suite")
    strings[r"\VarFileInfo\Translation"] = b"\x01\x04\x00"
    assert meta.executable_labels(r"C:\Tool.exe") == ()
    api.GetFileVersionInfoSizeW = lambda *_: 1 << 31
    api.GetFileVersionInfoW = lambda *_: pytest.fail("unbounded resource allocation")
    assert meta.executable_labels(r"C:\Tool.exe") == ()


def test_missing_metadata_is_optional(windows, monkeypatch):
    def disappeared(path):
        raise FileNotFoundError()

    monkeypatch.setattr(meta.os, "lstat", disappeared)
    assert meta.shortcut_metadata(r"C:\removed.lnk") is None
    assert meta.executable_labels(r"C:\removed.exe") == ()


@pytest.mark.parametrize("appid,folder,addition,valid", [
    ("207", "Music Studio", "", True),
    ("207", "Music Studio Two", "", False),
    ("208", "Music Studio", "", False),
    ("207", "Music Studio", '\n"appid" "207"', False),
    ("207 /test", "Music Studio", "", False),
    ("9999999999", "Music Studio", "", False),
])
def test_installed_game_requires_bound_numeric_manifest(windows, monkeypatch, appid, folder, addition, valid):
    import io
    source = f'"appid" "{appid}"\n"name" "My Music Studio"\n"installdir" "{folder}"{addition}'
    monkeypatch.setattr(meta.os, "path", SimpleNamespace(isdir=lambda _: True), raising=False)
    monkeypatch.setattr(meta, "_regular_file", lambda p: p.endswith(r"\appmanifest_207.acf"))
    monkeypatch.setattr(meta, "open", lambda *_: io.BytesIO(source.encode()), raising=False)
    root = r"D:\Library\steamapps\common\Music Studio"
    assert meta._installed_title(root, "207") == ("My Music Studio" if valid else "")
    assert not meta._installed_title(r"D:\Other\Music Studio", "207")
    for raw in ("207 /play", "207 ../../", "-1", "0", "9999999999"):
        assert not meta._installed_title(root, raw)
