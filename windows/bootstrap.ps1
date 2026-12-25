$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $Root
$Uv = Join-Path $PSScriptRoot "uv.exe"
$Venv = Join-Path $Root ".venv"
$Python = Join-Path $Venv "Scripts\python.exe"
$Stamp = Join-Path $Venv ".miniskydive_win_ready_v4"
$env:PYTHONPATH = Join-Path $Root "src"
if (!(Test-Path -LiteralPath $Python)) {
    # A machine-wide Conda interpreter can load conflicting native DLLs.
    & $Uv venv --managed-python --python 3.12.16 $Venv
    if ($LASTEXITCODE -ne 0) { throw "Could not provision Python 3.12. Check your connection." }
}
& $Uv pip install --python $Python -e $Root mss "onnxruntime==1.32.0" "sherpa-onnx==2.0.4"
if ($LASTEXITCODE -ne 0) { throw "Could not install Windows dependencies." }
& $Python -c "import uiautomation, tkinter, skydive_agent, uvicorn, starlette, httpx, PIL, sounddevice, onnxruntime, sherpa_onnx, mss, windows.companion, windows.miniskydive_win"
if ($LASTEXITCODE -ne 0) { throw "Windows runtime verification failed." }
Set-Content -LiteralPath $Stamp -Value (Get-Date -Format o)
