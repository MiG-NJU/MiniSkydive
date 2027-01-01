"""Regression checks for the Windows build / install scripts."""
from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def _text(rel: str) -> str:
    return (REPO_ROOT / rel).read_text(encoding="utf-8")


def test_gitignore_covers_windows_and_arena_build_outputs():
    entries = {ln.strip() for ln in _text(".gitignore").splitlines()}
    for expected in ("windows/build/", "windows/*.spec", "/SkyDive-Arena.html", "dist/"):
        assert expected in entries, f".gitignore must ignore build artifact {expected!r}"


def test_build_exe_bat_aborts_on_failure_and_resolves_icon_in_both_layouts():
    bat = _text("windows/build_exe.bat")
    # Source checkout layout (windows/) and packaged zip layout (root/) both ship the icon at assets/.
    assert "--icon=assets\\MiniSkydive.ico" in bat
    assert "--icon=..\\assets\\MiniSkydive.ico" in bat
    # A failed pip install / PyInstaller run must exit non-zero instead of printing [OK].
    assert bat.count("if errorlevel 1") >= 2
    assert 'if not exist "dist\\MiniSkydive.exe"' in bat
    ok_index = bat.index("[OK] Standalone executable ready")
    assert "exit /b 1" in bat[:ok_index]


def test_install_windows_bat_checks_python_version_and_venv_creation():
    bat = _text("windows/install_windows.bat")
    assert "sys.version_info >= (3, 11)" in bat
    assert 'if not exist ".venv\\Scripts\\python.exe"' in bat


def test_package_windows_sh_preflights_toolchain():
    sh = _text("windows/package_windows.sh")
    preflight = sh[: sh.index("STAGE=")]
    assert "for tool in rsync zip unzip curl go" in preflight
    assert 'command -v "$tool"' in preflight
    assert ".venv/bin/python" in preflight


def test_package_windows_sh_delegates_to_native_powershell_on_windows():
    sh = _text("windows/package_windows.sh")
    assert "MINGW*|MSYS*|CYGWIN*" in sh
    assert "package_windows.ps1" in sh


def test_native_windows_packager_pins_integrity_and_locks_runtime_deps():
    ps1_path = REPO_ROOT / "windows" / "package_windows.ps1"
    raw = ps1_path.read_bytes()
    assert b"\r\n" not in raw, "repo script must use LF line endings"
    ps1 = raw.decode("utf-8")
    assert '$UvVersion = "0.14.0"' in ps1
    assert '$UvZipSha256 = "4599e5fcab7f4eb1c1524c2ead0a95f825971b5d32015cdc22477193b4b7e27f"' in ps1
    assert '$SileroSha256 = "f6f4407b41e05e277e7f5cfd9b9ae957b1dfe763c6076a934734c0b448e09b31"' in ps1
    assert '$SenseRev = "2365baeacb507f821a0c8120fcee3d484dba7a07"' in ps1
    assert "--only-binary=:all:" in ps1
    assert "-r $LockFile" in ps1
    assert '"LICENSE"' in ps1
    assert "BUILD-MANIFEST.json" in ps1
    for forbidden in ("Invoke-Expression", "gh-proxy.com", "/releases/latest/download"):
        assert forbidden not in ps1, f"unhardened construct still present: {forbidden}"


def test_windows_runtime_lock_is_exact_pins_without_dev_tools():
    lines = [
        ln.strip() for ln in _text("windows/requirements-windows.lock").splitlines()
        if ln.strip() and not ln.startswith("#")
    ]
    assert len(lines) >= 20
    assert all("==" in ln for ln in lines)
    names = {ln.split("==", 1)[0].lower().replace("_", "-") for ln in lines}
    assert "mss" in names and "pillow" in names and "httpx" in names
    assert "pytest" not in names and "pip-audit" not in names


def test_crlf_staging_does_not_corrupt_model_tokens_txt(tmp_path):
    import re
    import subprocess
    import sys

    ps1 = _text("windows/package_windows.ps1")
    sh = _text("windows/package_windows.sh")
    for script in (ps1, sh):
        assert 'for p in pkg.rglob("*.txt"):' not in script, "rglob('*.txt') corrupts model vocabulary tokens.txt"
        assert 'for p in pkg.glob("*.txt"):' in script

    # Execute the exact embedded Python CRLF snippet from package_windows.ps1 on a fixture tree.
    block = ps1.split("$crlfPy = @'", 1)[1].split("'@", 1)[0].strip("\n")
    script_py = tmp_path / "to_crlf.py"
    script_py.write_bytes(block.encode("utf-8"))
    fixture = tmp_path / "stage"
    (fixture / "models" / "sensevoice").mkdir(parents=True)
    token_bytes = b"<blk> 0\nhello 1\n"
    (fixture / "models" / "sensevoice" / "tokens.txt").write_bytes(token_bytes)
    (fixture / "Quick Start.txt").write_bytes(b"hello\nworld\n")
    (fixture / "runtime").mkdir()
    (fixture / "runtime" / "bootstrap.ps1").write_bytes(b"Write-Output 'ok'\n")

    subprocess.run([sys.executable, str(script_py), str(fixture)], check=True, timeout=20)
    assert (fixture / "models" / "sensevoice" / "tokens.txt").read_bytes() == token_bytes
    assert (fixture / "Quick Start.txt").read_bytes() == b"hello\r\nworld\r\n"
    assert (fixture / "runtime" / "bootstrap.ps1").read_bytes() == b"Write-Output 'ok'\r\n"


def test_install_plugin_ps1_writes_bomless_utf8_json():
    ps1 = _text("plugin/install_plugin.ps1")
    assert "UTF8Encoding($false)" in ps1
    assert 'Set-Content -Path (Join-Path $Dst "mcp_config.json")' not in ps1
    assert '"skydive_agent.mcp_server"' in ps1
    assert "PYTHONPATH" in ps1
