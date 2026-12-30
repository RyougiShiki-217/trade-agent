#!/usr/bin/env bash
set -euo pipefail

INSTALL_DIR="${INSTALL_DIR:-/opt/trade-agent}"
REPO="${GITHUB_REPO:-RyougiShiki-217/trade-agent}"
TAG="${TRADE_AGENT_TAG:-latest}"
USE_VENV="${USE_VENV:-1}"
USE_SYSTEMD="${USE_SYSTEMD:-auto}"
FROM_FILE=""

usage() {
  cat <<EOF
用法: ./deploy/install.sh [选项]
或:   curl -fsSL https://raw.githubusercontent.com/${REPO}/main/deploy/install.sh | bash

环境变量 / 选项:
  --dir DIR            安装目录（默认: ${INSTALL_DIR}，也可设 INSTALL_DIR）
  --repo OWNER/REPO    GitHub 仓库（默认: ${REPO}，也可设 GITHUB_REPO）
  --tag TAG            Release 标签（默认: ${TAG}，也可设 TRADE_AGENT_TAG）
  --from-file PATH     使用本地预编译 tar.gz 包（跳过下载）
  --use-venv 0|1       是否创建独立 .venv（默认: ${USE_VENV}）
  --systemd 0|1|auto   是否安装并启用 systemd 服务（默认: ${USE_SYSTEMD}）
  -h, --help           显示本帮助

私有仓库请先设置环境变量:
  export GITHUB_TOKEN=ghp_xxxxxxxx
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dir)
      INSTALL_DIR="$2"; shift 2 ;;
    --repo)
      REPO="$2"; shift 2 ;;
    --tag)
      TAG="$2"; shift 2 ;;
    --from-file)
      FROM_FILE="$2"; shift 2 ;;
    --use-venv)
      USE_VENV="$2"; shift 2 ;;
    --systemd)
      USE_SYSTEMD="$2"; shift 2 ;;
    -h|--help)
      usage; exit 0 ;;
    *)
      echo "未知选项: $1" >&2; usage; exit 1 ;;
  esac
done

for cmd in python3 tar curl; do
  if ! command -v "$cmd" >/dev/null 2>&1; then
    echo "缺少必要命令: ${cmd}，请先安装后重试。" >&2
    exit 1
  fi
done

if ! python3 -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)'; then
  echo "需要 Python >= 3.11，当前版本: $(python3 --version)" >&2
  exit 1
fi

if [[ "$USE_VENV" -eq 1 ]]; then
  if ! python3 -c 'import venv' >/dev/null 2>&1; then
    echo "当前 Python 缺少 venv 模块，请先执行: sudo apt install -y python3-venv（或传入 --use-venv 0）" >&2
    exit 1
  fi
fi

SCRIPT_DIR=""
if [[ -n "${BASH_SOURCE[0]:-}" && -f "${BASH_SOURCE[0]}" ]]; then
  SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
fi

TMP_DIR="$(mktemp -d -t trade_agent_inst_XXXXXX)"
trap 'rm -rf "$TMP_DIR"' EXIT

UPG_SCRIPT=""
if [[ -n "$SCRIPT_DIR" && -f "$SCRIPT_DIR/upgrade.sh" ]]; then
  UPG_SCRIPT="$SCRIPT_DIR/upgrade.sh"
else
  UPG_SCRIPT="$TMP_DIR/upgrade.sh"
  echo "正在获取 upgrade.sh..."
  if [[ -n "${GITHUB_TOKEN:-}" ]]; then
    curl -fsSL \
      -H "Authorization: Bearer ${GITHUB_TOKEN}" \
      "https://raw.githubusercontent.com/${REPO}/main/deploy/upgrade.sh" \
      -o "$UPG_SCRIPT"
  else
    curl -fsSL "https://raw.githubusercontent.com/${REPO}/main/deploy/upgrade.sh" -o "$UPG_SCRIPT"
  fi
  chmod +x "$UPG_SCRIPT"
fi

mkdir -p "$INSTALL_DIR"
UPG_ARGS=(--dir "$INSTALL_DIR" --repo "$REPO" --tag "$TAG" --use-venv "$USE_VENV" --no-start)
if [[ -n "$FROM_FILE" ]]; then
  UPG_ARGS+=(--from-file "$FROM_FILE")
fi
bash "$UPG_SCRIPT" "${UPG_ARGS[@]}"

