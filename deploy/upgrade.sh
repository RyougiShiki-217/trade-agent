#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEFAULT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
if [[ ! -f "$DEFAULT_DIR/backend/app/main.py" ]]; then
  DEFAULT_DIR="/opt/trade-agent"
fi

INSTALL_DIR="${INSTALL_DIR:-$DEFAULT_DIR}"
REPO="${GITHUB_REPO:-RyougiShiki-217/trade-agent}"
TAG="${TRADE_AGENT_TAG:-latest}"
FROM_FILE=""
NO_PIP=0
NO_START=0
USE_VENV="${USE_VENV:-auto}"
ASSET_NAME="trade-agent-bundle.tar.gz"
SHA_NAME="trade-agent-bundle.tar.gz.sha256"

usage() {
  cat <<EOF
用法: ./deploy/upgrade.sh [TAG] [选项]

选项:
  --tag TAG            指定 Release 标签（默认: latest，回滚示例: v0.1.0）
  --dir DIR            安装目录（默认: ${INSTALL_DIR}）
  --repo OWNER/REPO    GitHub 仓库（默认: ${REPO}）
  --from-file PATH     使用本地预编译 tar.gz 包（跳过下载）
  --use-venv 0|1|auto  是否使用 .venv 虚拟环境（默认: auto）
  --no-pip             跳过 Python 依赖检查与安装
  --no-start           仅更新文件（不停止/不重启服务）
  -h, --help           显示本帮助

私有仓库请先设置环境变量:
  export GITHUB_TOKEN=ghp_xxxxxxxx
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --tag)
      TAG="$2"; shift 2 ;;
    --dir)
      INSTALL_DIR="$2"; shift 2 ;;
    --repo)
      REPO="$2"; shift 2 ;;
    --from-file)
      FROM_FILE="$2"; shift 2 ;;
    --use-venv)
      USE_VENV="$2"; shift 2 ;;
    --no-pip)
      NO_PIP=1; shift ;;
    --no-start)
      NO_START=1; shift ;;
    -h|--help)
      usage; exit 0 ;;
    -*)
      echo "未知选项: $1" >&2; usage; exit 1 ;;
    *)
      TAG="$1"; shift ;;
  esac
done

TMP_DIR="$(mktemp -d -t trade_agent_upg_XXXXXX)"
trap 'rm -rf "$TMP_DIR"' EXIT

TARBALL="$TMP_DIR/$ASSET_NAME"
SHAFILE="$TMP_DIR/$SHA_NAME"

download_asset_via_api() {
  local tag="$1"
  local asset="$2"
  local dest="$3"
  local api_url
  if [[ "$tag" == "latest" ]]; then
    api_url="https://api.github.com/repos/${REPO}/releases/latest"
  else
    api_url="https://api.github.com/repos/${REPO}/releases/tags/${tag}"
  fi
  local meta
  meta="$(curl -fsSL \
    -H "Authorization: Bearer ${GITHUB_TOKEN}" \
    -H "Accept: application/vnd.github+json" \
    "$api_url")"
  local asset_id
  asset_id="$(python3 -c '
import json, sys
data = json.load(sys.stdin)
target = sys.argv[1]
for a in data.get("assets", []):
    if a.get("name") == target:
        print(a["id"])
        break
' "$asset" <<< "$meta")"
  if [[ -z "$asset_id" ]]; then
    echo "未在 Release (${tag}) 中找到资源: ${asset}" >&2
    return 1
  fi
  curl -fsSL \
    -H "Authorization: Bearer ${GITHUB_TOKEN}" \
    -H "Accept: application/octet-stream" \
    "https://api.github.com/repos/${REPO}/releases/assets/${asset_id}" \
    -o "$dest"
}

