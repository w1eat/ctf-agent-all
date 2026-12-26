param(
    [string]$BindHost = "127.0.0.1",
    [int]$Port = 8787
)

$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

if (-not (Test-Path "frontend/dist/index.html")) {
    Write-Host "[CTF-Agent] 首次启动，正在构建前端控制台..." -ForegroundColor Cyan
    Push-Location frontend
    npm install --no-audit --no-fund
    npm run build
    Pop-Location
}

Write-Host "[CTF-Agent] 启动 Web UI 控制台: http://${BindHost}:${Port}" -ForegroundColor Green
uv run --no-sync python -m backend.web --host $BindHost --port $Port --open-browser
