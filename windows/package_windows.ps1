# Build a self-contained, audited Windows 10/11 x64 portable zip + self-extracting Setup.exe on Windows.
# Compatible with stock Windows PowerShell 5.1 (powershell.exe) and PowerShell 7+ (pwsh).
[CmdletBinding()]
param(
    [string]$ZipName = $(if ($env:SKYDIVE_WIN_ZIP_NAME) { $env:SKYDIVE_WIN_ZIP_NAME } else { "MiniSkydive-Windows-x64.zip" }),
    [string]$ExeName = $(if ($env:SKYDIVE_WIN_EXE_NAME) { $env:SKYDIVE_WIN_EXE_NAME } else { "MiniSkydive-Windows-x64-Setup.exe" }),
    [string]$BuildCache = $(if ($env:SKYDIVE_BUILD_CACHE) { $env:SKYDIVE_BUILD_CACHE } else { Join-Path $HOME ".cache\miniskydive-build" }),
    [string]$Proxy = $(if ($env:SKYDIVE_BUILD_PROXY) { $env:SKYDIVE_BUILD_PROXY } else { $env:HTTPS_PROXY }),
    [switch]$SkipSenseVoice
)

$ErrorActionPreference = "Stop"
$Root = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$OutDir = Join-Path $Root "dist"
$ZipPath = Join-Path $OutDir $ZipName
$ExePath = Join-Path $OutDir $ExeName

$UvVersion = "0.14.0"
$UvZipName = "uv-x86_64-pc-windows-msvc.zip"
$UvZipSha256 = "4599e5fcab7f4eb1c1524c2ead0a95f825971b5d32015cdc22477193b4b7e27f"
$UvZipUrl = "https://github.com/astral-sh/uv/releases/download/$UvVersion/$UvZipName"

$SileroVersion = "6.3"
$SileroSha256 = "f6f4407b41e05e277e7f5cfd9b9ae957b1dfe763c6076a934734c0b448e09b31"

$SenseRepo = "csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17"
$SenseRev = "2365baeacb507f821a0c8120fcee3d484dba7a07"
$SenseFiles = @(
    @{ Name = "tokens.txt"; Sha256 = "f449eb28dc567533d7fa59be34e2abca8784f771850c78a47fb731a31429a1dc" },
    @{ Name = "model.int8.onnx"; Sha256 = "c71f0ce00bec95b07744e116345e33d8cbbe08cef896382cf907bf4b51a2cd51" }
)

function Get-Sha256([string]$Path) {
    return (Get-FileHash -Algorithm SHA256 -LiteralPath $Path).Hash.ToLowerInvariant()
}

function Test-Sha256File([string]$Path, [string]$ExpectedSha) {
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) { return $false }
    if ((Get-Item -LiteralPath $Path).Length -le 0) { return $false }
    return ((Get-Sha256 $Path) -eq $ExpectedSha.ToLowerInvariant())
}

function Get-VerifiedDownload([string[]]$Urls, [string]$Destination, [string]$ExpectedSha, [string]$Label) {
    if (Test-Sha256File $Destination $ExpectedSha) {
        Write-Host "[cache] $Label verified: $Destination"
        return
    }
    $parent = Split-Path -Parent $Destination
    New-Item -ItemType Directory -Force -Path $parent | Out-Null
    if (Test-Path -LiteralPath $Destination) { Remove-Item -LiteralPath $Destination -Force }
    $part = "$Destination.part"
    $curl = (Get-Command curl.exe -ErrorAction Stop).Source
    $proxyModes = @()
    if ($Proxy) { $proxyModes += $Proxy }
    $proxyModes += ""
    foreach ($u in $Urls) {
        foreach ($px in $proxyModes) {
            Write-Host "==> Fetching $Label from $u" + $(if ($px) { " via $px" } else { " (direct)" })
            if (Test-Path -LiteralPath $part) { Remove-Item -LiteralPath $part -Force }
            $cargs = @("-fSL", "--connect-timeout", "10", "--max-time", "900", "--retry", "1", "-sS")
            if ($px) { $cargs += @("-x", $px) }
            $cargs += @("-o", $part, $u)
            & $curl @cargs
            if ($LASTEXITCODE -eq 0 -and (Test-Sha256File $part $ExpectedSha)) {
                Move-Item -LiteralPath $part -Destination $Destination -Force
                Write-Host "[OK] $Label SHA-256 verified."
                return
            }
            if (Test-Path -LiteralPath $part) { Remove-Item -LiteralPath $part -Force }
            Write-Warning "$Label download/hash verification failed for $u"
        }
    }
    throw "All verified download attempts failed for $Label"
}

