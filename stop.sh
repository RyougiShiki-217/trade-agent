#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DATA_DIR="${TRADE_AGENT_DATA_DIR:-$ROOT_DIR/data}"
PID_FILE="$DATA_DIR/.server.pid"
PORT_FILE="$DATA_DIR/.active_port"

for arg in "$@"; do
  case "$arg" in
    -h|--help)
      echo "用法: ./stop.sh"
      echo "  优雅停止后台 trade-agent 守护进程：阻塞等待所有未结束的 AI 推理与网络请求完成后再退出（不会强制 kill）"
      exit 0
      ;;
    *)
      echo "未知参数: $arg (停止时强制阻塞等待所有在途任务结束，不支持强制强杀)" >&2
      exit 1
      ;;
  esac
done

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
  rm -f "$PID_FILE" "$PORT_FILE"
  echo "trade-agent 当前未在运行（已清理残留状态文件）"
  exit 0
fi

# Send SIGTERM and block indefinitely until all in-flight AI/network tasks drain and exit cleanly
for pid in "${PIDS[@]}"; do
  kill -TERM "$pid" 2>/dev/null || true
done

ALIVE=("${PIDS[@]}")
WAIT_TICKS=0
while true; do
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
  WAIT_TICKS=$((WAIT_TICKS + 1))
  if ((WAIT_TICKS % 25 == 0)); then
    ELAPSED_SEC=$((WAIT_TICKS / 5))
    echo "正在等待未结束的 AI 推理 / 网络请求执行完毕后再停止... (已等待 ${ELAPSED_SEC}s, PID: ${ALIVE[*]})"
  fi
  sleep 0.2
done

rm -f "$PID_FILE" "$PORT_FILE"
echo "trade-agent 已停止 (PID: ${PIDS[*]})"