PYTHON_BIN="python3"
if [[ "$USE_VENV" -eq 1 && -x "$INSTALL_DIR/.venv/bin/python3" ]]; then
  PYTHON_BIN="$INSTALL_DIR/.venv/bin/python3"
else
  PYTHON_BIN="$(command -v python3)"
fi

should_systemd=0
if [[ "$USE_SYSTEMD" == "1" ]]; then
  should_systemd=1
elif [[ "$USE_SYSTEMD" == "auto" ]]; then
  if [[ "$(id -u)" -eq 0 ]] && command -v systemctl >/dev/null 2>&1 && [[ -d /run/systemd/system ]]; then
    should_systemd=1
  fi
fi

if [[ "$should_systemd" -eq 1 ]]; then
  TEMPLATE="$INSTALL_DIR/deploy/trade-agent.service"
  if [[ ! -f "$TEMPLATE" ]]; then
    echo "警告: 未找到 systemd 模板 $TEMPLATE，回退为 start.sh 守护启动" >&2
    "$INSTALL_DIR/start.sh"
  else
    if [[ -n "${TRADE_AGENT_USER:-}" ]]; then
      RUN_USER="$TRADE_AGENT_USER"
    elif [[ -n "${SUDO_USER:-}" && "$SUDO_USER" != "root" ]]; then
      RUN_USER="$SUDO_USER"
    else
      RUN_USER="$(id -un)"
    fi
    RUN_UID="$(id -u "$RUN_USER" 2>/dev/null || echo 0)"
    RUN_HOME="$(getent passwd "$RUN_USER" 2>/dev/null | cut -d: -f6 || true)"
    if [[ -z "$RUN_HOME" ]]; then
      if [[ "$RUN_USER" == "root" ]]; then
        RUN_HOME="/root"
      else
        RUN_HOME="/home/${RUN_USER}"
      fi
    fi
    if [[ "$(id -u)" -eq 0 && "$RUN_USER" != "root" ]]; then
      chown -R "${RUN_USER}:${RUN_USER}" "$INSTALL_DIR" 2>/dev/null || chown -R "$RUN_USER" "$INSTALL_DIR"
    fi
    if command -v loginctl >/dev/null 2>&1; then
      loginctl enable-linger "$RUN_USER" >/dev/null 2>&1 || true
    fi
    UNIT_FILE="/etc/systemd/system/trade-agent.service"
    sed \
      -e "s|__INSTALL_DIR__|${INSTALL_DIR}|g" \
      -e "s|__PYTHON_BIN__|${PYTHON_BIN}|g" \
      -e "s|__RUN_USER__|${RUN_USER}|g" \
      -e "s|__RUN_UID__|${RUN_UID}|g" \
      -e "s|__RUN_HOME__|${RUN_HOME}|g" \
      "$TEMPLATE" > "$UNIT_FILE"
    systemctl daemon-reload
    systemctl enable --now trade-agent.service
    echo "已安装并启动 systemd 服务: trade-agent.service (User=${RUN_USER}, UID=${RUN_UID})"
  fi
else
  "$INSTALL_DIR/start.sh"
fi

active_port="8000"
for ((i = 0; i < 40; i++)); do
  if [[ -f "$INSTALL_DIR/data/.active_port" ]]; then
    val="$(tr -d '[:space:]' < "$INSTALL_DIR/data/.active_port" 2>/dev/null || true)"
    if [[ "$val" =~ ^[0-9]+$ ]]; then
      active_port="$val"
      break
    fi
  fi
  sleep 0.25
done

cat <<EOF

====================================================================
trade-agent 安装完成!
  安装目录: ${INSTALL_DIR}
  本地监听: http://127.0.0.1:${active_port}
  数据目录: ${INSTALL_DIR}/data（后续升级不会覆盖）

下一步:
  1. 配置 HTTPS 反向代理（推荐 Caddy）:
       your-domain.com {
           reverse_proxy 127.0.0.1:${active_port}
       }
  2. 打开浏览器访问控制台，直接完成首次管理员密码设置。
  3. 后续一键升级:
       ${INSTALL_DIR}/deploy/upgrade.sh
     回滚到指定版本:
       ${INSTALL_DIR}/deploy/upgrade.sh v0.1.0
  4. 常用命令:
       systemctl status trade-agent      # 查看状态（如启用了 systemd）
       journalctl -u trade-agent -f      # 查看日志（如启用了 systemd）
       ${INSTALL_DIR}/stop.sh            # 优雅停止（非 systemd 模式）
====================================================================
EOF
