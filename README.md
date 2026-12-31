# trade-agent · 加密货币 AI 自主合约交易系统

个人私有部署、面向 **Binance U 本位永续合约（USDT-M）** 的 AI 自主交易引擎，采用“**单一主操盘手 + 异步辅助 + 确定性硬风控网关 + 真实盘面模拟/实盘双模式**”架构。单进程无重型中间件（启动实测 RSS 约 `147 MB`，稳态 `< 300 MB`），可灵活运行在各类配置的 Linux VPS、macOS 或 Windows（WSL2）机器上。

- 完整技术架构与风控公式：[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)

## 核心特性
- **双模式执行 (`PAPER` / `LIVE`)**：模拟盘直接订阅币安主网真实盘口与标记价格本地撮合（滑点、手续费、限价挂单、分批止盈、止损与 8h 资金费率结算）。`LIVE` 模式经单模块 **CCXT (`binanceusdm`)** 连接 **`MAINNET`（主网实盘）** 或官方统一模拟交易 **`DEMO`（`https://demo.binance.com`）**，支持加密配置专用代理（HTTP / HTTPS / SOCKS5，仅用于币安接口与行情 WS）。
- **多空双向对称 + 策略风格预设与自定义**：内置 **保守 (`CONSERVATIVE`) / 平衡 (`BALANCED`) / 进取 (`AGGRESSIVE`)** 三档预设及 **自定义 (`CUSTOM`)** 模式（可自由组合收益模式、全部硬风控参数与可选 AI 策略补充指令）；强制逐仓 + 单向持仓，同一币种不锁仓，不同币种可一多一空。
- **确定性硬风控防火墙 (Rule 0 ~ Rule 6)**：开仓必挂 `MARK_PRICE` 真实止损（失败自动市价回滚）、先挂后撤改损、以损定量、强平安全垫、杠杆与保证金上限、严禁浮亏加仓与移远止损、推保本损释放组合敞口、单日亏损冷却与总回撤熔断锁定。
- **币安专属账户自动同步与 `NAV / TWR%`**：`PAPER` / `LIVE` 资金账户彻底隔离；实盘推荐绑定独立子账户并将 U 本位合约钱包全部 USDT 交给 AI，首次连接自动初始化本金，后续在每次 AI 决策前、回撤熔断检查前及每 60s 自动无过滤分页拉取币安非交易资金流水（`TRANSFER` / `INTERNAL_TRANSFER` / `COIN_SWAP_*` 等），按 `tranId` 幂等同步并保持基金份额净值法（NAV）零稀释与 Rule 6 等比例回撤基线保护。不再需要手动录入出入金。
- **分层认知与降频唤醒**：纯英文提示词提升推理稳定度；主操盘手专注零工具推理（超时 `300s` / 5 分钟），辅助情报脑采用有界内存容器（`deque(maxlen=30)`，不落盘）固定 **1 小时**批量消费 RSS 快讯（容器为空不调用），仅极严系统性危机/官网关键公告（`30m` 冷却）或盘面大异动（`30m` 全局冷却）才立即唤醒，停机状态免打扰。
- **安全 Web 管理后台与分层重置**：首次访问直接设置管理员密码（Argon2id + HttpOnly JWT Cookie）、Fernet 静态加密密钥、实时 WebSocket 日志流、双视图净值图（USDT 阶梯本金 / NAV）、2 步确认紧急全平 Kill Switch，以及分层数据库重置（`LIVE_LEDGER` / `ALL_LEDGERS` / `FACTORY_RESET`）。

## 支持平台与推荐配置

| 维度 | 说明 |
| :--- | :--- |
| **Linux (`x86_64` / `ARM64`)** | 生产首选：使用 `./start.sh` / `./stop.sh` 守护运行（可按需自配 `systemd`） |
| **macOS (Apple Silicon / Intel)** | 原生支持：使用 `./start.sh` / `./stop.sh`（或自配 `launchd`），支持本地 `agy_cli` |
| **Windows** | 推荐在 **WSL2 (Ubuntu)** 内按 Linux 方式部署（主进程依赖 POSIX `fcntl.flock` 与 Bash 脚本） |
| **轻量硬件** (`1 vCPU / 2 GB RAM` + Swap) | 仅使用外部 LLM API Key，白名单 `2~3` 个主流币 |
| **通用甜点** (`2 vCPU / 4 GB RAM` + Swap) | 推荐配置：承载本机 `agy_cli` 子进程、反向代理与 7×24h 稳定运行 |
| **宽松扩展** (`4 vCPU / 8 GB RAM+`) | 白名单扩至 `8~10+` 币种，或同机合部署其他个人服务 |
| **网络与流量**（默认 3 币种） | 带宽 `>= 10~30 Mbps` 即可；月流量约 `100~300 GB`（扩至 8~10 币建议 `>= 1~2 TB`） |

