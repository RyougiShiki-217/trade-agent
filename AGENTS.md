# AGENTS.md — trade-agent 开发与维护准则

本文件为 AI 编码助手（Antigravity、Codex、Claude Code 等）在本仓库工作时的常驻规范。修改任何代码前请先阅读本文件与核心设计基线 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)。

---

## 1. 项目定位与权威设计文档

`trade-agent` 是一套个人自用私有部署、面向 **Binance U 本位永续合约（USDT-M）** 的加密货币 AI 自主交易系统：
- **双模式执行**：`PAPER`（基于币安主网实时盘口与标记价格本地撮合）与 `LIVE`（经 CCXT 连接币安主网 `MAINNET` 或官方统一模拟交易 `DEMO` `demo-fapi.binance.com`）无缝切换。
- **2核4G 极简单体**：单进程 Python `asyncio` + `FastAPI` + `SQLite (WAL)` + Bun 编译的静态 `React 19` SPA（常驻内存目标 `< 300 MB`，含单模块 CCXT 实测启动 RSS 约 `147 MB`）。
- **设计真相源**：风控公式（Rule 0 ~ Rule 6）、生命周期状态机、SQLite 8 表 DDL、AI 动作 JSON Schema 与安全规范均以 `docs/ARCHITECTURE.md` 为准。

---

## 2. 开发、构建与测试命令

```bash
# 运行全部后端自动化测试（每次改动完成后必须执行）
pytest /root/trade-agent/backend/tests -v

# 构建静态 React 前端（修改 frontend/src/ 或 frontend/index.html 后必须重新运行）
cd /root/trade-agent/frontend && bun run build
# 如修改了依赖，先执行 bun install

# 启动与停止（仅支持单进程 workers=1 后台守护进程模式，起始端口 8000 被占用时自动递增）
./start.sh        # 后台守护启动（日志写入 data/server.log，-d 参数仅保留兼容别名）
./stop.sh         # 优雅停止（阻塞等待全部在途 AI 推理 / 网络请求完成后再退出，不会强杀）
```

> 说明：离线调试或测试环境可设置 `TRADE_AGENT_OFFLINE=1` 禁止后台连接币安 WebSocket 与外部 RSS。

---

## 3. 代码库目录与模块职责

