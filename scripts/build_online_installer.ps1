$ErrorActionPreference = "Stop"

$root = Split-Path -Parent $PSScriptRoot
$versionLine = Select-String -Path (Join-Path $root "pyproject.toml") -Pattern '^version = "([^"]+)"$'
if (-not $versionLine) {
    throw "Could not read version from pyproject.toml"
}
$version = $versionLine.Matches[0].Groups[1].Value

$releaseDir = Join-Path $root "release"
$stageDir = Join-Path $releaseDir "LocalSRT-OnlineInstaller-v$version"
$payloadDir = Join-Path $releaseDir "online-installer-payload\LocalSRT-source"
$payloadZip = Join-Path $stageDir "LocalSRT-source.zip"
$zipPath = Join-Path $releaseDir "LocalSRT-OnlineInstaller-v$version.zip"

New-Item -ItemType Directory -Force -Path $releaseDir | Out-Null
if (Test-Path $stageDir) {
    Remove-Item -Recurse -Force $stageDir
}
if (Test-Path (Split-Path -Parent $payloadDir)) {
    Remove-Item -Recurse -Force (Split-Path -Parent $payloadDir)
}
if (Test-Path $zipPath) {
    Remove-Item -Force $zipPath
}

New-Item -ItemType Directory -Force -Path $stageDir | Out-Null
New-Item -ItemType Directory -Force -Path $payloadDir | Out-Null
& (Join-Path $PSScriptRoot "build_worker_wheel.ps1") -OutDir $payloadDir
& (Join-Path $PSScriptRoot "build_mygo_windows.ps1") -Output (Join-Path $payloadDir "LocalSRT-MyGO.exe")
Compress-Archive -Path (Join-Path $payloadDir "*") -DestinationPath $payloadZip -CompressionLevel Optimal
Remove-Item -Recurse -Force (Split-Path -Parent $payloadDir)

Copy-Item -Force (Join-Path $root "packaging\online-installer\Install-LocalSRT.cmd") $stageDir
Copy-Item -Force (Join-Path $root "packaging\online-installer\Install-LocalSRT-Portable.cmd") $stageDir
Copy-Item -Force (Join-Path $root "packaging\online-installer\install_localsrt.py") $stageDir
Copy-Item -Force (Join-Path $root "packaging\online-installer\README.md") $stageDir

$uv = Get-Command uv -ErrorAction SilentlyContinue
if (-not $uv) {
    throw "uv was not found on PATH. Install uv to build the Windows installer."
}
Copy-Item -Force $uv.Source (Join-Path $stageDir "uv.exe")
$uvVersion = ((& $uv.Source --version) -split " ")[1]
foreach ($license in @("LICENSE-MIT", "LICENSE-APACHE")) {
    Invoke-WebRequest -UseBasicParsing -Uri "https://raw.githubusercontent.com/astral-sh/uv/$uvVersion/$license" -OutFile (Join-Path $stageDir "uv-$license")
}

Compress-Archive -Path (Join-Path $stageDir "*") -DestinationPath $zipPath -CompressionLevel Optimal
Write-Host "Created $zipPath"