function Copy-CleanTree([string]$Src, [string]$Dst) {
    New-Item -ItemType Directory -Force -Path $Dst | Out-Null
    & robocopy.exe $Src $Dst /E /XD __pycache__ .pytest_cache .ruff_cache /XF *.pyc *.pyo /NFL /NDL /NJH /NJS /NP | Out-Null
    if ($LASTEXITCODE -ge 8) { throw "robocopy failed ($LASTEXITCODE): $Src -> $Dst" }
}

function Write-Utf8NoBom([string]$Path, [string]$Content) {
    [IO.File]::WriteAllText($Path, $Content, (New-Object Text.UTF8Encoding($false)))
}

$goCmd = Get-Command go.exe -ErrorAction SilentlyContinue
if (-not $goCmd -and (Test-Path -LiteralPath "C:\Program Files\Go\bin\go.exe")) { $goCmd = Get-Item -LiteralPath "C:\Program Files\Go\bin\go.exe" }
if (-not $goCmd) { throw "Go toolchain not found in PATH or C:\Program Files\Go\bin\go.exe" }
$GoExe = if ($goCmd.Source) { $goCmd.Source } else { $goCmd.FullName }

$BuildPy = $null
foreach ($cand in @((Join-Path $Root ".venv\Scripts\python.exe"), (Join-Path $Root ".venv\bin\python"))) {
    if (Test-Path -LiteralPath $cand -PathType Leaf) { $BuildPy = $cand; break }
}
if (-not $BuildPy) { throw "Build venv Python not found (.venv); create .venv with pillow, mss and silero-vad first." }
$env:PYTHONPATH = Join-Path $Root "src"

$LockSrc = Join-Path $Root "windows\requirements-windows.lock"
if (-not (Test-Path -LiteralPath $LockSrc -PathType Leaf)) { throw "Missing dependency lock: $LockSrc" }

New-Item -ItemType Directory -Force -Path $OutDir | Out-Null
New-Item -ItemType Directory -Force -Path $BuildCache | Out-Null
$Stage = Join-Path $env:TEMP ("miniskydive-win-" + [guid]::NewGuid().ToString("N"))
$Pkg = Join-Path $Stage "MiniSkydive-Windows"
$PayloadZip = Join-Path $Root "windows\launcher\cmd\installer\payload.zip"

