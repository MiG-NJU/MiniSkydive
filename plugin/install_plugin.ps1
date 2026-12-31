param(
    [ValidateSet("antigravity", "codex", "claude", "all")]
    [string]$Mode = "all"
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$BundleSrc = Join-Path $Root "plugin\skydive-computer-use"
$McpBin = Join-Path $Root ".venv\Scripts\skydive-agent-mcp.exe"
$VenvPython = Join-Path $Root ".venv\Scripts\python.exe"
$SrcDir = Join-Path $Root "src"

$McpCommand = $null
$McpArgs = @()
$McpEnv = $null
if (Test-Path -LiteralPath $McpBin -PathType Leaf) {
    $McpCommand = $McpBin
} elseif (Test-Path -LiteralPath $VenvPython -PathType Leaf) {
    # Bootstrap installs locked wheels without console scripts; run module via venv Python with PYTHONPATH.
    $McpCommand = $VenvPython
    $McpArgs = @("-m", "skydive_agent.mcp_server")
    $McpEnv = @{ PYTHONPATH = $SrcDir }
} else {
    $cmd = Get-Command skydive-agent-mcp -ErrorAction SilentlyContinue
    if ($cmd) {
        $McpCommand = $cmd.Source
    } else {
        Write-Error "[ERR] MiniSkydive MCP runtime not found. Run runtime\bootstrap.ps1 or launch MiniSkydive.exe first."
        exit 1
    }
}

function Write-McpJson([string]$Path) {
    $server = [ordered]@{ command = $McpCommand; args = @($script:McpArgs) }
    if ($null -ne $script:McpEnv) { $server["env"] = $script:McpEnv }
    $doc = [ordered]@{ mcpServers = [ordered]@{ "skydive-computer-use" = $server } }
    $json = $doc | ConvertTo-Json -Depth 6
    # Write UTF-8 without BOM: Windows PowerShell 5.1 Set-Content -Encoding UTF8 adds a BOM that breaks JSON parsers.
    [System.IO.File]::WriteAllText($Path, $json.Replace("`r`n", "`n") + "`n", (New-Object System.Text.UTF8Encoding($false)))
}

function Install-Antigravity {
    $Dst = Join-Path $HOME ".gemini\config\plugins\skydive-computer-use"
    New-Item -ItemType Directory -Force -Path $Dst | Out-Null
    Copy-Item -Path (Join-Path $BundleSrc "*") -Destination $Dst -Recurse -Force
    $ConfigPath = Join-Path $Dst "mcp_config.json"
    Write-McpJson $ConfigPath
    Write-Host "[OK] Installed Antigravity plugin -> $Dst" -ForegroundColor Green
}

function Install-Codex {
    $Dst = Join-Path $HOME ".codex\skills\skydive-computer-use"
    New-Item -ItemType Directory -Force -Path $Dst | Out-Null
    Copy-Item -Path (Join-Path $BundleSrc "skills\skydive-computer-use\SKILL.md") -Destination (Join-Path $Dst "SKILL.md") -Force
    Write-Host "[OK] Installed Codex skill -> $Dst\SKILL.md" -ForegroundColor Green
}

function Install-Claude {
    $Dst = Join-Path $HOME ".claude\skills\skydive-computer-use"
    New-Item -ItemType Directory -Force -Path $Dst | Out-Null
    Copy-Item -Path (Join-Path $BundleSrc "skills\skydive-computer-use\SKILL.md") -Destination (Join-Path $Dst "SKILL.md") -Force
    Write-Host "[OK] Installed Claude / generic harness skill -> $Dst\SKILL.md" -ForegroundColor Green
}

switch ($Mode) {
    "antigravity" { Install-Antigravity }
    "codex"       { Install-Codex }
    "claude"      { Install-Claude }
    "all"         { Install-Antigravity; Install-Codex; Install-Claude }
}
