# Build the KuroCat-derived pet runtime for MiniSkydive.
# This script builds upstream KuroCat at a pinned commit; it does not use KeyCat
# source code, character assets, or binaries.
param(
    [string]$Source = (Join-Path $env:LOCALAPPDATA 'MiniSkydive\KuroCat-src'),
    [string]$Output = (Join-Path $PSScriptRoot 'MiniSkydivePet.exe')
)
$ErrorActionPreference = 'Stop'
$revision = '2b1081afbb634d9a63bded53bd89a6b95b892764'
$repo = 'https://github.com/qianyiai/KuroCat.git'

foreach ($tool in @('git', 'npm', 'cargo')) {
    if (-not (Get-Command $tool -ErrorAction SilentlyContinue)) {
        throw "Missing build tool: $tool. Install Git, Node.js LTS and Rust stable MSVC, then reopen PowerShell."
    }
}

if (-not (Test-Path -LiteralPath $Source)) {
    git clone --no-checkout $repo $Source
    if ($LASTEXITCODE -ne 0) { throw 'KuroCat clone failed.' }
}
git -C $Source fetch --quiet origin $revision
if ($LASTEXITCODE -ne 0) { throw 'Could not fetch pinned KuroCat revision.' }
git -C $Source checkout --detach $revision
if ($LASTEXITCODE -ne 0) { throw 'Could not checkout pinned KuroCat revision.' }
$head = (git -C $Source rev-parse HEAD).Trim()
if ($LASTEXITCODE -ne 0 -or $head -ne $revision) {
    throw "Expected KuroCat revision $revision, got $head."
}

$configPath = Join-Path $Source 'src-tauri\tauri.conf.json'
$config = Get-Content -LiteralPath $configPath -Raw -Encoding UTF8 | ConvertFrom-Json
$config.productName = 'MiniSkydivePet'
$config.identifier = 'com.miniskydive.pet'
foreach ($window in $config.app.windows) { $window.title = 'MiniSkydive' }
$config.bundle.active = $false
$config | ConvertTo-Json -Depth 100 | Set-Content -LiteralPath $configPath -Encoding UTF8

Push-Location $Source
try {
    npm ci
    if ($LASTEXITCODE -ne 0) { throw 'npm ci failed.' }
    npm run tauri:build -- --no-bundle
    if ($LASTEXITCODE -ne 0) { throw 'KuroCat Tauri build failed.' }
} finally { Pop-Location }

$built = Join-Path $Source 'src-tauri\target\release\MiniSkydivePet.exe'
if (-not (Test-Path -LiteralPath $built)) {
    $built = Join-Path $Source 'src-tauri\target\release\KuroCat.exe'
}
if (-not (Test-Path -LiteralPath $built)) {
    throw 'Tauri build completed but the expected Windows executable was not found under src-tauri\target\release.'
}
New-Item -ItemType Directory -Force -Path (Split-Path -Parent $Output) | Out-Null
Copy-Item -LiteralPath $built -Destination $Output -Force
Copy-Item -LiteralPath (Join-Path $Source 'LICENSE') -Destination (Join-Path (Split-Path -Parent $Output) 'KUROCAT_LICENSE.txt') -Force
Copy-Item -LiteralPath (Join-Path $Source 'README.md') -Destination (Join-Path (Split-Path -Parent $Output) 'KUROCAT_UPSTREAM_README.md') -Force
Write-Host "Built KuroCat-derived MiniSkydive pet runtime: $Output"
Write-Host 'This is a standalone renderer build only; MiniSkydive IPC integration is the next step.'
