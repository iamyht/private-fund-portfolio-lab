$ErrorActionPreference = "Stop"
$python = "C:\Python315\python.exe"
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $root

if (-not (Test-Path "data\portfolio_system\private_fund_analysis.db")) {
    & $python -m portfolio_system.integrate --build
    & $python -m portfolio_system.analytics compute
}

& $python -m portfolio_system.server --host 127.0.0.1 --port 8766

