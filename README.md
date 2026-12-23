# trade-agent · 加密货币 AI 自主合约交易系统

个人私有部署、面向 **Binance U 本位永续合约（USDT-M）** 的 AI 自主交易引擎，采用“**单一主操盘手 + 异步辅助 + 确定性硬风控网关 + 真实盘面模拟/实盘双模式**”架构，专为 `2 vCPU / 4GB RAM` Linux 云服务器深度优化（单进程常驻内存 `< 300 MB`）。

- 完整架构与风控公式：[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)

## 核心特性
- **双模式执行 (`PAPER` / `LIVE`)**：模拟盘直接订阅币安主网真实盘口与标记价格本地撮合（含滑点、手续费、限价挂单、分批止盈、止损与 8h 资金费率结算）。`LIVE` 模式基于轻量化单模块 **CCXT (`binanceusdm`)**，支持 **`MAINNET`（主网实盘）** 与币安官方统一模拟交易 **`DEMO`（`https://demo.binance.com`）** 无缝切换，并支持加密配置 **CCXT / 币安专用代理（HTTP / HTTPS / SOCKS5）** 与一键连通性测试。
- **独立本金配额 + 复利/单利切换**：严格限定在用户指派的 `initial_principal_usdt` 内运作；单利模式自动锁定正收益不放大敞口。
- **确定性硬风控防火墙 (Rule 0 ~ Rule 6)**：开仓必挂 `MARK_PRICE` 真实止损（挂载失败自动市价回滚）、以损定量、强平安全垫、杠杆封顶、严禁浮亏加仓与移远止损、推保本损释放组合风险预算、单日亏损冷却与总回撤熔断停机。
- **三层记忆与五级事件唤醒**：活跃交易剧本（`ActiveTradeThesis`）、价格埋伏闹钟（`PriceWatchAlert`）、平仓复盘日记（`TradeReflection` 含 MAE/MFE 与 R 倍数）；自适应心跳（持仓 `15m` / 空仓 `1H`）与 `Single-Flight` 并发锁。
- **轻量 Web 管理后台**：密码登录（Argon2 + HttpOnly JWT Cookie）、Fernet 静态加密 API 密钥、实时日志流、2 步确认紧急全平 Kill Switch。

## 快速启动（Docker 推荐）

```bash
# 无需预先配置管理员密码或 .env，首次访问 WebUI 时直接在页面设置
./start.sh --docker
# 或手动指定宿主机端口：TRADE_AGENT_HOST_PORT=8005 docker compose up -d --build
```

默认从 `127.0.0.1:8000` 开始尝试绑定；若端口被占用，`./start.sh --docker` 会自动向后递增（`8001 -> 8002 ...`）并打印最终访问地址。生产环境建议前置 **Caddy / Nginx** 配置 HTTPS 反向代理。

## 本地直接运行

```bash
# 推荐：一键启动（若缺少前端 dist 会自动构建，8000 被占用自动递增至可用端口）
./start.sh

# 后台守护模式启动 & 优雅停止
./start.sh -d
./stop.sh            # 优雅停止（保留交易所端已有持仓与止损单；支持 --docker / -f）

# 或手动启动（保持单进程 workers=1，同样支持端口被占用自动递增）
cd frontend && bun install && bun run build && cd ..
cd backend
TRADE_AGENT_DATA_DIR=../data python3 -m app.main --host 0.0.0.0 --port 8000
```

首次部署启动后，打开浏览器访问 Web 控制台即可直接设置管理员密码（Argon2id 哈希加密存储于本地 SQLite，初始化完成后不可重复覆盖）。

## 免 API Key 模式：使用本地 Antigravity CLI (`agy`)

如果你本机已经安装并登录了 `agy`，无需购买或填写任何 API Key：

1. 在宿主机终端运行一次 `agy`，完成账号登录（`Continue with Google`）。
2. 推荐直接按上方「本地直接运行」方式在宿主机启动 `trade-agent`。
3. 打开 Web 后台 **「系统配置 → 大模型路由配置」**，将 Provider 切换为 **`Antigravity CLI (agy 本地免 Key 模式)`**（下拉列表会自动从本机 `agy models` 同步）：
   - 主操盘手推荐模型：`gemini-4-carbon-high` 或 `gemini-4-neon-high`（也可填 `default` 沿用 CLI 默认）
   - 辅助轻量脑推荐模型：`gemini-helium-medium` 或 `gemini-4-hydrogen-low`
   - 可直接点击 **「测试连通性」** 验证 `agy` 无头 JSON 输出是否正常。
   - 若在 Docker 内使用 `agy_cli`，请取消 `docker-compose.yml` 中 `~/.gemini` 与 `agy` 二进制挂载行的注释。

## 运行自动化测试

```bash
pytest backend/tests -v
```

## 2核4G 云服务器部署与实盘安全清单
1. **地区与连通性**：确认服务器 IP 可正常访问 `https://fapi.binance.com/fapi/v1/ping`（返回 `{}`）。若服务器所在地区返回 HTTP `451`，可在 WebUI「系统配置」填入 HTTP / HTTPS / SOCKS5 代理（或设置环境变量 `BINANCE_PROXY`）并点击 **「测试币安连通性」**；该代理仅作用于 CCXT 与币安行情 WebSocket，不影响大模型调用。
2. **时间同步**：启用 `chrony` 或 `systemd-timesyncd`，保持与 UTC 误差 `< 500ms`，防止币安 `-1021` 错误。
3. **API Key 最小权限**：币安后台创建 Key 时 **仅开启“读取 + 合约交易”，严禁开启“提现”权限**，并绑定服务器固定 IP 白名单。
4. **先模拟后实盘**：建议先在本地 `PAPER` 真实盘面模拟模式和/或币安官方统一模拟交易 **`DEMO`（`https://demo.binance.com`）** 稳定运行验证决策风格、CCXT 下单止损链路与 Token 账单，再用小额资金切入 `MAINNET` 实盘。
5. **SQLite 热备**：使用 `sqlite3 data/trade_agent.db ".backup '/backup/trade_agent.db'"` 每日定时备份（勿在运行中直接 `cp` 主库而忽略 `-wal`）。
