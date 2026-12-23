$ErrorActionPreference = "Stop"

$ProjectRoot = Split-Path -Parent $PSScriptRoot
Push-Location $ProjectRoot
try {
    $SetupBuild = Join-Path $ProjectRoot "build\companion-setup"
    $Payload = Join-Path $SetupBuild "payload"
    & "$PSScriptRoot\build_companion_service.ps1" -DistDirectory $Payload `
        -WorkDirectory (Join-Path $SetupBuild "service") -SpecDirectory $SetupBuild

    python -m PyInstaller `
        --noconfirm `
        --clean `
        --onefile `
        --windowed `
        --uac-admin `
        --name DuckiesCompanionSetup `
        --workpath $SetupBuild `
        --specpath $SetupBuild `
        --icon (Join-Path $ProjectRoot "assets\duckies_companion.ico") `
        --paths src `
        --add-data "$Payload\DuckiesCompanionService.exe:." `
        companion_setup_main.py
    if ($LASTEXITCODE -ne 0) {
        throw "PyInstaller failed to build Duckies Companion Setup"
    }
}
finally {
    Pop-Location
}

Write-Host "Built dist\DuckiesCompanionSetup.exe"
