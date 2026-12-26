@echo off
chcp 65001 >nul
cd /d "%~dp0"
if not exist "frontend\dist\index.html" (
    echo [CTF-Agent] 首次启动，正在构建前端界面...
    pushd frontend
    call npm install --no-audit --no-fund
    call npm run build
    popd
)
echo [CTF-Agent] 正在启动自主攻防 Web UI 控制台 (http://127.0.0.1:8787)...
uv run --no-sync python -m backend.web --host 127.0.0.1 --port 8787 --open-browser
pause
