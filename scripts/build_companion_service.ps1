param(
    [string]$DistDirectory = "dist",
    [string]$WorkDirectory = "build",
    [string]$SpecDirectory = "."
)

$ErrorActionPreference = "Stop"

$ProjectRoot = Split-Path -Parent $PSScriptRoot
Push-Location $ProjectRoot
try {
    python -m PyInstaller `
        --noconfirm `
        --clean `
        --onefile `
        --console `
        --uac-admin `
        --name DuckiesCompanionService `
        --distpath $DistDirectory `
        --workpath $WorkDirectory `
        --specpath $SpecDirectory `
        --icon (Join-Path $ProjectRoot "assets\duckies_companion.ico") `
        --paths src `
        --hidden-import win32timezone `
        companion_service_main.py
    if ($LASTEXITCODE -ne 0) {
        throw "PyInstaller failed with exit code $LASTEXITCODE."
    }
}
finally {
    Pop-Location
}

Write-Host "Built $(Join-Path $DistDirectory 'DuckiesCompanionService.exe')"