try {
    New-Item -ItemType Directory -Force -Path $Pkg, (Join-Path $Pkg "assets"), (Join-Path $Pkg "models\sensevoice"), (Join-Path $Pkg "runtime"), (Join-Path $Pkg "windows") | Out-Null

    # 1. Clean source + license/readme + pinned dependency lock (never .env.local / runs / caches).
    foreach ($f in @("pyproject.toml", "config.toml", "LICENSE", "README.md", "README.zh-CN.md")) {
        $srcFile = Join-Path $Root $f
        if (Test-Path -LiteralPath $srcFile -PathType Leaf) { Copy-Item -LiteralPath $srcFile -Destination (Join-Path $Pkg $f) -Force }
    }
    Copy-CleanTree (Join-Path $Root "src") (Join-Path $Pkg "src")
    Copy-CleanTree (Join-Path $Root "plugin") (Join-Path $Pkg "plugin")
    foreach ($w in @("miniskydive_win.py", "ui_i18n.py", "ui_theme.py", "ui_glass.py", "ui_components.py", "install_windows.bat", "start_windows.bat")) {
        Copy-Item -LiteralPath (Join-Path $Root ("windows\" + $w)) -Destination (Join-Path $Pkg ("windows\" + $w)) -Force
    }
    Copy-Item -LiteralPath (Join-Path $Root "windows\build_exe.bat") -Destination (Join-Path $Pkg "build_exe.bat") -Force
    Copy-Item -LiteralPath $LockSrc -Destination (Join-Path $Pkg "runtime\requirements-windows.lock") -Force
    if (Test-Path -LiteralPath (Join-Path $Root "assets\logo.png")) {
        Copy-Item -LiteralPath (Join-Path $Root "assets\logo.png") -Destination (Join-Path $Pkg "assets\logo.png") -Force
    }

    # 2. Pinned uv 0.14.0 verified by official SHA-256 (versioned cache, never mutable latest).
    $uvCacheDir = Join-Path $BuildCache ("uv\" + $UvVersion)
    $uvZip = Join-Path $uvCacheDir $UvZipName
    Get-VerifiedDownload -Urls @($UvZipUrl) -Destination $uvZip -ExpectedSha $UvZipSha256 -Label "uv $UvVersion"
    Expand-Archive -LiteralPath $uvZip -DestinationPath (Join-Path $Pkg "runtime") -Force
    $UvExe = Join-Path $Pkg "runtime\uv.exe"
    if (-not (Test-Path -LiteralPath $UvExe -PathType Leaf)) { throw "uv.exe missing after extracting verified archive" }
    $uvVerOut = (& $UvExe --version) -join " "
    if ($uvVerOut -notmatch [regex]::Escape($UvVersion)) { throw "Unexpected bundled uv version: $uvVerOut" }
    Write-Host "[OK] Bundled uv verified: $uvVerOut"

    # 3. SenseVoice-Small int8 pinned revision + official LFS SHA-256.
    $bundleSense = ($env:SKYDIVE_BUNDLE_SENSEVOICE -ne "0") -and (-not $SkipSenseVoice)
    if ($bundleSense) {
        $svCache = Join-Path $BuildCache ("sensevoice\" + $SenseRev)
        foreach ($sf in $SenseFiles) {
            $fn = $sf["Name"]
            $cached = Join-Path $svCache $fn
            $urls = @("https://hf-mirror.com/$SenseRepo/resolve/$SenseRev/$fn", "https://huggingface.co/$SenseRepo/resolve/$SenseRev/$fn")
            Get-VerifiedDownload -Urls $urls -Destination $cached -ExpectedSha $sf["Sha256"] -Label "SenseVoice $fn"
            Copy-Item -LiteralPath $cached -Destination (Join-Path $Pkg ("models\sensevoice\" + $fn)) -Force
        }
    }

    # 4. Silero VAD ONNX verified hash (pin silero-vad 6.3 --no-deps if needed).
    $locateCode = "from skydive_agent.audio.vad import _locate_silero_onnx; print(_locate_silero_onnx())"
    $sileroPath = ((& $BuildPy -c $locateCode 2>$null) | Select-Object -Last 1)
    if ($LASTEXITCODE -ne 0 -or -not $sileroPath -or -not (Test-Sha256File $sileroPath $SileroSha256)) {
        Write-Host "[..] Installing pinned silero-vad==$SileroVersion (--no-deps) into build venv..."
        $env:UV_INDEX_URL = "https://pypi.tuna.tsinghua.edu.cn/simple"
        & $UvExe pip install --python $BuildPy --no-deps "silero-vad==$SileroVersion"
        if ($LASTEXITCODE -ne 0) { throw "Failed to install pinned silero-vad" }
        $sileroPath = ((& $BuildPy -c $locateCode 2>$null) | Select-Object -Last 1)
    }
    if (-not (Test-Sha256File $sileroPath $SileroSha256)) { throw "Silero ONNX SHA-256 verification failed" }
    Copy-Item -LiteralPath $sileroPath -Destination (Join-Path $Pkg "models\silero_vad.onnx") -Force

    # 5. Multi-size application icon via Pillow.
$iconPy = @'
import sys
from pathlib import Path
from PIL import Image, ImageDraw
root, out_ico = Path(sys.argv[1]), Path(sys.argv[2])
icns = root / "app" / "Resources" / "AppIcon.icns"
im = None
if icns.is_file():
    try:
        im = Image.open(icns).convert("RGBA")
    except Exception:
        im = None
if im is None:
    im = Image.new("RGBA", (256, 256), (17, 24, 39, 255))
    d = ImageDraw.Draw(im)
    d.rounded_rectangle([16, 16, 240, 240], radius=56, fill=(15, 23, 42, 255), outline=(56, 189, 248, 255), width=8)
    d.ellipse([68, 68, 188, 188], fill=(56, 189, 248, 255))
im.save(out_ico, format="ICO", sizes=[(256, 256), (128, 128), (64, 64), (48, 48), (32, 32), (16, 16)])
'@
    $iconScript = Join-Path $Stage "make_icon.py"
    Write-Utf8NoBom $iconScript $iconPy
    & $BuildPy $iconScript $Root (Join-Path $Pkg "assets\MiniSkydive.ico")
    if ($LASTEXITCODE -ne 0) { throw "Icon generation failed" }

    # 6. Hardened self-contained runtime bootstrapper (PowerShell 5.1 compatible).
$bootstrapPs1 = @'
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root

$UvVersion = "0.14.0"
$UvZipSha256 = "4599e5fcab7f4eb1c1524c2ead0a95f825971b5d32015cdc22477193b4b7e27f"
$VenvDir = Join-Path $Root ".venv"
$VenvPy = Join-Path $VenvDir "Scripts\python.exe"
$ReadyStamp = Join-Path $VenvDir ".miniskydive_win_ready_v2"
$SrcDir = Join-Path $Root "src"
$LockFile = Join-Path $Root "runtime\requirements-windows.lock"
$RunsDir = Join-Path $Root "runs"
New-Item -ItemType Directory -Force -Path $RunsDir | Out-Null

$AppSupport = Join-Path $env:LOCALAPPDATA "MiniSkydive\models"
New-Item -ItemType Directory -Force -Path $AppSupport | Out-Null
$BundledVad = Join-Path $Root "models\silero_vad.onnx"
$DestVad = Join-Path $AppSupport "silero_vad.onnx"
if ((Test-Path -LiteralPath $BundledVad) -and -not (Test-Path -LiteralPath $DestVad)) {
    Copy-Item -LiteralPath $BundledVad -Destination $DestVad -Force
}

$env:PYTHONPATH = $SrcDir
if ((Test-Path -LiteralPath $ReadyStamp) -and (Test-Path -LiteralPath $VenvPy)) {
    & $VenvPy -c "import skydive_agent, uvicorn, starlette, httpx, PIL, mss, onnxruntime, sherpa_onnx" 2>$null
    if ($LASTEXITCODE -eq 0) { exit 0 }
    Remove-Item -LiteralPath $ReadyStamp -Force -ErrorAction SilentlyContinue
}
if (-not (Test-Path -LiteralPath $LockFile -PathType Leaf)) { throw "Missing locked dependency file: $LockFile" }

Write-Host "==> MiniSkydive first-launch setup (locked wheels, verified offline models)..." -ForegroundColor Cyan

$UvCmd = $null
$BundledUv = Join-Path $Root "runtime\uv.exe"
if (Test-Path -LiteralPath $BundledUv -PathType Leaf) {
    $UvCmd = $BundledUv
} else {
    $sysUv = Get-Command uv.exe -ErrorAction SilentlyContinue
    if ($sysUv) { $UvCmd = $sysUv.Source }
}
if (-not $UvCmd) {
    Write-Host "[..] Downloading pinned uv $UvVersion from official GitHub release..."
    $uvZip = Join-Path $env:TEMP ("miniskydive-uv-" + $UvVersion + ".zip")
    $uvPart = "$uvZip.part"
    $uvUrl = "https://github.com/astral-sh/uv/releases/download/$UvVersion/uv-x86_64-pc-windows-msvc.zip"
    & curl.exe -fSL --connect-timeout 10 --max-time 300 --retry 2 -sS -o $uvPart $uvUrl
    if ($LASTEXITCODE -ne 0) { throw "uv download failed (curl exit $LASTEXITCODE)" }
    $actualUvSha = (Get-FileHash -Algorithm SHA256 -LiteralPath $uvPart).Hash.ToLowerInvariant()
    if ($actualUvSha -ne $UvZipSha256) { Remove-Item -LiteralPath $uvPart -Force; throw "uv SHA-256 mismatch: $actualUvSha" }
    Expand-Archive -LiteralPath $uvPart -DestinationPath (Join-Path $Root "runtime") -Force
    Remove-Item -LiteralPath $uvPart -Force -ErrorAction SilentlyContinue
    $UvCmd = $BundledUv
}

$SysPyExe = $null
$probes = @(
    @{ Cmd = "py"; Prefix = @("-3.12") },
    @{ Cmd = "py"; Prefix = @("-3.11") },
    @{ Cmd = "python"; Prefix = @() }
)
$probeCode = "import os, sys, venv; exe=sys.executable or ''; ok=(sys.version_info >= (3,11)) and ('WindowsApps' not in exe) and os.path.isdir(os.path.join(sys.base_prefix, 'Lib')); print(exe if ok else '')"
foreach ($p in $probes) {
    if (-not (Get-Command $p.Cmd -ErrorAction SilentlyContinue)) { continue }
    try {
        $pargs = @($p.Prefix) + @("-c", $probeCode)
        $out = & $p.Cmd @pargs 2>$null
        if ($LASTEXITCODE -eq 0 -and $out) {
            $candidate = ($out | Select-Object -Last 1).Trim()
            if ($candidate -and (Test-Path -LiteralPath $candidate -PathType Leaf)) { $SysPyExe = $candidate; break }
        }
    } catch {}
}

$pySelectors = @()
if ($SysPyExe) { $pySelectors += $SysPyExe }
$pySelectors += "3.11"
$pySelectors += "3.12"

$indexCandidates = @()
if ($env:SKYDIVE_PIP_INDEX_URL) { $indexCandidates += $env:SKYDIVE_PIP_INDEX_URL }
$indexCandidates += "https://pypi.tuna.tsinghua.edu.cn/simple"
$indexCandidates += "https://pypi.org/simple"

$env:UV_HTTP_TIMEOUT = "60"
$installed = $false
foreach ($sel in $pySelectors) {
    if ($installed) { break }
    if (Test-Path -LiteralPath $VenvDir) {
        if ($VenvDir -ne (Join-Path $Root ".venv")) { throw "Unexpected venv path: $VenvDir" }
        Remove-Item -LiteralPath $VenvDir -Recurse -Force
    }
    Write-Host "[..] Creating isolated Python environment ($sel)..."
    & $UvCmd venv --python $sel $VenvDir
    if (($LASTEXITCODE -ne 0) -or -not (Test-Path -LiteralPath $VenvPy -PathType Leaf)) { continue }
    foreach ($idx in $indexCandidates) {
        Write-Host "[..] Installing locked binary wheels from $idx"
        $env:UV_DEFAULT_INDEX = $idx
        & $UvCmd pip install --python $VenvPy --only-binary=:all: -r $LockFile
        if ($LASTEXITCODE -eq 0) { $installed = $true; break }
    }
}
if (-not $installed) { throw "Locked binary wheel installation failed for all Python/index candidates." }

$env:PYTHONPATH = $SrcDir
$verifyCode = "import sys, pathlib; from skydive_agent.audio.vad import make_vad; from skydive_agent.config import load_config; root=pathlib.Path(sys.argv[1]); v=make_vad(load_config(str(root/'config.toml')).vad); import skydive_agent, uvicorn, starlette, httpx, PIL, mss, onnxruntime, sherpa_onnx; print('MINISKYDIVE_RUNTIME_VERIFIED', v.backend_name)"
$verifyOut = (& $VenvPy -c $verifyCode $Root 2>&1) -join "`n"
if (($LASTEXITCODE -ne 0) -or ($verifyOut -notmatch "MINISKYDIVE_RUNTIME_VERIFIED")) {
    throw "MiniSkydive runtime import/VAD verification failed:`n$verifyOut"
}
[IO.File]::WriteAllText($ReadyStamp, (Get-Date).ToUniversalTime().ToString("o"), (New-Object Text.UTF8Encoding($false)))
Write-Host "[OK] MiniSkydive runtime ready (locked wheels + bundled offline models)." -ForegroundColor Green
'@
    Write-Utf8NoBom (Join-Path $Pkg "runtime\bootstrap.ps1") $bootstrapPs1

    # 7. Convenience launchers / shortcut helpers (no .vbs files).
$shortcutBat = @'
@echo off
setlocal
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -Command "$root = (Get-Location).Path; $sh = New-Object -ComObject WScript.Shell; $desktop = $sh.SpecialFolders('Desktop'); $lnk = $sh.CreateShortcut((Join-Path $desktop 'MiniSkydive.lnk')); $exe = Join-Path $root 'MiniSkydive.exe'; if (Test-Path $exe) { $lnk.TargetPath = $exe } else { $lnk.TargetPath = (Join-Path $root 'windows\start_windows.bat') }; $lnk.WorkingDirectory = $root; $lnk.IconLocation = (Join-Path $root 'assets\MiniSkydive.ico') + ',0'; $lnk.Description = 'MiniSkydive — Real-Time Voice & Vision Desktop + Phone Agent'; $lnk.Save()"
echo [OK] Desktop shortcut "MiniSkydive" created!
timeout /t 2 >nul
'@
    Write-Utf8NoBom (Join-Path $Pkg "Create Desktop Shortcut.bat") $shortcutBat

$phoneBat = @'
@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
    powershell -NoProfile -ExecutionPolicy Bypass -File "runtime\bootstrap.ps1"
)
start "MiniSkydive-Brain-Phone" /min ".venv\Scripts\python.exe" -m skydive_agent.cli serve --config config.toml --target android --live --port 8790
timeout /t 2 /nobreak >nul
start "" "http://127.0.0.1:8790/phone"
".venv\Scripts\pythonw.exe" windows\miniskydive_win.py --url ws://127.0.0.1:8790/v1/session
'@
    Write-Utf8NoBom (Join-Path $Pkg "Start Phone Mode (Android ADB).bat") $phoneBat

$quickTxt = @'
MiniSkydive for Windows 10/11 & Android Phone
=============================================

1. Double-click "MiniSkydive.exe" to launch MiniSkydive.
   - Runtime dependencies are pinned in runtime/requirements-windows.lock and installed as binary wheels only.
   - Local SenseVoice-Small and Silero VAD models are pre-bundled and SHA-256 verified.
   - Local API binds 127.0.0.1 only (no login; non-loopback bind refused unless --allow-remote).
   - Click "Create Desktop Shortcut.bat" anytime to create a Desktop shortcut.
2. Click the gear button on the bottom Floating Bar to configure HTTP VLM / OpenAI Realtime / Gemini Live and API Token.
3. To control an Android phone over ADB, run "Start Phone Mode (Android ADB).bat" or switch target in Settings.
4. See BUILD-MANIFEST.json for per-file SHA-256 hashes of this package.
'@
    Write-Utf8NoBom (Join-Path $Pkg "Quick Start (Windows & Phone).txt") $quickTxt

    # Convert staged Windows scripts/root docs to CRLF (never model *.txt vocabularies).
$crlfPy = @'
import sys
from pathlib import Path
pkg = Path(sys.argv[1])
for ext in ("*.bat", "*.ps1"):
    for p in pkg.rglob(ext):
        p.write_bytes(p.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n"))
for p in pkg.glob("*.txt"):
    p.write_bytes(p.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n"))
'@
    $crlfScript = Join-Path $Stage "to_crlf.py"
    Write-Utf8NoBom $crlfScript $crlfPy
    & $BuildPy $crlfScript $Pkg
    if ($LASTEXITCODE -ne 0) { throw "CRLF conversion failed" }

    # 8. Build native Windows GUI launcher.
    Write-Host "==> Building MiniSkydive.exe (Go windowsgui, CGO_ENABLED=0)..."
    Push-Location (Join-Path $Root "windows\launcher")
    try {
        $env:CGO_ENABLED = "0"
        $env:GOOS = "windows"
        $env:GOARCH = "amd64"
        & $GoExe build -trimpath -ldflags="-s -w -H=windowsgui" -o (Join-Path $Pkg "MiniSkydive.exe") ./cmd/launcher
        if ($LASTEXITCODE -ne 0) { throw "Go launcher build failed" }
    } finally { Pop-Location }

    # 9. Per-file SHA-256 manifest + deterministic zip.
$zipPy = @'
import hashlib, json, shutil, sys, zipfile
from pathlib import Path

pkg, zip_path, meta_path = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3])
meta = json.loads(meta_path.read_text(encoding="utf-8"))

def sha256_file(p):
    h = hashlib.sha256()
    with p.open("rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk: break
            h.update(chunk)
    return h.hexdigest()

all_files = [p for p in sorted(pkg.rglob("*"), key=lambda x: x.as_posix()) if p.is_file() and p.name != "BUILD-MANIFEST.json"]
entries = {}
for p in all_files:
    rel = p.relative_to(pkg).as_posix()
    entries[rel] = {"sha256": sha256_file(p), "size": p.stat().st_size}
manifest = dict(meta)
manifest["file_count"] = len(entries)
manifest["files"] = entries
(pkg / "BUILD-MANIFEST.json").write_bytes((json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8"))

if zip_path.exists(): zip_path.unlink()
with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
    packed = sorted(pkg.rglob("*"), key=lambda x: x.as_posix())
    for p in packed:
        if not p.is_file(): continue
        rel = p.relative_to(pkg).as_posix()
        arc = "MiniSkydive-Windows/" + rel
        if arc.startswith("/") or ".." in arc.split("/"): raise RuntimeError("Unsafe arcname: " + arc)
        zi = zipfile.ZipInfo(arc, date_time=(2026, 1, 1, 0, 0, 0))
        zi.compress_type = zipfile.ZIP_DEFLATED
        zi.external_attr = (0o644 & 0xFFFF) << 16
        with p.open("rb") as src, zf.open(zi, "w") as dst:
            shutil.copyfileobj(src, dst, 1024 * 1024)

with zipfile.ZipFile(zip_path) as zf:
    assert zf.testzip() is None
    names = zf.namelist()
    assert not any(".env.local" in n or "/.venv/" in n or "/runs/" in n for n in names), "secret/cache leaked into zip"
print("ZIP_OK files=" + str(len(names)) + " bytes=" + str(zip_path.stat().st_size))
'@
$meta = [ordered]@{
    schema_version = 1
    product = "MiniSkydive"
    version = "0.2.1"
    git_commit = ((& git -C $Root rev-parse HEAD) | Select-Object -First 1)
    build_time_utc = (Get-Date).ToUniversalTime().ToString("o")
    builder = "windows/package_windows.ps1 (audited rebuild)"
    uv_version = $UvVersion
    python_lock_entries = (Get-Content -LiteralPath $LockSrc | Where-Object { $_ -match "^[A-Za-z0-9_.-]+==" }).Count
    models = [ordered]@{
        "models/silero_vad.onnx" = $SileroSha256
    }
}
if ($bundleSense) {
    $meta["models"]["models/sensevoice/model.int8.onnx"] = $SenseFiles[1]["Sha256"]
    $meta["models"]["models/sensevoice/tokens.txt"] = $SenseFiles[0]["Sha256"]
}
$metaPath = Join-Path $Stage "manifest-meta.json"
Write-Utf8NoBom $metaPath ($meta | ConvertTo-Json -Depth 6)
$zipScript = Join-Path $Stage "make_zip.py"
Write-Utf8NoBom $zipScript $zipPy
& $BuildPy $zipScript $Pkg $ZipPath $metaPath
if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $ZipPath -PathType Leaf)) { throw "Deterministic zip build failed" }

    # 10. Embed zip in native Setup.exe and run real extraction + manifest verification.
    Write-Host "==> Building Setup.exe with embedded payload..."
    Copy-Item -LiteralPath $ZipPath -Destination $PayloadZip -Force
    Push-Location (Join-Path $Root "windows\launcher")
    try {
        $env:CGO_ENABLED = "0"
        $env:GOOS = "windows"
        $env:GOARCH = "amd64"
        & $GoExe build -tags embed_payload -trimpath -ldflags="-s -w" -o $ExePath ./cmd/installer
        if ($LASTEXITCODE -ne 0) { throw "Setup.exe build failed" }
    } finally {
        Pop-Location
        if (Test-Path -LiteralPath $PayloadZip) { Remove-Item -LiteralPath $PayloadZip -Force }
    }

    $VerifyDir = Join-Path $Stage "verify_extract"
    & $ExePath --extract-to $VerifyDir
    if ($LASTEXITCODE -ne 0) { throw "Setup.exe extraction smoke test failed" }
$verifyPy = @'
import hashlib, json, sys
from pathlib import Path
root = Path(sys.argv[1])
m = json.loads((root / "BUILD-MANIFEST.json").read_text(encoding="utf-8"))
for rel, info in m["files"].items():
    p = root / rel
    assert p.is_file(), "missing extracted file: " + rel
    h = hashlib.sha256()
    with p.open("rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk: break
            h.update(chunk)
    assert h.hexdigest() == info["sha256"], "hash mismatch: " + rel
assert (root / "MiniSkydive.exe").is_file()
assert (root / "LICENSE").is_file()
assert (root / "models" / "silero_vad.onnx").is_file()
print("EXTRACTED_MANIFEST_VERIFIED files=" + str(len(m["files"])))
'@
$verifyScript = Join-Path $Stage "verify_manifest.py"
Write-Utf8NoBom $verifyScript $verifyPy
& $BuildPy $verifyScript $VerifyDir
if ($LASTEXITCODE -ne 0) { throw "Extracted manifest verification failed" }

    $zipSha = Get-Sha256 $ZipPath
    $exeSha = Get-Sha256 $ExePath
    $sumsPath = Join-Path $OutDir "SHA256SUMS.txt"
    Write-Utf8NoBom $sumsPath ("$zipSha  $ZipName`n$exeSha  $ExeName`n")
    Write-Host "==> Windows portable zip ready: $ZipPath"
    Write-Host "    SHA-256: $zipSha"
    Write-Host "==> Windows standalone Setup.exe ready: $ExePath"
    Write-Host "    SHA-256: $exeSha"
} finally {
    if (Test-Path -LiteralPath $PayloadZip) { Remove-Item -LiteralPath $PayloadZip -Force -ErrorAction SilentlyContinue }
    if (Test-Path -LiteralPath $Stage) {
        $fullStage = [IO.Path]::GetFullPath($Stage)
        $tempRoot = [IO.Path]::GetFullPath($env:TEMP)
        if ($fullStage.StartsWith($tempRoot) -and (Split-Path -Leaf $fullStage).StartsWith("miniskydive-win-")) {
            Remove-Item -LiteralPath $fullStage -Recurse -Force -ErrorAction SilentlyContinue
        }
    }
}
