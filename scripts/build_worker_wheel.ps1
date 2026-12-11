param(
    [Parameter(Mandatory)]
    [string]$OutDir
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$uv = Get-Command uv -ErrorAction SilentlyContinue
if (-not $uv) {
    throw "uv was not found on PATH. Install uv to build the Windows installer."
}
$outPath = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($OutDir)
& $uv.Source --no-config build --wheel --python 3.12 --out-dir $outPath $root
if ($LASTEXITCODE -ne 0) {
    throw "Could not build the Local SRT worker wheel."
}
foreach ($pin in @("constraints.txt", "excludes.txt")) {
    Copy-Item -Force (Join-Path $root "packaging\$pin") (Join-Path $outPath $pin)
}
