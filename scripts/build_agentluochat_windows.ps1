# AgentluoChat-Lite Windows one-directory build script.
# Run from anywhere:  .\scripts\build_agentluochat_windows.ps1
# Requires installed dependencies and PyInstaller in the active Python environment.
param([string]$Python = "python")
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root
if (-not (Test-Path "resources/song_pack/catalog.json")) {
    Write-Warning "resources/song_pack/catalog.json is missing; the build will have no singable segments."
}
$env:PYTHONPATH = (Join-Path $root "src")
$exe = Join-Path $root "dist\AgentluoChat-Lite\AgentluoChat-Lite.exe"
if (Test-Path -LiteralPath (Join-Path (Split-Path -Parent $exe) "data") -ErrorAction Stop) {
    throw "The output directory contains runtime data. Build in a clean checkout or use package_windows.py."
}
$previous = if (Test-Path -LiteralPath $exe -PathType Leaf) { (Get-Item -LiteralPath $exe).LastWriteTimeUtc }
# Chroma 1.x loads the local database and telemetry classes by name.
# PyOpenGL's hook handles its dynamic raw modules and bundled declarations.
& $Python -m PyInstaller --noconfirm --clean --windowed --name AgentluoChat-Lite `
    --collect-all live2d `
    --hidden-import chromadb.api.rust --hidden-import chromadb.telemetry.product.posthog `
    --add-data "resources;resources" `
    --hidden-import "agentluo_lite.__main__" `
    scripts/launch_agentluochat_lite.py
if ($LASTEXITCODE -ne 0) {
    exit $LASTEXITCODE
}
$artifact = Get-Item -LiteralPath $exe -ErrorAction Stop
if ($artifact.PSIsContainer -or $artifact.Length -eq 0 -or $artifact.LastWriteTimeUtc -eq $previous) {
    throw "PyInstaller did not produce a new executable."
}
Write-Host "Output: $exe"
Write-Host "resources are bundled under _internal\resources; runtime data is created next to the exe on first launch."