download_bundle() {
  local base_url
  if [[ "$TAG" == "latest" ]]; then
    base_url="https://github.com/${REPO}/releases/latest/download"
  else
    base_url="https://github.com/${REPO}/releases/download/${TAG}"
  fi
  echo "正在下载 ${REPO} (${TAG}) 预编译发布包..."
  if [[ -n "${GITHUB_TOKEN:-}" ]]; then
    download_asset_via_api "$TAG" "$ASSET_NAME" "$TARBALL"
    download_asset_via_api "$TAG" "$SHA_NAME" "$SHAFILE" || true
  else
    curl -fL --retry 3 --retry-delay 2 "${base_url}/${ASSET_NAME}" -o "$TARBALL"
    curl -fL --retry 2 "${base_url}/${SHA_NAME}" -o "$SHAFILE" || true
  fi
}

if [[ -n "$FROM_FILE" ]]; then
  if [[ ! -f "$FROM_FILE" ]]; then
    echo "指定的本地包不存在: $FROM_FILE" >&2
    exit 1
  fi
  cp "$FROM_FILE" "$TARBALL"
  if [[ -f "${FROM_FILE}.sha256" ]]; then
    cp "${FROM_FILE}.sha256" "$SHAFILE"
  fi
else
  download_bundle
fi

if [[ -f "$SHAFILE" ]] && command -v sha256sum >/dev/null 2>&1; then
  expected_hash="$(awk '{print $1}' "$SHAFILE" | tr -d '[:space:]')"
  actual_hash="$(sha256sum "$TARBALL" | awk '{print $1}')"
  if [[ -n "$expected_hash" && "$expected_hash" != "$actual_hash" ]]; then
    echo "SHA256 校验失败! 期望: ${expected_hash}, 实际: ${actual_hash}" >&2
    exit 1
  fi
  echo "SHA256 校验通过 (${actual_hash:0:12}...)"
fi

STAGE_DIR="$TMP_DIR/stage"
mkdir -p "$STAGE_DIR"
tar -xzf "$TARBALL" -C "$STAGE_DIR"

if [[ ! -f "$STAGE_DIR/backend/app/main.py" || ! -f "$STAGE_DIR/frontend/dist/index.html" ]]; then
  echo "发布包结构不完整（缺少 backend/app/main.py 或 frontend/dist/index.html）" >&2
  exit 1
fi

WAS_SYSTEMD=0
SYSTEMD_ENABLED=0
if command -v systemctl >/dev/null 2>&1; then
  if systemctl list-unit-files trade-agent.service >/dev/null 2>&1 && systemctl list-unit-files trade-agent.service | grep -q "trade-agent.service"; then
    if systemctl is-active --quiet trade-agent.service; then
      WAS_SYSTEMD=1
    fi
    if systemctl is-enabled --quiet trade-agent.service 2>/dev/null; then
      SYSTEMD_ENABLED=1
    fi
  fi
fi

if [[ "$NO_START" -eq 0 ]]; then
  if [[ "$WAS_SYSTEMD" -eq 1 ]]; then
    echo "检测到 systemd 服务运行中，正在优雅停止（等待在途 AI / 网络任务结束）..."
    systemctl stop trade-agent.service
  elif [[ -x "$INSTALL_DIR/stop.sh" ]]; then
    echo "正在优雅停止后台进程（等待在途 AI / 网络任务结束）..."
    "$INSTALL_DIR/stop.sh"
  fi
fi

mkdir -p "$INSTALL_DIR/backend" "$INSTALL_DIR/frontend" "$INSTALL_DIR/data"

# Strictly replace application files only — NEVER touch $INSTALL_DIR/data or $INSTALL_DIR/.env
rm -rf "$INSTALL_DIR/backend/app"
cp -r "$STAGE_DIR/backend/app" "$INSTALL_DIR/backend/app"
cp "$STAGE_DIR/backend/pyproject.toml" "$INSTALL_DIR/backend/pyproject.toml"

rm -rf "$INSTALL_DIR/frontend/dist"
cp -r "$STAGE_DIR/frontend/dist" "$INSTALL_DIR/frontend/dist"

if [[ -d "$STAGE_DIR/deploy" ]]; then
  rm -rf "$INSTALL_DIR/deploy"
  cp -r "$STAGE_DIR/deploy" "$INSTALL_DIR/deploy"
fi

