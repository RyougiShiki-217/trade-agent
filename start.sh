#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export PATH="${HOME:-/root}/.local/bin:/root/.local/bin:${HOME:-/root}/.bun/bin:/root/.bun/bin:$PATH"

if [[ "${1:-}" == "--docker" ]]; then
  shift
  START_PORT="${TRADE_AGENT_PORT:-8000}"
  MAX_TRIES="${TRADE_AGENT_MAX_PORT_TRIES:-100}"
  HOST_PORT="$(python3 - "$START_PORT" "$MAX_TRIES" <<'PY'
import socket, sys
start = int(sys.argv[1])
max_tries = int(sys.argv[2])
end = min(65535, start + max(1, max_tries) - 1)
for port in range(start, end + 1):
    busy = False
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as p4:
        p4.settimeout(0.08)
        if p4.connect_ex(("127.0.0.1", port)) == 0:
            busy = True
    if not busy:
        try:
            with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as p6:
                p6.settimeout(0.08)
                if p6.connect_ex(("::1", port, 0, 0)) == 0:
                    busy = True
        except OSError:
            pass
    if busy:
        continue
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        s.bind(("127.0.0.1", port))
        print(port)
        sys.exit(0)
    except OSError:
        continue
    finally:
        s.close()
sys.exit(f"No available host port in {start}..{end}")
PY
)"
  if [[ "$HOST_PORT" != "$START_PORT" ]]; then
    echo "宿主机端口 ${START_PORT} 已被占用，已自动切换至 ${HOST_PORT}"
  fi
  export TRADE_AGENT_HOST_PORT="$HOST_PORT"
  cd "$ROOT_DIR"
  docker compose up -d --build "$@"
  echo "trade-agent 已启动: http://127.0.0.1:${TRADE_AGENT_HOST_PORT}"
  exit 0
fi

if [[ ! -f "$ROOT_DIR/frontend/dist/index.html" ]] && command -v bun >/dev/null 2>&1; then
  echo "未检测到前端静态构建产物，正在使用 Bun 构建..."
  (cd "$ROOT_DIR/frontend" && bun install && bun run build)
fi

DAEMON_MODE=0
APP_ARGS=()
for arg in "$@"; do
  case "$arg" in
    -d|--daemon)
      DAEMON_MODE=1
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

if [[ "$DAEMON_MODE" -eq 1 ]]; then
  if check_already_running; then
    exit 0
  fi
  rm -f "$PORT_FILE"
  cd "$ROOT_DIR/backend"
  nohup python3 -m app.main "${APP_ARGS[@]}" >> "$TRADE_AGENT_DATA_DIR/server.log" 2>&1 &
  new_pid=$!
  echo "$new_pid" > "$PID_FILE"
  chosen_port="?"
  for ((i = 0; i < 50; i++)); do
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
fi

if check_already_running; then
  exit 1
fi

cd "$ROOT_DIR/backend"
exec python3 -m app.main "${APP_ARGS[@]}"
