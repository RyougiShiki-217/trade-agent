#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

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

export TRADE_AGENT_DATA_DIR="${TRADE_AGENT_DATA_DIR:-$ROOT_DIR/data}"
cd "$ROOT_DIR/backend"
exec python3 -m app.main "$@"
