#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DATA_DIR="${TRADE_AGENT_DATA_DIR:-$ROOT_DIR/data}"
PID_FILE="$DATA_DIR/.server.pid"
PORT_FILE="$DATA_DIR/.active_port"

DOCKER_MODE=0
FORCE_MODE=0
for arg in "$@"; do
  case "$arg" in
    --docker)
      DOCKER_MODE=1
      ;;
    -f|--force)
      FORCE_MODE=1
      ;;
    -h|--help)
      echo "用法: ./stop.sh [--docker] [-f|--force]"
      echo "  默认: 优雅停止本地 trade-agent 进程（保留交易所端已有持仓与止损单）"
      echo "  --docker: 执行 docker compose down 停止容器"
      echo "  -f/--force: 缩短等待超时至 2 秒后强制结束"
      exit 0
      ;;
    *)
      echo "未知参数: $arg (支持 --docker / -f / --force)" >&2
      exit 1
      ;;
  esac
done

if [[ "$DOCKER_MODE" -eq 1 ]]; then
  cd "$ROOT_DIR"
  docker compose down
  rm -f "$PID_FILE" "$PORT_FILE"
  echo "trade-agent Docker 容器已停止"
  exit 0
fi

# Collect unique matching local PIDs
declare -A SEEN_PIDS=()
PIDS=()

is_alive() {
  local pid="$1"
  if ! kill -0 "$pid" 2>/dev/null; then
    return 1
  fi
  if [[ -r "/proc/$pid/stat" ]]; then
    local state=""
    state="$(awk '{print $3}' "/proc/$pid/stat" 2>/dev/null || true)"
    if [[ "$state" == "Z" ]]; then
      return 1
    fi
  fi
  return 0
}

add_pid() {
  local pid="$1"
  if [[ -z "$pid" || ! "$pid" =~ ^[0-9]+$ ]]; then
    return
  fi
  if [[ -n "${SEEN_PIDS[$pid]:-}" ]]; then
    return
  fi
  if ! is_alive "$pid"; then
    return
  fi
  local cmdline=""
  cmdline="$(ps -p "$pid" -o args= 2>/dev/null || true)"
  if [[ "$cmdline" == *"app.main"* || "$cmdline" == *"uvicorn"* ]]; then
    SEEN_PIDS[$pid]=1
    PIDS+=("$pid")
  fi
}

# 1. Check .server.pid first
if [[ -f "$PID_FILE" ]]; then
  add_pid "$(tr -d '[:space:]' < "$PID_FILE" 2>/dev/null || true)"
fi

# 2. Scan running processes belonging to this repo directory
while read -r pid; do
  [[ -z "$pid" ]] && continue
  if [[ -L "/proc/$pid/cwd" ]]; then
    cwd="$(readlink -f "/proc/$pid/cwd" 2>/dev/null || true)"
    if [[ "$cwd" == "$ROOT_DIR"* ]]; then
      add_pid "$pid"
    fi
  else
    add_pid "$pid"
  fi
done < <(pgrep -f 'python.*-m app\.main|uvicorn.*app\.main:app' 2>/dev/null || true)

if [[ "${#PIDS[@]}" -eq 0 ]]; then
  # Fallback: check if Docker container named trade-agent is running
  if command -v docker >/dev/null 2>&1; then
    cid="$(docker ps -q -f "name=^trade-agent$" 2>/dev/null || true)"
    if [[ -n "$cid" ]]; then
      cd "$ROOT_DIR"
      docker compose down
      rm -f "$PID_FILE" "$PORT_FILE"
      echo "trade-agent Docker 容器已停止"
      exit 0
    fi
  fi
  rm -f "$PID_FILE" "$PORT_FILE"
  echo "trade-agent 当前未在运行（已清理残留状态文件）"
  exit 0
fi

# Send SIGTERM for graceful FastAPI lifespan & SQLite WAL shutdown
for pid in "${PIDS[@]}"; do
  kill -TERM "$pid" 2>/dev/null || true
done

if [[ "$FORCE_MODE" -eq 1 ]]; then
  MAX_STEPS=10   # 2s (10 * 0.2s)
else
  MAX_STEPS=75   # 15s (75 * 0.2s)
fi

ALIVE=("${PIDS[@]}")
for ((i = 0; i < MAX_STEPS; i++)); do
  NEXT_ALIVE=()
  for pid in "${ALIVE[@]}"; do
    if is_alive "$pid"; then
      NEXT_ALIVE+=("$pid")
    fi
  done
  ALIVE=("${NEXT_ALIVE[@]}")
  if [[ "${#ALIVE[@]}" -eq 0 ]]; then
    break
  fi
  sleep 0.2
done

if [[ "${#ALIVE[@]}" -gt 0 ]]; then
  echo "优雅停止超时，正在强制结束 PID: ${ALIVE[*]}"
  for pid in "${ALIVE[@]}"; do
    kill -KILL "$pid" 2>/dev/null || true
  done
  sleep 0.2
fi

rm -f "$PID_FILE" "$PORT_FILE"
echo "trade-agent 已停止 (PID: ${PIDS[*]})"
