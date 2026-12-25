# Build a local-only MiniSkydive renderer using KeyCat Slim's existing Rust core.
# Requires Rust stable MSVC, Git, and the MSVC C++ build tools / Windows SDK.
param(
    [string]$Source = (Join-Path $env:LOCALAPPDATA 'MiniSkydive\KeyCatSlim-src')
)
$ErrorActionPreference = 'Stop'
$revision = 'b52d6b1ebc744d18151a687da21cbb0b6de9ee72'
$cargo = Get-Command cargo -ErrorAction SilentlyContinue
if (-not $cargo) {
    $cargoPath = Join-Path $env:USERPROFILE '.cargo\bin\cargo.exe'
    if (-not (Test-Path -LiteralPath $cargoPath)) {
        throw 'Rust stable MSVC is required. Install from https://rustup.rs/ then reopen PowerShell.'
    }
} else {
    $cargoPath = $cargo.Source
}
if (-not (Test-Path -LiteralPath $Source)) {
    git clone --no-checkout https://github.com/blycr/KeyCat_Slim.git $Source
    if ($LASTEXITCODE -ne 0) { throw 'KeyCat Slim clone failed.' }
    git -C $Source checkout --detach $revision
    if ($LASTEXITCODE -ne 0) { throw 'Pinned revision unavailable.' }
}
$head = git -C $Source rev-parse HEAD
if ($LASTEXITCODE -ne 0 -or $head.Trim() -ne $revision) {
    throw "Expected KeyCat Slim revision $revision; use a fresh dedicated source path."
}
$main = Join-Path $Source 'apps\windows\src\main.rs'
$agent = Join-Path $Source 'apps\windows\src\miniskydive_agent.rs'
$contents = [IO.File]::ReadAllText($main)
if (-not $contents.Contains('mod miniskydive_agent;')) {
    $old = "fn main() {"
    $entry = '    win_app::run();'
    if (-not $contents.Contains($entry)) { throw 'Unexpected KeyCat Slim entry point.' }
    $contents = $contents.Replace('mod audio;', "mod audio;`r`n#[cfg(windows)]`r`nmod miniskydive_agent;")
    $contents = $contents.Replace($entry, "    if std::env::args().any(|arg| arg == `"--miniskydive`") {`r`n        miniskydive_agent::run();`r`n    } else {`r`n        win_app::run();`r`n    }")
    [IO.File]::WriteAllText($main, $contents, [Text.UTF8Encoding]::new($false))
}
Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'miniskydive_agent.rs') -Destination $agent -Force
Push-Location $Source
try {
    & $cargoPath build --locked --release -p keycat-native
    if ($LASTEXITCODE -ne 0) { throw 'KeyCat Slim build failed; see compiler output.' }
} finally { Pop-Location }
$exe = Join-Path $Source 'target\release\KeyCat.exe'
if (-not (Test-Path -LiteralPath $exe)) { throw 'Build did not produce KeyCat.exe.' }
Copy-Item -LiteralPath $exe -Destination (Join-Path $PSScriptRoot 'MiniSkydivePet.exe') -Force
Copy-Item -LiteralPath (Join-Path $Source 'LICENSE') -Destination (Join-Path $PSScriptRoot 'KEYCAT_LICENSE.local.txt') -Force
Copy-Item -LiteralPath (Join-Path $Source 'NOTICE') -Destination (Join-Path $PSScriptRoot 'KEYCAT_NOTICE.local.txt') -Force
Write-Host 'Native cat built. Start MiniSkydive (or windows\preview.bat) to use it.'
