# Run in PowerShell 7 with Git, Python + Pillow, Node 22 and Rust stable MSVC.
# A fresh staging directory keeps upstream code out of the installed application.
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true
if ($PSVersionTable.PSVersion -lt [version]'7.4') { throw 'Use pwsh 7.4 or later' }
$revision = '2b1081afbb634d9a63bded53bd89a6b95b892764'
$stage = Join-Path ([IO.Path]::GetTempPath()) ('mini-kuro-' + [guid]::NewGuid().ToString('N'))
$icon = Resolve-Path "$PSScriptRoot/../../app/Resources/AppIcon.icns"
New-Item -Type Directory -Path $stage | Out-Null
Push-Location $stage
try {
    git init --quiet
    git remote add origin https://github.com/qianyiai/KuroCat.git
    git fetch --quiet --filter=blob:none --depth=1 origin $revision
    git sparse-checkout init --no-cone
    git sparse-checkout set --no-cone '/package.json' '/package-lock.json' '/LICENSE' '/locales/en-US.json' '/src-tauri/Cargo.lock' '/src/**/*.ts' '/src/**/*.json' '!/src/assets/*' '/src/assets/dafeiyu/' '!/src/audio.ts'
    git checkout --quiet --detach FETCH_HEAD
    if ((git rev-parse HEAD) -ne $revision) { throw 'Unexpected KuroCat revision' }
    npm.cmd ci --ignore-scripts --no-audit --no-fund
    New-Item -Type Directory -Path host,host/icons | Out-Null
    Copy-Item "$PSScriptRoot/pet.ts","$PSScriptRoot/pose.mjs","$PSScriptRoot/bundle.mjs" .
    Copy-Item "$PSScriptRoot/src","$PSScriptRoot/web" host -Recurse
    Copy-Item "$PSScriptRoot/Cargo.toml","$PSScriptRoot/build.rs","$PSScriptRoot/tauri.conf.json",src-tauri/Cargo.lock host
    python -c "import sys; from PIL import Image; Image.open(sys.argv[1]).convert('RGBA').save('host/icons/icon.ico')" $icon
    node bundle.mjs
    cargo build --release --manifest-path host/Cargo.toml
    python "$PSScriptRoot/notices.py"
    $out = Join-Path $PSScriptRoot 'out'
    New-Item -ItemType Directory -Force -Path $out | Out-Null
    Copy-Item host/target/release/miniskydive-kuro.exe "$out/MiniSkydiveKuro.exe"
    Copy-Item LICENSE "$out/KUROCAT_LICENSE.txt"
    Copy-Item node_modules/three/LICENSE "$out/THREE_LICENSE.txt"
    Get-Content -Raw -Encoding utf8 src/assets/dafeiyu/LICENSE-MIT.txt | Add-Content -Encoding utf8 "$out/KUROCAT_LICENSE.txt"
    Copy-Item THIRD_PARTY.txt,WEB_INPUTS.txt $out
} finally {
    Pop-Location
    if ((Split-Path -Parent (Resolve-Path $stage).Path) -eq [IO.Path]::GetTempPath().TrimEnd('\') -and
        (Split-Path -Leaf $stage) -match '^mini-kuro-[a-f0-9]{32}$') {
        Remove-Item -LiteralPath $stage -Recurse -Force
    }
}