## 部署与启动（Linux / macOS / WSL2）

```bash
# 1. 安装后端依赖（建议虚拟环境；专用单机也可使用 pip3 install --break-system-packages -e ./backend）
python3 -m venv .venv && source .venv/bin/activate
pip install -e ./backend

# 2. 构建静态前端（需先安装 Bun: https://bun.sh）
cd frontend && bun install && bun run build && cd ..

# 3. 后台守护启动（8000 被占用自动向后递增；日志写入 data/server.log）
./start.sh

# 4. 优雅停止（阻塞等待全部在途 AI 推理、复盘与网络请求完成再退出，不强杀）
./stop.sh
```

> 生产环境建议前置 **Caddy / Nginx** 提供 HTTPS 反向代理（自动支持 WebSocket），勿裸露 8000 端口到公网。

## 免 API Key 模式：本地 Antigravity CLI (`agy`)

1. 在宿主机终端运行一次 `agy` 完成账号登录。
2. 打开 Web 后台 **「系统配置 → 大模型路由配置」**，将 Provider 切换为 **`Antigravity CLI (agy 本地免 Key 模式)`**（模型下拉列表会自动读取本机 `agy models`）。
3. 推荐搭配：主操盘手选高推理档（如 `gemini-4-carbon-high` / `gemini-4-neon-high`），辅助轻量脑选轻量档（如 `gemini-helium-medium` / `gemini-4-hydrogen-low`）；点击 **「测试连通性」** 验证返回 JSON。

## 可选环境变量速查

| 变量名 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `TRADE_AGENT_DATA_DIR` | `./data` | SQLite 数据库、密钥与运行日志目录 |
| `TRADE_AGENT_PORT` | `8000` | 起始监听端口（被占用自动递增） |
| `TRADE_AGENT_OFFLINE` | `0` | 设为 `1` 禁止后台连接币安与外部 RSS |
| `MASTER_ENCRYPTION_KEY` | 自动生成 `.master.key` | Fernet 静态密钥加密主密钥 |
| `JWT_SECRET_KEY` | 自动生成 `.jwt.key` | Web 会话 JWT 签名密钥 |
| `BINANCE_PROXY` | 空（直连） | 仅作用于 CCXT 与币安 WS 的代理兜底（WebUI 优先） |
| `AGY_CLI_BIN` | 自动探测 | 显式指定 `agy` 可执行文件路径 |

## 实盘上线与小本金安全清单
1. **地域与代理**：确认宿主机可访问 `https://fapi.binance.com/fapi/v1/ping` 返回 `{}`；遇 HTTP `451` 时在 WebUI 填入 HTTP / HTTPS / SOCKS5 代理并测试连通性。
2. **时钟同步**：保持与 UTC 误差 `< 500ms`，防止币安 `-1021` 报错。
3. **API Key 最小权限**：仅开启「读取 + 合约交易」，**严禁开启「提现」权限**，并绑定固定 IP 白名单。
4. **先预热再主网**：建议先在 `PAPER` 或 `LIVE (Demo)` 预热验证链路与风格；Demo 与主网共用 `LIVE` 账本，切主网前可在「系统配置 → 危险操作」执行 **`仅重置实盘 (LIVE) 账本`** 清理测试记录。
5. **小本金选币提示**：币安最小名义下单额 `BTCUSDT >= 100 USDT`、`ETHUSDT >= 20 USDT`、`SOLUSDT >= 5 USDT`；本金在 `50~200 USDT` 阶段建议先仅启用 `ETHUSDT, SOLUSDT`。
6. **SQLite 热备**：每日定时使用 `sqlite3 data/trade_agent.db ".backup '/backup/trade_agent.db'"`（切勿运行中直接 `cp` 主库而忽略 `-wal`）。

## 运行自动化测试

```bash
pytest backend/tests -v
```