```text
backend/app/
  config.py                      # 路径配置、SecretBox（Fernet 静态加解密与脱敏）、Argon2/bcrypt 密码哈希
  main.py                        # FastAPI 入口、lifespan 初始化、静态托管 frontend/dist
  orchestrator.py                # TradingOrchestrator：状态机、Tick 驱动、回撤熔断、模式切换、60s 维护循环
  domain/
    enums.py                     # EngineState / ExecutionMode / ActionType / TriggerType 等全部枚举
    models.py                    # D() 安全 Decimal 转换、quantize_step/tick、SymbolRules、核心领域模型
    schemas.py                   # Pydantic v2 强校验结构（AI 决策 / 快讯摘要 / 复盘输出）
  db/
    database.py                  # aiosqlite WAL 连接（PRAGMA foreign_keys=ON）与 10 张表 SCHEMA_SQL
    repositories.py              # 全部表结构化异步 CRUD、90 天清理、模拟盘重置
  risk/
    risk_engine.py               # 确定性硬风控引擎（Rule 0 ~ Rule 6，AI 绝对不可绕过）
  perception/
    binance_ws.py                # MarketDataCache（滚动 deque(maxlen=300)）、Binance WS 多流订阅与 CCXT K 线回补
    derivatives_poller.py        # 5m CCXT REST 轮询（资金费率 / OI / 大户多空比）与盘口深度失衡计算
    indicators.py                # NumPy 指标（EMA/ATR/RSI/MACD/BB/VWAP/Swing/Volume Profile/CVD 背离）
    context_builder.py           # 多币种压缩快照构造器（目标 < 3,500 tokens）
    news_macro_worker.py         # fail-open 恐贪指数与 RSS 快讯避险摘要后台协程
  scheduler/
    wakeup_scheduler.py          # 5 级优先队列（P0..P4）、防抖冷却、Single-Flight 单飞互斥锁
  cognitive/
    llm_router.py                # 多模型路由（OpenAI 兼容 / Anthropic / Gemini / 免 Key agy_cli）
    prompts.py                   # Chief Trader 与 Helper 系统提示词
    trader_agent.py              # 上下文组装 -> LLM -> RiskEngine -> IBroker 决策闭环
    reflection_worker.py         # 异步平仓复盘（MAE/MFE/R 倍数）与最近 3 + 同状态 2 经验检索
  execution/
    broker.py                    # IBroker 抽象协议与 BracketRollbackError
    paper_broker.py              # 真实盘口本地撮合模拟引擎（滑点 / 手续费 / 限价单 / 8h 资金费率）
    binance_live_broker.py       # 币安实盘引擎（CCXT binanceusdm、原子 Bracket、先挂后撤、ta_ 前缀隔离）
    ccxt_utils.py                # 单模块按需导入 ccxt.async_support.binanceusdm 工厂、DEMO/代理规范化与符号/错误码辅助
    reconciler.py                # 启动及 60s 双向状态对账（外部平仓结转 / 缺止损自动补挂或平仓）
  api/
    auth.py                      # HttpOnly JWT Cookie 鉴权与 IP 级登录限速（5次/分钟 + 指数锁定）
    routes.py                    # 全部 REST/WS 接口、配置热更新、test-llm 与 test-binance 连通测试
    ws_hub.py                    # 前端实时推送广播中心

frontend/
  build.ts                       # 使用 Bun.build 打包生成 frontend/dist/
  src/App.tsx                    # 5 标签主壳层与 WebSocket 实时订阅
  src/api.ts                     # 类型定义与统一 fetch 封装
  src/components/EquityChart.tsx # 纯 SVG 轻量净值曲线
  src/pages/                     # LoginPage / OverviewTab / PositionsTab / LogsTab / HistoryTab / SettingsTab

backend/tests/
  test_phase1_db_and_risk.py     # SecretBox、SQLite WAL、Rule 0 ~ Rule 6 数学校验
  test_phase2_perception_and_paper.py  # 指标、Token 预算、PaperBroker 全生命周期
  test_phase3_5_agent_and_live.py      # 调度锁、TraderAgent 闭环、实盘回滚与先挂后撤、对账容灾
  test_phase4_api_e2e.py         # FastAPI + JWT + WS + Kill Switch + SPA 端到端链路
  test_agy_cli_provider.py       # agy_cli 免 Key 无头模式、旧参数回退与 test-llm 测试
  test_capital_transfers.py      # 出入金账本、NAV/TWR 零稀释、Rule 6 缩放、币安 TRANSFER 幂等同步与模式隔离
  test_database_reset.py         # 分层数据库重置（LIVE_LEDGER / ALL_LEDGERS / FACTORY_RESET）、优雅排空与持仓拦截
  test_release_deploy.py         # Release 工作流、systemd 模板与 upgrade.sh 无损升级校验

.github/workflows/
  release.yml                    # push main / v* 自动跑 pytest、Bun 构建并发布 trade-agent-bundle.tar.gz

deploy/
  install.sh                     # 新 VPS 免构建一键安装（支持 .venv 与 systemd）
  upgrade.sh                     # 优雅停机 -> SHA256 校验 -> 仅覆盖程序保留 data/ 与 .env -> 智能 pip 同步 -> 健康检查
  trade-agent.service            # systemd 单元模板（KillMode=process + TimeoutStopSec=infinity）
```

---

## 4. 不可违背的架构与交易安全铁律

1. **单 Worker 铁律（`--workers 1`）**
   - 严禁将 `uvicorn` 设为多 worker。`WakeupScheduler` 的 `Single-Flight` 锁、`MarketDataCache`、`PaperBroker` 挂单元数据与 `WebSocketHub` 均为进程内单例。

2. **金融计算全 `Decimal` 铁律**
   - `risk/`、`execution/`、`domain/` 中涉及金额、价格、数量、保证金、手续费的计算必须使用 `Decimal`，严禁与 `float` 混算。
   - 外部数值统一用 `D(x)` 转换；下单数量一律使用 `quantize_step(qty, step_size)` **向下取整**；价格使用 `quantize_tick(price, tick_size)` 对齐。仅在写入 SQLite 或序列化 JSON 响应时转为 `float`。

