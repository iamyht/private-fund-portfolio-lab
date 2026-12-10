$ErrorActionPreference = "Stop"

$Root = "D:\mysw\" + [char]0x79C1 + [char]0x52DF + [char]0x6392 + [char]0x6392
$Python = "C:\Python315\python.exe"
$Pythonw = "C:\Python315\pythonw.exe"
$Database = Join-Path $Root "data\portfolio_system\private_fund_analysis.db"
$Url = "http://127.0.0.1:8766"

function Test-Service {
    try {
        $response = Invoke-WebRequest -UseBasicParsing -TimeoutSec 2 -Uri "$Url/api/health"
        return $response.StatusCode -eq 200
    } catch {
        return $false
    }
}

try {
    if (-not (Test-Path -LiteralPath $Root)) {
        throw "Project directory not found: $Root"
    }
    if (-not (Test-Path -LiteralPath $Python)) {
        throw "Python not found: $Python"
    }
    if (-not (Test-Path -LiteralPath $Pythonw)) {
        throw "pythonw not found: $Pythonw"
    }

    Set-Location -LiteralPath $Root

    if (-not (Test-Service)) {
        if (-not (Test-Path -LiteralPath $Database)) {
            Write-Host "Unified database not found. Building it for the first time..." -ForegroundColor Cyan
            & $Python -m portfolio_system.integrate --build
            if ($LASTEXITCODE -ne 0) {
                throw "Database build failed."
            }

            Write-Host "Computing product and portfolio metrics..." -ForegroundColor Cyan
            & $Python -m portfolio_system.analytics compute
            if ($LASTEXITCODE -ne 0) {
                throw "Metric computation failed."
            }
        }

        Write-Host "Starting the private-fund portfolio system..." -ForegroundColor Cyan
        Start-Process `
            -FilePath $Pythonw `
            -ArgumentList @("-m", "portfolio_system.server", "--host", "127.0.0.1", "--port", "8766") `
            -WorkingDirectory $Root `
            -WindowStyle Hidden

        $ready = $false
        for ($i = 0; $i -lt 30; $i++) {
            Start-Sleep -Milliseconds 500
            if (Test-Service) {
                $ready = $true
                break
            }
        }
        if (-not $ready) {
            throw "Service startup timed out. Check whether port 8766 is already in use."
        }
    }

    Write-Host "Service is ready. Opening the browser..." -ForegroundColor Green
    Start-Process $Url
    exit 0
} catch {
    Write-Host ""
    Write-Host "[ERROR] $($_.Exception.Message)" -ForegroundColor Red
    Write-Host "Check the project directory, Python environment, and port availability."
    Read-Host "Press Enter to exit"
    exit 1
}
