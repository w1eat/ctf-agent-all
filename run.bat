@echo off
chcp 65001 >nul
setlocal EnableExtensions EnableDelayedExpansion

cd /d "%~dp0"

set "MODE=prod"
set "REBUILD=0"
set "OPEN_BROWSER=1"
set "EXTRA_ARGS="

:parse_args
if "%~1"=="" goto args_done
if /I "%~1"=="-h" goto show_help
if /I "%~1"=="--help" goto show_help
if /I "%~1"=="--dev" (
    set "MODE=dev"
    shift
    goto parse_args
)
if /I "%~1"=="--rebuild" (
    set "REBUILD=1"
    shift
    goto parse_args
)
if /I "%~1"=="--no-open" (
    set "OPEN_BROWSER=0"
    shift
    goto parse_args
)
if /I "%~1"=="--open-browser" (
    set "OPEN_BROWSER=1"
    shift
    goto parse_args
)
set "EXTRA_ARGS=!EXTRA_ARGS! "%~1""
shift
goto parse_args

:show_help
echo.
echo CTCO CTF-Agent One-Click Launcher (Windows)
echo.
echo Usage:
echo   run.bat [options]
echo.
echo Options:
echo   --dev                 Start backend (:8787) + Vite dev server (:5173)
echo   --rebuild             Force rebuild frontend/dist before launching
echo   --no-open             Do not automatically open the browser
echo   --port ^<PORT^>         Custom Web UI port (default: 8787)
echo   --host ^<HOST^>         Bind host (default: 127.0.0.1)
echo   --ui-token ^<TOKEN^>    Enable CTCO_UI_TOKEN access protection
echo   --allow-remote-exec   Allow run_shell/write_workspace_file on non-loopback host
echo   -h, --help            Show this help message
echo.
echo Examples:
echo   run.bat
echo   run.bat --port 9000
echo   run.bat --host 0.0.0.0 --ui-token my-secret-token
echo   run.bat --dev
echo.
exit /b 0

:args_done
echo ============================================================
echo   CTCO CTF-Agent Console Launcher
echo   Workspace: %CD%
echo ============================================================

:: 1. Resolve Python environment (.venv preferred, fallback to uv sync)
set "PY_EXE="
if exist ".venv\Scripts\python.exe" (
    set "PY_EXE=%CD%\.venv\Scripts\python.exe"
) else (
    where uv >nul 2>nul
    if errorlevel 1 (
        echo [ERROR] Neither .venv\Scripts\python.exe nor uv was found.
        echo         Please install uv ^(https://docs.astral.sh/uv/^) and run: uv sync
        goto fail_pause
    )
    echo [INFO] .venv not found, running "uv sync"...
    call uv sync
    if errorlevel 1 (
        echo [ERROR] "uv sync" failed.
        goto fail_pause
    )
    if exist ".venv\Scripts\python.exe" (
        set "PY_EXE=%CD%\.venv\Scripts\python.exe"
    ) else (
        echo [ERROR] .venv\Scripts\python.exe still missing after uv sync.
        goto fail_pause
    )
)

:: 2. Non-blocking Docker engine check
where docker >nul 2>nul
if errorlevel 1 (
    echo [WARN] docker CLI not found on PATH. Web UI will run, but Docker Solver requires Docker Desktop.
) else (
    docker info >nul 2>nul
    if errorlevel 1 (
        echo [WARN] Docker Engine is not running. Start Docker Desktop before launching Docker Solvers.
    ) else (
        echo [OK]   Docker Engine is running.
    )
)

:: 3. Dev mode: backend (:8787) + Vite dev server (:5173)
if /I "!MODE!"=="dev" (
    where npm >nul 2>nul
    if errorlevel 1 (
        echo [ERROR] npm is required for --dev mode. Please install Node.js ^(>= 18^).
        goto fail_pause
    )
    if not exist "frontend\node_modules" (
        echo [INFO] Installing frontend dependencies...
        pushd frontend
        call npm ci
        if errorlevel 1 call npm install
        if errorlevel 1 (
            popd
            echo [ERROR] Failed to install frontend dependencies.
            goto fail_pause
        )
        popd
    )
    echo [INFO] Starting Vite frontend dev server on http://127.0.0.1:5173 ...
    start "CTCO Frontend (Vite :5173)" cmd /k "cd /d "%CD%\frontend" && npm run dev"
    echo [INFO] Starting CTCO backend API on http://127.0.0.1:8787 ...
    "!PY_EXE!" -m backend.web !EXTRA_ARGS!
    exit /b !ERRORLEVEL!
)

:: 4. Production single-port mode: build frontend/dist if missing or outdated
set "NEED_BUILD=!REBUILD!"
if "!NEED_BUILD!"=="0" (
    "!PY_EXE!" -c "from pathlib import Path; import sys; d=Path('frontend/dist/index.html'); src=Path('frontend/src'); cfg=[Path('frontend/index.html'),Path('frontend/package.json'),Path('frontend/vite.config.ts')]; dm=d.stat().st_mtime if d.is_file() else 0; latest=max([p.stat().st_mtime for p in (list(src.rglob('*'))+cfg) if p.is_file()] or [0]); sys.exit(0 if (d.is_file() and dm >= latest) else 1)"
    if errorlevel 1 set "NEED_BUILD=1"
)

if "!NEED_BUILD!"=="1" (
    where npm >nul 2>nul
    if errorlevel 1 (
        echo [ERROR] frontend/dist needs to be built, but npm was not found.
        echo         Please install Node.js ^(>= 18^) and re-run run.bat.
        goto fail_pause
    )
    pushd frontend
    if not exist "node_modules" (
        echo [INFO] Installing frontend dependencies...
        call npm ci
        if errorlevel 1 call npm install
        if errorlevel 1 (
            popd
            echo [ERROR] Failed to install frontend dependencies.
            goto fail_pause
        )
    )
    echo [INFO] Building frontend production bundle ^(frontend/dist^)...
    call npm run build
    if errorlevel 1 (
        popd
        echo [ERROR] Frontend build failed.
        goto fail_pause
    )
    popd
    echo [OK]   Frontend bundle ready.
) else (
    echo [OK]   Frontend bundle is up to date.
)

:: 5. Launch CTCO Web UI & Coordinator control plane
set "BROWSER_FLAG="
if "!OPEN_BROWSER!"=="1" set "BROWSER_FLAG=--open-browser"

echo [INFO] Starting CTCO Web UI...
"!PY_EXE!" -m backend.web !BROWSER_FLAG! !EXTRA_ARGS!
set "EXIT_CODE=!ERRORLEVEL!"
if not "!EXIT_CODE!"=="0" (
    echo.
    echo [ERROR] CTCO Web UI exited with code !EXIT_CODE!.
    goto fail_pause
)
exit /b 0

:fail_pause
echo.
pause
exit /b 1
