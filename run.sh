#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

MODE="prod"
REBUILD=0
OPEN_BROWSER=1
EXTRA_ARGS=()

show_help() {
  cat <<'EOF'

CTCO CTF-Agent One-Click Launcher (Linux / macOS / WSL)

Usage:
  ./run.sh [options]

Options:
  --dev                 Start backend (:8787) + Vite dev server (:5173)
  --rebuild             Force rebuild frontend/dist before launching
  --no-open             Do not automatically open the browser
  --port <PORT>         Custom Web UI port (default: 8787)
  --host <HOST>         Bind host (default: 127.0.0.1)
  --ui-token <TOKEN>    Enable CTCO_UI_TOKEN access protection
  --allow-remote-exec   Allow run_shell/write_workspace_file on non-loopback host
  -h, --help            Show this help message

Examples:
  ./run.sh
  ./run.sh --port 9000
  ./run.sh --host 0.0.0.0 --ui-token my-secret-token
  ./run.sh --dev

EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    -h|--help)
      show_help
      exit 0
      ;;
    --dev)
      MODE="dev"
      shift
      ;;
    --rebuild)
      REBUILD=1
      shift
      ;;
    --no-open)
      OPEN_BROWSER=0
      shift
      ;;
    --open-browser)
      OPEN_BROWSER=1
      shift
      ;;
    *)
      EXTRA_ARGS+=("$1")
      shift
      ;;
  esac
done

echo "============================================================"
echo "  CTCO CTF-Agent Console Launcher"
echo "  Workspace: $SCRIPT_DIR"
echo "============================================================"

# 1. Resolve Python environment (.venv preferred, fallback to uv sync)
PY_EXE=""
if [[ -x "$SCRIPT_DIR/.venv/bin/python" ]]; then
  PY_EXE="$SCRIPT_DIR/.venv/bin/python"
elif [[ -x "$SCRIPT_DIR/.venv/Scripts/python.exe" ]]; then
  PY_EXE="$SCRIPT_DIR/.venv/Scripts/python.exe"
elif command -v uv >/dev/null 2>&1; then
  echo '[INFO] .venv not found, running "uv sync"...'
  uv sync
  if [[ -x "$SCRIPT_DIR/.venv/bin/python" ]]; then
    PY_EXE="$SCRIPT_DIR/.venv/bin/python"
  elif [[ -x "$SCRIPT_DIR/.venv/Scripts/python.exe" ]]; then
    PY_EXE="$SCRIPT_DIR/.venv/Scripts/python.exe"
  fi
fi

if [[ -z "$PY_EXE" ]]; then
  echo "[ERROR] Neither .venv nor uv was found." >&2
  echo "        Please install uv (https://docs.astral.sh/uv/) and run: uv sync" >&2
  exit 1
fi

# 2. Non-blocking Docker engine check
if ! command -v docker >/dev/null 2>&1; then
  echo "[WARN] docker CLI not found on PATH. Web UI will run, but Docker Solver requires Docker."
elif ! docker info >/dev/null 2>&1; then
  echo "[WARN] Docker Engine is not running. Start Docker before launching Docker Solvers."
else
  echo "[OK]   Docker Engine is running."
fi

install_frontend_deps() {
  if [[ ! -d "$SCRIPT_DIR/frontend/node_modules" ]]; then
    echo "[INFO] Installing frontend dependencies..."
    (cd "$SCRIPT_DIR/frontend" && (npm ci || npm install))
  fi
}

# 3. Dev mode: backend (:8787) + Vite dev server (:5173)
if [[ "$MODE" == "dev" ]]; then
  if ! command -v npm >/dev/null 2>&1; then
    echo "[ERROR] npm is required for --dev mode. Please install Node.js (>= 18)." >&2
    exit 1
  fi
  install_frontend_deps

  echo "[INFO] Starting CTCO backend API on http://127.0.0.1:8787 ..."
  "$PY_EXE" -m backend.web "${EXTRA_ARGS[@]}" &
  BACKEND_PID=$!

  cleanup() {
    if kill -0 "$BACKEND_PID" >/dev/null 2>&1; then
      kill "$BACKEND_PID" >/dev/null 2>&1 || true
    fi
  }
  trap cleanup EXIT INT TERM

  echo "[INFO] Starting Vite frontend dev server on http://127.0.0.1:5173 ..."
  (cd "$SCRIPT_DIR/frontend" && npm run dev)
  exit $?
fi

# 4. Production single-port mode: build frontend/dist if missing or outdated
NEED_BUILD="$REBUILD"
if [[ "$NEED_BUILD" -eq 0 ]]; then
  if ! "$PY_EXE" -c "
from pathlib import Path
import sys
d = Path('frontend/dist/index.html')
src = Path('frontend/src')
cfg = [Path('frontend/index.html'), Path('frontend/package.json'), Path('frontend/vite.config.ts')]
dm = d.stat().st_mtime if d.is_file() else 0
latest = max([p.stat().st_mtime for p in (list(src.rglob('*')) + cfg) if p.is_file()] or [0])
sys.exit(0 if (d.is_file() and dm >= latest) else 1)
"; then
    NEED_BUILD=1
  fi
fi

if [[ "$NEED_BUILD" -eq 1 ]]; then
  if ! command -v npm >/dev/null 2>&1; then
    echo "[ERROR] frontend/dist needs to be built, but npm was not found." >&2
    echo "        Please install Node.js (>= 18) and re-run ./run.sh." >&2
    exit 1
  fi
  install_frontend_deps
  echo "[INFO] Building frontend production bundle (frontend/dist)..."
  (cd "$SCRIPT_DIR/frontend" && npm run build)
  echo "[OK]   Frontend bundle ready."
else
  echo "[OK]   Frontend bundle is up to date."
fi

# 5. Launch CTCO Web UI & Coordinator control plane
LAUNCH_ARGS=()
if [[ "$OPEN_BROWSER" -eq 1 ]]; then
  LAUNCH_ARGS+=("--open-browser")
fi
if [[ ${#EXTRA_ARGS[@]} -gt 0 ]]; then
  LAUNCH_ARGS+=("${EXTRA_ARGS[@]}")
fi

echo "[INFO] Starting CTCO Web UI..."
exec "$PY_EXE" -m backend.web "${LAUNCH_ARGS[@]}"
