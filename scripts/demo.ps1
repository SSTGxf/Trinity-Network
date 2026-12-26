# Local simulation only; nothing is opened to your LAN.
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root
$Config = Join-Path $Root "trinity-config"
$Python = if (Get-Command py -ErrorAction SilentlyContinue) { "py" } else { "python" }
$Prefix = if ($Python -eq "py") { @("-3") } else { @() }
if (!(Test-Path (Join-Path $Config "host.json"))) {
    & $Python @Prefix -m trinity init $Config --loopback
    if ($LASTEXITCODE -ne 0) { throw "Configuration failed" }
}
$Children = @()
try {
    $Children += Start-Process $Python -ArgumentList ($Prefix + @("-m","trinity","host","--config","trinity-config/host.json")) -WorkingDirectory $Root -PassThru
    Start-Sleep -Seconds 1
    foreach ($Node in @("host","gateway","worker")) {
        $Children += Start-Process $Python -ArgumentList ($Prefix + @("-m","trinity","worker","--config","trinity-config/$Node-worker.json")) -WorkingDirectory $Root -PassThru
    }
    Start-Process "http://127.0.0.1:8765"
    Write-Host "Loopback demo: all three worker processes run on THIS computer."
    Write-Host "Read the token locally from trinity-config/control.json. Press Enter to stop demo."
    Read-Host
} finally {
    foreach ($Child in $Children) {
        if (!$Child.HasExited) { Stop-Process -Id $Child.Id -ErrorAction SilentlyContinue }
    }
}