3. **确定性硬风控不可绕过（`RiskEngine`）**
   - AI 发出的任何开仓或修改止盈止损动作必须经过 `RiskEngine.evaluate_action()`。
   - 严禁弱化或跳过以下约束：开仓强制附带 `stop_loss`、最小止损距离、逐仓强平 `70%` 安全缓冲、以损定量、杠杆上限与保证金上限、反马丁格尔（严禁浮亏加仓）、**严禁扩大止损距离**、双重回撤熔断（单日冷却与总高点全平锁定）。

4. **实盘零裸奔与幂等隔离（`BinanceLiveBroker`）**
   - **单模块 CCXT 导入铁律**：仅允许在 `ccxt_utils.py` 中使用 `from ccxt.async_support.binanceusdm import binanceusdm`（严禁顶层 `import ccxt`），避免额外占用 ~80 MB RSS。条件单（`STOP_MARKET` / `TAKE_PROFIT_MARKET`）走 CCXT v4 的 `algoOrder`（`trigger=True`）端点。
   - 强制逐仓 `ISOLATED`（兼容币安错误 `-4046`）与单向持仓 `dualSidePosition=false`（兼容 `-4059`）。
   - 所有系统发出的订单 `newClientOrderId` 必须带 **`ta_`** 前缀，绝不误管或误撤用户在币安 App 的手工订单。
   - **原子 Bracket 开仓**：主单成交后挂载 `STOP_MARKET`（`workingType="MARK_PRICE"`、`reduceOnly="true"`），重试失败后**必须立即市价 `reduceOnly` 平仓回滚**并抛出 `BracketRollbackError`。
   - **先挂后撤（Place-Before-Cancel）**：`update_tpsl` 更新止损时必须先成功提交新 `STOP_MARKET` 单，再撤销旧止损单，杜绝短时裸奔窗口。
   - **SQLite 外键写入顺序**：因为启用了 `PRAGMA foreign_keys = ON`，落库任何关联 `position_id` 的订单前，**必须先执行 `upsert_position()` 再执行 `upsert_order()`**。

5. **`agy_cli` 无头调用工作目录隔离**
   - `backend/app/cognitive/llm_router.py` 中的 `_call_agy_cli()` **必须**在空的 `tempfile.TemporaryDirectory`（`cwd=tmp_cwd`）内运行 `agy`，并设置 `AGY_CLI_NONINTERACTIVE_HEADLESS=true` 与 `--sandbox`。
   - 严禁把无头 `agy` 推理的 `cwd` 设为 `/root/trade-agent`，否则交易决策调用会自动加载本 `AGENTS.md` 并扫描项目代码。

6. **密钥安全与 2核4G 资源约束**
   - 所有交易所与大模型密钥以及代理地址（`proxy_url_enc`）入库前必须经 `SecretBox.encrypt()` 加密，API 响应只返回脱敏值（`mask_secret()` / `mask_proxy_url()`）。
   - WebUI 配置的代理与 `BINANCE_PROXY` **严格仅用于 CCXT 与币安行情 WebSocket**，严禁注入 `LLMRouter` 或 `NewsMacroWorker`。
   - 严禁提交或泄露 `data/`、`.env`、`*.db*`、`.master.key`、`.jwt.key`。
   - 保持有界内存窗口（K 线 `deque(maxlen=300)`，`aggTrade` 仅在内存聚合成 CVD 桶，禁止逐笔落盘）。未经用户明确同意，不要引入 PostgreSQL、Redis、Celery 或 Node SSR 等重型常驻服务。

---

## 5. 变更与验证工作流

- **修改 `frontend/src/` 或 `frontend/index.html`**：必须执行 `cd /root/trade-agent/frontend && bun run build` 更新 `frontend/dist/`。
- **修改数据库表结构或风控公式**：同步更新 `SCHEMA_SQL`、`Repository`、对应单测与 `docs/ARCHITECTURE.md`。
- **修改 LLM Provider 逻辑**：同时检查 `LLMProviderSlot.is_configured` / `is_keyless`、`LLMRouter`、`ReflectionWorker`、`TradingOrchestrator._summarize_news` 与 `SettingsTab.tsx`。
- **完成任何改动前**：执行 `pytest /root/trade-agent/backend/tests -v`，确认全部用例通过且无回归。
