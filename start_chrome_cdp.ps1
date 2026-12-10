param(
    [int]$Port = 9222
)

$ErrorActionPreference = "Stop"
$chromeCandidates = @(
    "C:\Program Files\Google\Chrome\Application\chrome.exe",
    "C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    "C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
)
$browser = $chromeCandidates | Where-Object { Test-Path -LiteralPath $_ } |
    Select-Object -First 1
if (-not $browser) {
    throw "未找到 Chrome/Edge，请手动指定浏览器路径。"
}

$profile = Join-Path $PSScriptRoot ".chrome-cdp-profile"
New-Item -ItemType Directory -Force -Path $profile | Out-Null
$arguments = @(
    "--remote-debugging-port=$Port",
    "--user-data-dir=$profile",
    "--no-first-run",
    "--no-default-browser-check",
    "https://dc.simuwang.com/smph/a0"
)
Start-Process -FilePath $browser -ArgumentList $arguments

Write-Host "Chrome 已打开。请手工使用手机号/密码登录并完成认证。"
Write-Host "完成后执行："
Write-Host ".\.venv\Scripts\python.exe browser_crawl.py crawl --cdp-url http://127.0.0.1:$Port --delay 2"
