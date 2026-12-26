param(
    [Parameter(Mandatory=$true)][ValidateSet("host","worker","relay","mcp")][string]$Role,
    [Parameter(Mandatory=$true)][string]$Config
)
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$ResolvedConfig = (Resolve-Path $Config).Path
Push-Location $Root
try {
    if (Get-Command py -ErrorAction SilentlyContinue) {
        & py -3 -m trinity $Role --config $ResolvedConfig
    } elseif (Get-Command python -ErrorAction SilentlyContinue) {
        & python -m trinity $Role --config $ResolvedConfig
    } else { throw "Install Python 3.10 or newer first." }
    exit $LASTEXITCODE
} finally { Pop-Location }
