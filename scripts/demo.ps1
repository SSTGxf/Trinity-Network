# Compatibility entry point. start.cmd avoids PowerShell execution-policy issues.
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
Push-Location $Root
try {
    if (Get-Command py.exe -ErrorAction SilentlyContinue) {
        & py.exe -3 -m trinity demo @args
    } elseif (Get-Command python.exe -ErrorAction SilentlyContinue) {
        & python.exe -m trinity demo @args
    } else {
        throw "Install Python 3.10 or newer first."
    }
    exit $LASTEXITCODE
} finally { Pop-Location }
