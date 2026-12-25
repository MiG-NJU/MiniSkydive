param([switch]$Register)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$exe = Join-Path $root 'MiniSkydive.exe'
$manifest = Join-Path $root '.installed-files.json'
$key = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\MiniSkydive'
if (!(Test-Path -LiteralPath $manifest) -or (Test-Path -LiteralPath (Join-Path $root '.git'))) { throw 'Unknown installation' }
if ($Register) {
    $version = Get-Content -LiteralPath (Join-Path $root 'src\skydive_agent\__init__.py') -Raw
    if ($version -notmatch '__version__\s*=\s*"([0-9.]+)"') { throw 'Unknown version' }
    New-Item -Path $key -Force | Out-Null
    $values = @{
        DisplayName = 'MiniSkydive'
        DisplayVersion = $Matches[1]
        DisplayIcon = $exe
        InstallLocation = $root
        UninstallString = ('powershell.exe -NoProfile -ExecutionPolicy Bypass -File "' + $PSCommandPath + '"')
    }
    foreach ($name in $values.Keys) { Set-ItemProperty -LiteralPath $key -Name $name -Value $values[$name] }
    exit
}
Add-Type -AssemblyName System.Windows.Forms
if ((Get-ItemProperty -LiteralPath $key).InstallLocation -ne $root) { throw 'Installation mismatch' }
if ([Windows.Forms.MessageBox]::Show("Uninstall MiniSkydive from $root ? Settings, skills and history will be kept.", 'MiniSkydive', 'YesNo', 'Question', 'Button2') -ne 'Yes') { exit }
function Assert-LocalPath([string]$path) {
    $current = [IO.Path]::GetFullPath($path)
    if (!$current.StartsWith(($root + '\'), [StringComparison]::OrdinalIgnoreCase)) { throw 'Invalid path' }
    while ($current -ne $root) {
        if ((Test-Path -LiteralPath $current) -and ((Get-Item -Force -LiteralPath $current).Attributes -band [IO.FileAttributes]::ReparsePoint)) { throw 'Linked path' }
        $current = Split-Path -Parent $current
    }
}
try {
    foreach ($log in 'client.log','brain.log') {
        $path = Join-Path $root "runs\$log"
        if (Test-Path -LiteralPath $path) { [IO.File]::Open($path,'Open','ReadWrite','None').Dispose() }
    }
    $files = foreach ($name in (Get-Content -Raw -Encoding UTF8 -LiteralPath $manifest | ConvertFrom-Json)) {
        if ($name -eq "config.toml") { continue }
        $path = Join-Path $root $name
        Assert-LocalPath $path
        if (Test-Path -LiteralPath $path -PathType Leaf) { $path }
    }
    $venv = Join-Path $root '.venv'
    Assert-LocalPath $venv
    if ((Test-Path -LiteralPath (Join-Path $venv 'pyvenv.cfg')) -and
        (Get-ChildItem -LiteralPath $venv -Filter '.miniskydive_win_ready_v*' -File -Force)) {
        [IO.Directory]::Delete($venv, $true)
    }
    foreach ($file in $files) { if ($file -ne $PSCommandPath) { [IO.File]::Delete($file) } }
    $shell = New-Object -ComObject WScript.Shell
    foreach ($folder in 'Desktop','Programs') {
        $link = Join-Path $shell.SpecialFolders($folder) 'MiniSkydive.lnk'
        if ((Test-Path -LiteralPath $link) -and $shell.CreateShortcut($link).TargetPath -eq $exe) { [IO.File]::Delete($link) }
    }
    Remove-Item -LiteralPath $key
    [IO.File]::Delete($manifest)
    [IO.File]::Delete($PSCommandPath)
} catch {
    [Windows.Forms.MessageBox]::Show("Please exit MiniSkydive from the tray and retry. " + $_.Exception.Message, 'MiniSkydive')
    exit 1
}
