$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
Write-Output "=== compileall ==="
py -3 -m compileall -q div3 tests phase1 hostworker
if ($LASTEXITCODE -ne 0) { throw "compileall failed" }
Write-Output "=== phase1 vendored tests ==="
Push-Location phase1
py -3 -m unittest discover -s tests
if ($LASTEXITCODE -ne 0) { throw "phase1 tests failed" }
Pop-Location
Write-Output "=== phase2 tests ==="
py -3 -m unittest discover -s tests -v
if ($LASTEXITCODE -ne 0) { throw "phase2 tests failed" }
Write-Output "=== loopback demo ==="
$demoDir = Join-Path $env:TEMP "div3-demo-pc"
py -3 -m div3.demo $demoDir
if ($LASTEXITCODE -ne 0) { throw "demo failed" }
Write-Output "DIV3_PHASE2_PC_OK"