for f in start.sh stop.sh .env.example README.md VERSION; do
  if [[ -f "$STAGE_DIR/$f" ]]; then
    cp "$STAGE_DIR/$f" "$INSTALL_DIR/$f"
  fi
done

chmod +x "$INSTALL_DIR/start.sh" "$INSTALL_DIR/stop.sh"
if [[ -f "$INSTALL_DIR/deploy/install.sh" ]]; then
  chmod +x "$INSTALL_DIR/deploy/install.sh"
fi
if [[ -f "$INSTALL_DIR/deploy/upgrade.sh" ]]; then
  chmod +x "$INSTALL_DIR/deploy/upgrade.sh"
fi

if [[ "$NO_PIP" -eq 0 ]]; then
  if [[ "$USE_VENV" == "auto" ]]; then
    if [[ -d "$INSTALL_DIR/.venv" ]]; then
      USE_VENV=1
    elif [[ -f "$INSTALL_DIR/data/.pyproject.sha256" ]]; then
      USE_VENV=0
    else
      USE_VENV=1
    fi
  fi

  new_hash=""
  if command -v sha256sum >/dev/null 2>&1; then
    new_hash="$(sha256sum "$INSTALL_DIR/backend/pyproject.toml" | awk '{print $1}')"
  fi
  old_hash="$(cat "$INSTALL_DIR/data/.pyproject.sha256" 2>/dev/null || true)"

  need_install=0
  if [[ "$USE_VENV" -eq 1 && ! -x "$INSTALL_DIR/.venv/bin/python3" ]]; then
    echo "正在创建虚拟环境: $INSTALL_DIR/.venv"
    python3 -m venv "$INSTALL_DIR/.venv"
    need_install=1
  fi
  if [[ -z "$new_hash" || "$new_hash" != "$old_hash" ]]; then
    need_install=1
  fi

  if [[ "$need_install" -eq 1 ]]; then
    echo "检测到依赖变化或首次安装，正在同步 Python 依赖..."
    if [[ "$USE_VENV" -eq 1 ]]; then
      "$INSTALL_DIR/.venv/bin/python3" -m pip install --upgrade pip
      "$INSTALL_DIR/.venv/bin/python3" -m pip install -e "$INSTALL_DIR/backend"
    else
      if ! python3 -m pip install --break-system-packages -e "$INSTALL_DIR/backend"; then
        python3 -m pip install -e "$INSTALL_DIR/backend"
      fi
    fi
    if [[ -n "$new_hash" ]]; then
      echo "$new_hash" > "$INSTALL_DIR/data/.pyproject.sha256"
    fi
  else
    echo "Python 依赖未变化，跳过 pip install。"
  fi
fi

if [[ "$NO_START" -eq 0 ]]; then
  if [[ "$WAS_SYSTEMD" -eq 1 || "$SYSTEMD_ENABLED" -eq 1 ]]; then
    echo "正在启动 systemd 服务 trade-agent.service..."
    systemctl start trade-agent.service
  else
    "$INSTALL_DIR/start.sh"
  fi

  PORT_FILE="$INSTALL_DIR/data/.active_port"
  health_ok=0
  active_port="8000"
  for ((i = 0; i < 60; i++)); do
    if [[ -f "$PORT_FILE" ]]; then
      val="$(tr -d '[:space:]' < "$PORT_FILE" 2>/dev/null || true)"
      if [[ "$val" =~ ^[0-9]+$ ]]; then
        active_port="$val"
      fi
    fi
    if curl -fsS "http://127.0.0.1:${active_port}/healthz" >/dev/null 2>&1; then
      health_ok=1
      break
    fi
    sleep 0.25
  done
  if [[ "$health_ok" -eq 1 ]]; then
    echo "健康检查通过: http://127.0.0.1:${active_port}/healthz"
  else
    echo "警告: 15s 内未通过健康检查，请查看日志（data/server.log 或 journalctl -u trade-agent -n 50）" >&2
  fi
fi

echo "更新完成! 安装目录: ${INSTALL_DIR}"
if [[ -f "$INSTALL_DIR/VERSION" ]]; then
  cat "$INSTALL_DIR/VERSION"
fi
