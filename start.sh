#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export PATH="${HOME:-/root}/.local/bin:/root/.local/bin:${HOME:-/root}/.bun/bin:/root/.bun/bin:$PATH"

if [[ ! -f "$ROOT_DIR/frontend/dist/index.html" ]] && command -v bun >/dev/null 2>&1; then
  echo "未检测到前端静态构建产物，正在使用 Bun 构建..."
  (cd "$ROOT_DIR/frontend" && bun install && bun run build)
fi

APP_ARGS=()
for arg in "$@"; do
  case "$arg" in
    -d|--daemon)
      # 兼容旧参数：当前项目仅支持守护进程模式启动
      ;;
    -h|--help)
      echo "用法: ./start.sh [--host HOST] [--port PORT]"
      echo "  仅支持后台守护进程模式启动（起始端口 8000 被占用时自动向后递增，日志写入 data/server.log）"
      exit 0
      ;;
    *)
      APP_ARGS+=("$arg")
      ;;
  esac
done

export TRADE_AGENT_DATA_DIR="${TRADE_AGENT_DATA_DIR:-$ROOT_DIR/data}"
mkdir -p "$TRADE_AGENT_DATA_DIR"
PID_FILE="$TRADE_AGENT_DATA_DIR/.server.pid"
PORT_FILE="$TRADE_AGENT_DATA_DIR/.active_port"

check_already_running() {
  if [[ -f "$PID_FILE" ]]; then
    local existing_pid=""
    existing_pid="$(tr -d '[:space:]' < "$PID_FILE" 2>/dev/null || true)"
    if [[ -n "$existing_pid" && "$existing_pid" =~ ^[0-9]+$ ]] && kill -0 "$existing_pid" 2>/dev/null; then
      local existing_cmd=""
      existing_cmd="$(ps -p "$existing_pid" -o args= 2>/dev/null || true)"
      if [[ "$existing_cmd" == *"app.main"* || "$existing_cmd" == *"uvicorn"* ]]; then
        local active_port=""
        active_port="$(tr -d '[:space:]' < "$PORT_FILE" 2>/dev/null || echo "?")"
        echo "trade-agent 已在运行 (PID: ${existing_pid}, 端口: ${active_port})"
        return 0
      fi
    fi
    rm -f "$PID_FILE" "$PORT_FILE"
  fi
  return 1
}

if check_already_running; then
  exit 0
fi

PYTHON_BIN="python3"
if [[ -x "$ROOT_DIR/.venv/bin/python3" ]]; then
  PYTHON_BIN="$ROOT_DIR/.venv/bin/python3"
fi

rm -f "$PORT_FILE"
cd "$ROOT_DIR/backend"
nohup "$PYTHON_BIN" -m app.main "${APP_ARGS[@]}" </dev/null >> "$TRADE_AGENT_DATA_DIR/server.log" 2>&1 &
new_pid=$!
echo "$new_pid" > "$PID_FILE"
chosen_port="?"
for ((i = 0; i < 100; i++)); do
  if ! kill -0 "$new_pid" 2>/dev/null; then
    echo "trade-agent 启动失败，请查看日志: $TRADE_AGENT_DATA_DIR/server.log" >&2
    rm -f "$PID_FILE" "$PORT_FILE"
    exit 1
  fi
  if [[ -f "$PORT_FILE" ]]; then
    val="$(tr -d '[:space:]' < "$PORT_FILE" 2>/dev/null || true)"
    if [[ "$val" =~ ^[0-9]+$ ]]; then
      chosen_port="$val"
      break
    fi
  fi
  sleep 0.1
done
echo "trade-agent 已在后台启动 (PID: ${new_pid}, 端口: ${chosen_port}, 日志: ${TRADE_AGENT_DATA_DIR}/server.log)"
exit 0
