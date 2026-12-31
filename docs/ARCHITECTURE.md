# trade-agent —— 加密货币 AI 自主合约交易系统架构设计文档

> **文档版本**：v2.0（与当前代码实现对齐）  
> **运行形态**：单进程 Python `asyncio` + `FastAPI` + `SQLite (WAL)` + 静态 `React 19` SPA  
> **支持平台**：Linux (`x86_64` / `ARM64`)、macOS、Windows（推荐 WSL2 Ubuntu）  
> **目标交易所**：Binance U 本位永续合约（USDT-M Perpetual Futures，`MAINNET` / 官方统一模拟交易 `DEMO`）

---

## 1. 系统定位与核心设计约束

`trade-agent` 是一套个人自用私有部署的加密货币 AI 自主合约交易系统。用户只需指派本金、选择策略风格与风控阈值，后续的市场感知、多空双向决策、杠杆设定、限价埋伏、分批止盈、推保本损与平仓复盘均由 AI 全自动完成；底层由**确定性代码硬风控网关**兜底，任何大模型输出均不可绕过风控约束。

| 维度 | 架构约束与设计基线 |
| :--- | :--- |
| **执行与资金模式** | 单用户私有部署，支持 **`PAPER`**（基于币安主网实时盘口与标记价格本地撮合）与 **`LIVE`**（经轻量化单模块 CCXT 连接币安 `MAINNET` 或官方统一模拟交易 `DEMO`）无缝切换，双模式账本与经验库严格隔离 |
| **仓位与交易方向** | 强制 **逐仓 (`ISOLATED`) + 单向持仓 (`One-Way Mode`)**；支持多空双向对称交易（同一币种禁止锁仓，不同币种可一多一空），严禁浮亏逆势加仓 |
| **选币与交易周期** | 默认主流币白名单 `BTCUSDT`、`ETHUSDT`、`SOLUSDT`（后台可配）；`4H / 1H` 定大势与结构，`15m / 5m` 寻找回踩、突破回测与量价/CVD 共振 |
| **认知与记忆架构** | **单一主操盘手 (`CHIEF_TRADER`) + 异步辅助脑 (`HELPER_NEWS` / `HELPER_REFLECTION`)**；三层记忆（活跃剧本 / 价格闹钟 / 平仓复盘经验）+ 五级优先级调度队列与 `Single-Flight` 并发锁 |
| **风控与账本** | Rule 0 ~ Rule 6 确定性硬风控；全链路 `Decimal` 金融运算；双模式独立 `capital_accounts`、只追加 `capital_transfers` 流水、基金份额净值法（`NAV / TWR%`）与实盘币安 `TRANSFER` 幂等自动同步 |
| **资源与部署原则** | 单进程 `--workers 1` 零重型中间件（不依赖 PostgreSQL / Redis / Celery / Node SSR），常驻内存目标 `< 300 MB`，可灵活运行于低配 VPS、中配云主机或本地工作站 |

---

## 2. 总体系统架构与跨平台资源特征

### 2.1 六层模块化单体架构

```mermaid
flowchart TD
    subgraph EXT["外部服务与本地运行器"]
        BN_WS["Binance USDT-M WebSocket\n(kline / markPrice / bookTicker / aggTrade)"]
        BN_REST["Binance USDT-M REST (CCXT)\n(MAINNET / DEMO / OI / Funding / Transfer)"]
        NEWS["外部情报源\n(7 个 RSS/Atom 源 / F&G 指数)"]
        LLM["LLM 路由后端\n(OpenAI 兼容 / Anthropic / Gemini / 本地 agy_cli)"]
    end

    subgraph CORE["trade-agent 单进程异步内核 (FastAPI + asyncio, workers=1)"]
        PER["1. 感知与情报层\n(MarketDataCache / DerivativesPoller /\nNumPy 指标 / ContextBuilder / NewsMacroWorker)"]
        SCH["2. 唤醒调度与事件总线\n(P0..P4 优先队列 / 防抖冷却 / Single-Flight 锁)"]
        COG["3. 认知大脑与三层记忆层\n(TraderAgent / ReflectionWorker / LLMRouter /\n剧本 / 价格闹钟 / 复盘经验)"]
        RSK["4. 确定性硬风控网关\n(Rule 0~6 / 以损定量 / 反马丁 /\nNAV 与出入金等比例回撤缩放)"]
        EXE["5. 双模式执行与对账层\n(IBroker -> PaperBroker | BinanceLiveBroker /\n原子 Bracket / 60s 对账与划转同步)"]
        DB[("SQLite (WAL 模式, 10 表)\n单文件持久化")]
        WEB["6. FastAPI REST / WebSocket\n+ 静态编译 React 19 SPA"]
    end

    USER["用户浏览器\n(Argon2 + JWT / 看板 / 出入金 / Reset / Kill Switch)"]

    BN_WS --> PER
    BN_REST --> PER
    NEWS --> PER
    PER --> SCH
    PER -->|"实时行情与盘口"| EXE
    SCH --> COG
    COG <--> LLM
    COG <--> DB
    COG -->|"结构化 JSON 动作"| RSK
    RSK -->|"审计日志"| DB
    RSK -->|"放行/钳制指令"| EXE
    EXE <--> BN_REST
    EXE -->|"成交 / 平仓事件"| SCH
    EXE <--> DB
    WEB <--> DB
    WEB -->|"启停 / 热更新 / 划转 / 重置 / 全平"| EXE
    USER <-->|"HTTPS / WSS"| WEB
```

### 2.2 资源占用画像与多档配置适配

系统启动实测 RSS 约 **`147 MB`**（依赖单模块按需导入 `ccxt.async_support.binanceusdm`），运行期稳态目标 **`< 300 MB`**：
- K 线窗口严格有界（每周期 `deque(maxlen=300)`）；`aggTrade` 仅在内存中按 `5m / 15m` 桶聚合 CVD，禁止逐笔落盘。
- SQLite 配置 `cache_size = -16000`（16 MB）、`synchronous = NORMAL`；`ai_decision_logs` 与 `equity_snapshots` 每日自动清理 `90` 天前明细。
- 真正决定主机内存上限的是**大模型调用方式**：纯 HTTPS API 调用几乎零额外开销；本机运行无头 **`agy_cli`** 子进程时需为瞬时峰值预留额外内存。

| 硬件档位 | 推荐规格 | 适用场景 |
| :--- | :--- | :--- |
| **轻量入门** | `1 vCPU / 2 GB RAM` + `2 GB Swap` + `20 GB SSD` | 仅使用外部 LLM API Key，白名单 `2~3` 个主流币 |
| **通用甜点** | `2 vCPU / 4 GB RAM` + `1~2 GB Swap` + `40 GB NVMe` | 推荐默认配置：轻松承载本机 `agy_cli` 子进程、反向代理与 7×24h 运行 |
| **宽松扩展** | `4 vCPU / 8 GB RAM+` + `60 GB+ NVMe` | 扩展至 `8~10+` 个白名单币种、高频检索/复盘，或同机合部署其他个人服务 |

**带宽与流量参考**（默认 3 币种 `BTC/ETH/SOL`）：
- **端口带宽**：平均仅 `30~150 KB/s`（极端波动脉冲 `< 1~2 MB/s`），`10~30 Mbps` 已足够，常规 `50~100 Mbps+` 极度充裕。
- **月度流量**：默认 3 币种约 **`100~300 GB / 月`**（建议 `>= 500 GB / 月` 流量包；扩到 `8~10` 个币种建议 `>= 1~2 TB / 月`）。

### 2.3 跨平台兼容性说明

| 平台 | 支持级别 | 运行与守护方式 | 注意事项 |
| :--- | :--- | :--- | :--- |
| **Linux (`x86_64` / `ARM64`)** | 生产首选 | `./start.sh` / `./stop.sh`（可按需自配 `systemd`） | 完整支持本地 `agy_cli`、Bun 构建与 `fcntl.flock` |
| **macOS (Apple Silicon / Intel)** | 原生支持 | `./start.sh` / `./stop.sh`（或自配 `launchd`） | 支持本地 `agy_cli`、Bun 构建与 `fcntl.flock`；不使用 `systemd` |
| **Windows** | 经 WSL2 支持 | 在 **WSL2 (Ubuntu)** 内按 Linux 方式运行 | 主进程依赖 POSIX `fcntl.flock` 单实例锁，`start.sh`/`stop.sh` 为 Bash 脚本 |

> **单 Worker 铁律**：严禁将 `uvicorn` 配置为多 worker（必须 `--workers 1`），因为 `WakeupScheduler` 的 `Single-Flight` 锁、`MarketDataCache`、`PaperBroker` 挂单元数据与 `WebSocketHub` 均为进程内单例。

---

## 3. 感知与情报子系统

### 3.1 行情与衍生品数据订阅

仅订阅白名单币种（默认 `BTCUSDT`、`ETHUSDT`、`SOLUSDT`）：

- **WebSocket 实时流**（`wss://fstream.binance.com/stream`，`binance_ws.py`）：
  - `<symbol>@kline_5m` / `_15m` / `_1h` / `_4h`：驱动多周期滑动窗口与收线事件。
  - `<symbol>@markPrice@1s`：实时标记价与资金费率，驱动 `PaperBroker` 触发、价格闹钟与 Rule 6 回撤检查。
  - `<symbol>@bookTicker`：买一/卖一最优盘口与挂单量，用于价差、盘口失衡与模拟滑点计算。
  - `<symbol>@aggTrade`：内存聚合主动买卖额计算 `CVD`，不落盘原始逐笔。
- **REST 衍生品定时轮询**（每 `5m`，`derivatives_poller.py`，通过单模块 CCXT `binanceusdm`）：
  - 资金费率与预测下次费率、未平仓量 `OI`（`15m / 1h / 4h` 变化率）、大户持仓多空比。
  - 唤醒主脑前按需拉取前 `20` 档订单簿深度计算买卖失衡率。
- **断线重连与数据新鲜度守卫**：
  - WS 断连指数退避重连（`1s -> 30s`），重连与启动时均通过 CCXT REST 回补缺失 K 线。
  - 数据断流超过 `60s`（`market_data_stale = True`）时，硬风控网关禁止开新仓（不影响交易所端已有止损单）。

### 3.2 多周期上下文压缩协议（`ContextBuilder`）

每次唤醒将所有白名单币种压缩为统一组合快照（目标 **`< 3,500 Tokens`**），支持横向强弱共振比较：
- **纯 NumPy 技术指标**（`indicators.py`）：`EMA(20/50/200)`、`ATR(14)`、`RSI(14)`、`MACD(12,26,9)`、布林带宽度百分位、日内 `VWAP` 偏离度、基于近期 K 线的 `Swing High/Low` 结构位、Volume Profile（`POC / VAH / VAL`）。
- **衍生品与资金博弈**：资金费率、`OI` 多周期变化、大户多空比变化、`15m / 1h` CVD 背离提示、前 20 档盘口深度失衡。
- **精简 OHLCV 序列**：按 `tickSize` 格式化，仅保留近期 `15m` / `1H` 窗口以控制 Token 体积。
- **横向相对强弱 (`relative_strength`)**：`1H / 4H / 24H` 涨跌幅及相对强弱对比。

### 3.3 异步宏观与快讯避险管线（`NewsMacroWorker`）

完全异步后台运行并严格遵循 **Fail-Open**（外部源超时/失败不阻塞交易）：

- **信息源**：
  - 恐惧与贪婪指数（Fear & Greed Index）。
  - 7 个 RSS / Atom 源：`CoinDesk`、`Cointelegraph`、`TheBlock`、`Decrypt`、`Google News BreakingWire`、`Federal Reserve`（`[Fed]`）、`SEC`（`[SEC]`），自动过滤超过 **`6` 小时**的陈旧新闻并按标题哈希去重。
- **分级降频与停机免打扰**：
  - **轮询周期 `300s`（5 分钟）**，常规巡检周期 **`1800s`（30 分钟）**。
  - **纯内存生产-消费缓冲（`deque(maxlen=30)`，不落盘）**：RSS 轮询仅将去重后的新闻写入内存容器 `_news_buffer`，绝不写 SQLite；**容器为空时绝不调用副脑**。
  - **固定 1 小时批量消费**：到达 `active_recon_interval_sec = 3600s`（1 小时）周期且容器非空时，一次性取出并清空容器，调用 1 次 `HELPER_NEWS` 汇总风险；调用失败也会推进计时器并清空本批，避免 5m 死循环重试。
  - **极严紧急快讯兜底（30m 冷却）**：仅当命中系统性危机特征（`CRITICAL_URGENT_PATTERN`：脱锚/破产/暂停提现或交易/交易所或主网桥被黑/巨额盗窃/紧急降息/闪崩）或 `[Fed]`/`[SEC]` 官网关键公告动作（`OFFICIAL_CRITICAL_PATTERN`）且距上次紧急唤醒 `>= 1800s` 时，立即触发一次消费并带出当前容器内全部积压新闻。普通媒体提及 `Fed`/`SEC`/`CPI`/`tariff`/`crash` 均归入 1 小时缓冲，彻底避免标题党刷频。
  - **停机跳过**：当引擎处于 `STOPPED` 或 `HALTED_CIRCUIT_BREAKER` 时，直接跳过 RSS 抓取与副脑 LLM 调用。
- **只读联网情报与防价格污染**：`HELPER_NEWS` 是唯一允许启用只读 Web Search（`enable_web_search=True`）的角色；严格禁止引用网页中的陈旧币价或技术点位（实时价格仅以币安 WebSocket 为准），输出纯英文结构化 `NewsHazardOutput`（`NORMAL` / `UPCOMING_HIGH_IMPACT_EVENT` / `BLACK_SWAN_ALERT`）。若判定 `BLACK_SWAN_ALERT` 且 `confidence >= 0.75` 且当前有持仓，立即投递 `P1 MACRO_BLACK_SWAN`。

---

## 4. 生命周期状态机、唤醒调度与进程可靠性

### 4.1 引擎生命周期状态机

```mermaid
stateDiagram-v2
    [*] --> STOPPED
    STOPPED --> RECONCILING: 启动引擎
    RECONCILING --> RUNNING: 初始化与双向对账成功
    RECONCILING --> PAUSED_NO_NEW_ENTRIES: 初始化或对账异常降级
    RUNNING --> PAUSED_NO_NEW_ENTRIES: 暂停开新仓
    PAUSED_NO_NEW_ENTRIES --> RUNNING: 恢复运行
    RUNNING --> COOLDOWN_DAILY_LOSS: 单日回撤 >= daily_dd_pct
    COOLDOWN_DAILY_LOSS --> RUNNING: 冷却时长到期 (UTC 校验)
    RUNNING --> HALTED_CIRCUIT_BREAKER: 总高点回撤 >= max_dd_pct
    PAUSED_NO_NEW_ENTRIES --> HALTED_CIRCUIT_BREAKER: 总高点回撤 >= max_dd_pct
    RUNNING --> STOPPED: 停止 / 模式切换 / 重置 / Kill Switch
    PAUSED_NO_NEW_ENTRIES --> STOPPED: 停止 / 模式切换 / 重置 / Kill Switch
    COOLDOWN_DAILY_LOSS --> STOPPED: 停止 / 模式切换 / 重置 / Kill Switch
    HALTED_CIRCUIT_BREAKER --> PAUSED_NO_NEW_ENTRIES: 人工手动解除熔断
```

### 4.2 五级优先唤醒与 `Single-Flight` 并发锁

`WakeupScheduler` 使用优先队列 + 防抖合并 + 异步互斥锁 `execution_lock()`（同时用于序列化 **AI 决策执行、出入金记账、币安划转同步与数据库重置**）：

| 优先级 | 触发类型 | 触发条件 | 冷却 / 防抖 |
| :---: | :--- | :--- | :--- |
| **P0** | `ORDER_FILL_OR_CLOSE` | 限价单成交、止盈/止损触发、强平或外部手工平仓 | 立即唤醒（`0.5s` 合并窗口） |
| **P0** | `MANUAL_WAKE` | 用户在后台点击「手动唤醒 AI」 | 立即唤醒 |
| **P1** | `MACRO_BLACK_SWAN` | `HELPER_NEWS` 判定 `BLACK_SWAN_ALERT` 且当前有持仓 | 同小时去重，全局冷却 `10m` |
| **P2** | `PRICE_WATCH_HIT` | 实时标记价命中 AI 自设的 `PriceWatchAlert` | 单闹钟冷却 `3m`，触发后置 `TRIGGERED` |
| **P3** | `VOLATILITY_OI_ANOMALY` | 满足任一：① `1m` 急涨跌 `>= 1.8%` 或 `5m >= 2.2%`；② `5m` 实体 `>= 2.0%` / 振幅 `>= 2.5%` / 放量 `> 4x MA20` 且振幅 `>= 1.5%`；③ `15m` 振幅 `> 2x` 均值 / 放量 `> 3x MA20` / `OI` 变动 `> 3%`。唤醒主脑前先由辅助脑执行限时（`45s`）fail-open 闪查归因（`ANOMALY_WEB_RECON`，带 `30m` 全局冷却并顺带消费内存新闻容器） | 单币种冷却 `15m`，全局最小间隔 `2m` |
| **P4** | `ADAPTIVE_HEARTBEAT` | 有持仓或未成交开仓挂单：`15m` 收线触发；完全空仓无挂单：`1H` 收线触发 | 若前 `3m` 内刚完成高优唤醒则跳过 |

### 4.3 单实例锁、端口递增、优雅排空与重启恢复

- **单实例文件锁**：启动时对 `<DATA_DIR>/.server.lock` 获取非阻塞排他 `fcntl.flock`，防止双进程同时操作同一 SQLite 库或交易所账户。
- **自动端口递增**：默认从 `TRADE_AGENT_PORT`（`8000`）起尝试绑定，遇占用自动递增（最多 `TRADE_AGENT_MAX_PORT_TRIES`，默认 `100`），实时写入 `<DATA_DIR>/.active_port` 与 `.server.pid`。
- **无强杀优雅排空**：`stop.sh`、`stop_engine()`、`switch_mode()`、`reset_database()` 以及 `systemd`（`KillMode=process` + `TimeoutStopSec=infinity`）均阻塞等待所有在途 AI 决策、后台复盘任务与 `LLMRouter.wait_until_idle()` 完成后才退出；无头 `agy` 子进程以 `start_new_session=True` 运行，防止父进程退出信号误杀在途推理。
- **崩溃/重启恢复**：启动时自动执行 K 线缓存预热、过期冷却自动解除、卡死 `RECONCILING` 自愈、实盘启动双向对账与划转同步、未复盘已平仓单自动补齐复盘；限价开仓单的 `leverage` / `initial_risk_usdt` 与模拟盘资金费率槽 `last_funding_slot` 均持久化至 SQLite 防重启丢失或重复扣费。

---

## 5. AI 认知层、策略风格预设与 LLM 路由

### 5.1 三层记忆与经验库作用域

1. **活跃交易剧本 (`ActiveTradeThesis`)**：绑定每笔活跃持仓/挂单，记录市场状态、大周期偏向、入场逻辑、失效位、分批止盈计划与最新复核笔记。
2. **价格关注闹钟 (`PriceWatchAlert`)**：支持 `ABOVE` / `BELOW` / `ENTER_ZONE`，避免垃圾时间频繁轮询或追高。
3. **平仓复盘日记 (`TradeReflection`)**：平仓后异步计算 `MAE / MFE / R-Multiple` 与持仓时长，提炼可执行的 `actionable_rule`；每次主脑唤醒检索**最近 3 条 + 同 `regime_tag` 匹配 2 条**（最多 5 条）。
   - **作用域规则**：`PAPER` 与 `LIVE` **严格隔离**（互不混用；注：`LIVE` 下的 `DEMO` 与 `MAINNET` 共用 `mode='LIVE'`）。同一模式内跨币种、跨策略风格、跨大模型切换通用。

### 5.2 提示词语言约定、多空双向与策略风格预设

- **统一英文提示词**：所有运行时发送给 LLM 的系统提示词、无头指令、重试提示、触发摘要与默认宏观/复盘兜底文案统一使用纯英文（由自动化测试强制校验零中文字符），提高指令遵循稳定度与 Token 效率。
- **多空双向对称**：提示词要求结合多周期趋势与 `relative_strength` **做多最强势币种、做空最弱势币种**；硬风控与双模式执行层对 `LONG` / `SHORT` 完全对称支持。
- **三档可切换策略风格预设**（单真相源位于 `backend/app/domain/models.py` 的 `STRATEGY_STYLE_PRESETS`，可一键套用并在后台继续微调）：

| 预设档位 (`StrategyStyle`) | 默认收益模式 | 最高杠杆 | 单笔风险 | 组合风险敞口 | 最大并发仓 | 最小止损距离 | 单币/总保证金上限 | 日回撤/冷却 | 总熔断回撤 | 最低净 R:R | 风格指令侧重点 |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :--- |
| **`CONSERVATIVE`**（保守） | `SIMPLE` | `6x` | `1.0%` | `2.5%` | `1` | `0.40%` | `25% / 50%` | `3.0% / 18h` | `12.0%` | `2.0` | 严控回撤优先；须 4H+1H 严格共振，宏观非 `NORMAL` 观望 |
| **`BALANCED`**（平衡，默认） | `COMPOUND` | `15x` | `2.0%` | `5.0%` | `2` | `0.30%` | `40% / 80%` | `6.0% / 12h` | `25.0%` | `1.5` | 机构波段默认档；顺大势回踩确认，平衡频率与盈亏比 |
| **`AGGRESSIVE`**（进取） | `COMPOUND` | `20x` | `3.0%` | `8.0%` | `3` | `0.25%` | `55% / 90%` | `9.0% / 8h` | `35.0%` | `1.2` | 趋势延续 + 区间极值/动量突破，积极使用限价埋伏单 |
| **`CUSTOM`**（自定义） | 不覆盖 | 用户自定 | 用户自定 | 用户自定 | 用户自定 | 用户自定 | 用户自定 | 用户自定 | 用户自定 | 用户自定 | 自由组合参数并支持可选 `custom_strategy_prompt`（≤2000 字，仍受硬风控约束） |

> 所有预设均保持 `allow_pyramiding = False`（默认关闭顺势加仓）并保留用户自定义的手续费与滑点设置。

### 5.3 LLM 多模型路由（`LLMRouter`）

- 支持 **OpenAI 兼容接口**（含 DeepSeek / OpenRouter / 自定义 Base URL）、**Anthropic Claude**、**Google Gemini** 与免 API Key 的本地 **`agy_cli`**（Antigravity CLI 无头模式）。
- **超时与错误诊断**：
  - 主操盘手（`CHIEF_TRADER`）：**`300s`（5 分钟）**（同时覆盖 HTTP API 与 `agy_cli`）。
  - 辅助脑（`HELPER_NEWS` / `HELPER_REFLECTION`）与连通测试：HTTP 默认 **`45s`**，`agy_cli` 默认 **`120s`**（`ANOMALY_WEB_RECON` 外层限时 `45s` fail-open）。
  - 捕获异常时强制携带异常类名（例如 `ReadTimeout (timeout=300s)` / `TimeoutError: agy CLI timed out after 300s`），避免空消息异常被吞成模糊提示。
- **重试策略**：JSON/Schema 解析失败（`PARSE_ERROR`）自动带报错信息重试 `1` 次；HTTP `400` 扩展参数不兼容（如 `web_search` / `response_format`）或旧版 `agy` 标志不识别时自动降级重试 `1` 次。网络超时/限流/`5xx` 报错则安全跳过本轮（不乱下单，既有止损单保持有效）。
- **`agy_cli` 隔离与即用即清**：每次推理在空的 `tempfile.TemporaryDirectory`（`cwd=tmp_cwd`）中执行，启用 `AGY_CLI_NONINTERACTIVE_HEADLESS=true` 与 `--sandbox`（绝不把 `cwd` 设为项目目录，防止加载 `AGENTS.md` 扫描代码）；返回后在 `finally` 中 fail-open 执行 `agy conversations clean --yes <conversation_id>` 清理本次临时会话，避免对话记录膨胀（调试时可设 `AGY_CLI_KEEP_CONVERSATIONS=1` 保留）。
- 仅记录 Token 计数（`prompt_tokens` / `completion_tokens` / `cached_tokens`）与 `latency_ms` 供日志排查，不做美元计费统计。

### 5.4 结构化决策输出 JSON Schema

```json
{
  "market_assessment": "BTC 4H uptrend intact; 1H pulling back to 96,200 support with stabilizing CVD. ETH lags BTC; SOL funding elevated.",
  "inner_monologue": "Wait for pullback fill via limit long rather than chasing extended candles. SL sits beyond swing low with ATR buffer.",
  "actions": [
    {
      "action": "PLACE_LIMIT_ENTRY",
      "symbol": "BTCUSDT",
      "side": "LONG",
      "leverage": 5,
      "limit_price": 96350.0,
      "risk_pct": 1.5,
      "qty": null,
      "stop_loss": 95480.0,
      "take_profits": [
        { "price": 97900.0, "close_pct": 50 },
        { "price": 99200.0, "close_pct": 50 }
      ],
      "expire_minutes": 180,
      "thesis": {
        "market_regime": "TRENDING_UP",
        "htf_bias": "BULLISH",
        "entry_logic": "4H bull structure + 1H POC retest + 15m pullback",
        "invalidation_price": 95480.0,
        "expected_horizon": "4h-24h",
        "confidence": 0.72
      }
    }
  ]
}
```

| 动作名 | 必填关键字段 | 说明 |
| :--- | :--- | :--- |
| `OPEN_MARKET` | `symbol`, `side`, `leverage`, `risk_pct` 或 `qty`, `stop_loss`, `take_profits[]`, `thesis` | 市价开仓并原子挂载止损与分批止盈 |
| `PLACE_LIMIT_ENTRY` | 同上 + `limit_price`, `expire_minutes` | 限价埋伏单，过期自动撤单 |
| `MODIFY_TPSL` | `symbol`, `new_stop_loss`(可选), `new_take_profits[]`(可选), `reason` | 收紧止损或调整止盈（严禁放大止损） |
| `PARTIAL_CLOSE` | `symbol`, `close_pct` (`1~99`), `reason` | 市价减仓并同步缩减止损数量 |
| `CLOSE_POSITION` | `symbol`, `reason` | 市价全平并撤销关联保护单 |
| `CANCEL_PENDING_ORDER` | `order_id`, `reason` | 撤销未成交限价开仓单 |
| `UPSERT_PRICE_ALERT` | `symbol`, `direction`, `price_low`, `price_high`, `intent_note`, `expire_minutes` | 新增/更新价格唤醒闹钟 |
| `DELETE_PRICE_ALERT` | `alert_id`, `reason` | 删除价格唤醒闹钟 |
| `WAIT_NO_ACTION` | `reason` | 本轮观望 |

---

## 6. 确定性硬风控引擎与资金账户体系

硬风控引擎（`RiskEngine`）位于 `backend/app/risk/risk_engine.py`，全链路严格使用 `Decimal` 计算，LLM 绝无权限绕过。

### 6.1 核心硬风控规则（Rule 0 ~ Rule 6）

- **Rule 0（独立本金配额与下单基数）**：记有效本金池为 $P$，累计已提取利润为 $W_p$，留存已实现盈亏 $R_{\text{net}} = \text{PnL}_{\text{realized}} - W_p$，总权益 $E_{\text{current}} = P + R_{\text{net}} + \text{PnL}_{\text{unrealized}}$：
  - `COMPOUND`（自动复利）：$E_{\text{base}} = P + R_{\text{net}} + \min(0, \text{PnL}_{\text{unrealized}})$（不提前放大未落袋浮盈，立即承认浮亏）。
  - `SIMPLE`（单利锁利）：锁定利润 $P_{\text{locked}} = \max(0, R_{\text{net}})$，$E_{\text{base}} = P + \min(0, R_{\text{net}}) + \min(0, \text{PnL}_{\text{unrealized}})$。
  - `LIVE` 模式额外守卫：币安真实合约可用余额必须满足 $\text{available} \ge \text{Margin}_{\text{required}} \times 1.05$。
- **Rule 1（强制止损、最小距离与强平安全垫）**：开仓必带合法方向 `stop_loss`；满足 $|P_{\text{entry}} - P_{\text{sl}}| / P_{\text{entry}} \ge d_{\min}$ 且 $|P_{\text{entry}} - P_{\text{sl}}| \le 0.70 \times |P_{\text{entry}} - P_{\text{liq}}|$（不满足时自动尝试降杠杆，仍不满足则硬拒绝）。
- **Rule 2（以损定量）**：有效风险率 $r_{\text{eff}} = \min(\text{risk\_pct}, r_{\text{single}})$，单笔最大数量 $Q_{\max} = \frac{E_{\text{base}} \cdot r_{\text{eff}}}{|P_{\text{entry}} - P_{\text{sl}}| + 2 \cdot P_{\text{entry}} \cdot f_{\text{taker}}}$；最终数量按交易所 `stepSize` **向下取整** 并校验 `minQty` / `minNotional`。
- **Rule 3（杠杆与保证金上限）**：$1 \le L \le L_{\max}$；单币保证金占用 `<= max_symbol_margin_pct`；总保证金占用 `<= max_total_margin_pct`。
- **Rule 4（组合总敞口预算）**：并发持仓与挂单币种数 `<= max_concurrent_positions`；总在险敞口 $\sum R_{\text{open}, i} + R_{\text{new}} \le r_{\text{portfolio}} \cdot E_{\text{base}}$。止损推至保本位（覆盖双边手续费）后该仓 $R_{\text{open}, i} = 0$，释放风险预算。
- **Rule 5（反马丁格尔与严禁扩大止损）**：严禁浮亏加仓；`MODIFY_TPSL` 多单禁止下移止损、空单禁止上移止损，且新止损不得穿越当前标记价。
- **Rule 6（双重回撤熔断）**：
  - 单日回撤 $\ge d_{\text{daily}}$：撤销开仓挂单并进入 `COOLDOWN_DAILY_LOSS`（持续 `cooldown_hours`）。
  - 总高点回撤 $\ge d_{\text{max}}$：执行 `emergency_close_all()` 并锁定 `HALTED_CIRCUIT_BREAKER` 等待人工解除。
  - **出入金基线等比例缩放**：划转导致 `active_equity` 从 $E_{\text{before}}$ 变为 $E_{\text{after}}$ 时，先对齐 UTC 零点再按 $\text{scale} = E_{\text{after}} / E_{\text{before}}$ 缩放 `hwm_equity_usdt` 与 `day_start_equity_usdt`，使出入金瞬间总回撤%与当日回撤%严格不变。

### 6.2 币安专属账户自动同步与 `NAV / TWR%`

- **双模式完全隔离**：`capital_accounts` 按 `mode`（`PAPER` / `LIVE`）主键隔离存储本金池、已提利润、基金总份额 `nav_shares`、回撤基线、币安划转同步水位 `last_transfer_sync_ms` 与防回溯底线 `sync_floor_ms`；切换模式或重置模拟盘互不覆盖。
- **交易所为资金真相源（`LIVE`）**：推荐使用币安独立子账户并把 U 本位合约钱包全部 USDT 交给 AI；系统实时读取币安 `walletBalance` 与 `unrealizedProfit` 计算真实已实现盈亏（自动包含真实手续费、资金费率、返佣等）。
- **免手动出入金自动初始化**：切入 `LIVE`、保存币安凭证或打开总览页时，若账本为空且未锚定水位：
  - 若合约钱包 `USDT > 0`，自动按全部余额初始化本金池、`nav_shares` 与回撤基线，并锚定 `sync_floor_ms` / `last_transfer_sync_ms`（防回溯旧流水）；
  - 若合约钱包 `USDT == 0`，保持 `0` 等待状态，后续划入资金后自动完成初始化。
- **全类型划转幂等同步**：在每次 AI 决策前、触发回撤熔断/冷静前、启动对账及每 `60s` 维护循环中，无 `incomeType` 过滤分页调用 `fapiPrivateGetIncome`（仅取 `USDT`），自动识别 `TRANSFER`、`INTERNAL_TRANSFER`、`COIN_SWAP_DEPOSIT/WITHDRAW`、`WELCOME_BONUS` 等全部非交易资金流水并忽略 `REALIZED_PNL`/`COMMISSION`/`FUNDING_FEE`/`COMMISSION_REBATE` 等交易流水，按 `(mode, exchange_tran_id)` 严格幂等入账并写入只追加 `capital_transfers` 审计表。
- **批量划转精确反推与防误熔断**：批量同步多笔划转时按 `wallet_before_batch = ex_wallet - net_new` 反推划转前真实已实现盈亏，保证 `NAV / TWR%` 零稀释且 Rule 6 基线等比例缩放；触发回撤熔断/冷静前强制先同步币安流水，避免用户在币安大额提现后误触发停机。
- **已移除手动出入金入口**：系统不再提供手动入金/出金/对齐起点按钮与接口（`POST /api/capital/transfer`、`POST /api/capital/init-from-binance` 已移除）；`LIVE` 模式下 `initial_principal_usdt` 只读锁定，`PAPER` 模拟盘在无交易前可修改初始本金，产生记录后通过「重置模拟盘」调整。

### 6.3 小本金实盘最小下单门槛参考

交易所对永续合约有硬性 `minNotional` 限制（默认值见 `models.py`，实盘以 `exchangeInfo` 为准）：

| 交易对 | 最小下单量 (`minQty`) | 最小名义价值 (`minNotional`) | 小本金建议 |
| :--- | :---: | :---: | :--- |
| `BTCUSDT` | `0.001 BTC` | `100 USDT` | `50~200 USDT` 阶段以损定量易低于 `100 USDT` 被拦截，建议积累后再加入 |
| `ETHUSDT` | `0.001 ETH` | `20 USDT` | 适合小本金起步 |
| `SOLUSDT` | `0.01 SOL` | `5 USDT` | 颗粒度最细，对小本金最友好 |

---

## 7. 双模式执行层、原子 Bracket 与状态对账

### 7.1 统一 `IBroker` 抽象协议

`PaperBroker` 与 `BinanceLiveBroker` 实现统一 `IBroker` 协议：`initialize`、`get_account_balance`、`get_positions`、`get_open_orders`、`set_leverage_and_margin_mode`、`open_bracket_order`、`place_limit_bracket_order`、`update_tpsl`、`close_position`、`cancel_order`、`emergency_close_all`。

### 7.2 `PaperBroker`（真实盘面本地模拟撮合）

直接基于币安主网实时行情撮合：市价按 `best_ask/best_bid` 叠加滑点（默认 `2 bps`），限价仅在盘口真正击穿时成交；每秒 `markPrice@1s` 检查强平与止盈止损；按 `maker_fee=0.02%` / `taker_fee=0.05%` 计费；每 UTC `00:00 / 08:00 / 16:00` 幂等结算资金费率。

### 7.3 `BinanceLiveBroker`（币安实盘引擎）

- **轻量化单模块 CCXT**：仅在 `execution/ccxt_utils.py` 中导入 `from ccxt.async_support.binanceusdm import binanceusdm`（严禁顶层 `import ccxt`）。
- **双环境支持**：`MAINNET` 连接 `fapi.binance.com`；`DEMO` 经 `enable_demo_trading(True)` 连接币安统一模拟交易 `demo-fapi.binance.com`（`https://demo.binance.com`），衍生品情绪数据仍拉取主网公开接口。
- **专用代理隔离**：WebUI 加密配置的 `proxy_url_enc` 或 `BINANCE_PROXY` 支持 HTTP / HTTPS / SOCKS4 / SOCKS5（含 `socks5h` 远端 DNS，`aiohttp_trust_env=False`），严格仅用于 CCXT 与币安行情 WS，绝不注入 `LLMRouter` 或 `NewsMacroWorker`。
- **`ta_` 前缀隔离**：所有系统订单 `newClientOrderId` 带 `ta_` 前缀，绝不误管/误撤用户在币安 App 的手工订单。
- **原子 Bracket 与先挂后撤**：
  - 开仓主单成交后立即挂载 `STOP_MARKET`（`workingType="MARK_PRICE"`, `reduceOnly=True`，走 CCXT v4 `algoOrder` 端点）；重试 `3` 次仍失败则立即市价 `reduceOnly` 平仓回滚并抛出 `BracketRollbackError`。
  - `update_tpsl` 更新止损时**先挂新止损单，确认成功后再撤旧止损单**，杜绝裸奔窗口。
- **SQLite 外键写入顺序**：启用 `PRAGMA foreign_keys = ON` 后，落库任何关联 `position_id` 的订单前必须先执行 `upsert_position()` 再执行 `upsert_order()`。

### 7.4 双向状态对账与容灾 (`StateReconciler`)

启动时及每 `60s` 运行一次三阶段对账：
- **Phase 0（限价挂单对账）**：检测停机期间已成交或外部撤销的 `ta_` 限价单，过期自动撤单，已成交则自动接管并补挂止损保护。
- **Phase 1（活跃持仓对账）**：外部/手工全平自动拉取成交明细结转并补触发复盘；部分止盈自动结算盈亏并按剩余数量重置止损单；发现持仓缺失止损单则按 `invalidation_price` 补挂（已跌破则立即市价保护平仓）。
- **Phase 2（孤儿 `ta_` 持仓接管）**：自动接管归属本系统的未入库持仓并确保有止损保护，忽略纯手工无关仓位。

---

## 8. SQLite (WAL) 数据库表结构（10 张核心表）

默认路径 `./data/trade_agent.db`（可通过 `TRADE_AGENT_DATA_DIR` / `TRADE_AGENT_DB_PATH` 覆盖）。连接时固定执行：
```sql
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA foreign_keys = ON;
PRAGMA cache_size = -16000;
```

```sql
-- 1. 系统运行配置表
CREATE TABLE IF NOT EXISTS system_config (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    engine_state TEXT NOT NULL DEFAULT 'STOPPED',
    execution_mode TEXT NOT NULL DEFAULT 'PAPER',          -- 'PAPER' | 'LIVE'
    capital_mode TEXT NOT NULL DEFAULT 'COMPOUND',         -- 'COMPOUND' | 'SIMPLE'
    strategy_style TEXT NOT NULL DEFAULT 'BALANCED',       -- 'CONSERVATIVE' | 'BALANCED' | 'AGGRESSIVE' | 'CUSTOM'
    custom_strategy_prompt TEXT NOT NULL DEFAULT '',       -- 可选自定义策略补充指令（CUSTOM 模式下注入）
    initial_principal_usdt REAL NOT NULL DEFAULT 1000.0,
    whitelist_symbols_json TEXT NOT NULL DEFAULT '["BTCUSDT","ETHUSDT","SOLUSDT"]',
    risk_params_json TEXT NOT NULL,
    llm_config_json TEXT NOT NULL,                         -- chief / helper 的 provider, model, base_url, api_key_enc
    binance_api_key_enc TEXT,
    binance_api_secret_enc TEXT,
    binance_env TEXT NOT NULL DEFAULT 'MAINNET',           -- 'MAINNET' | 'DEMO'
    proxy_url_enc TEXT,                                    -- 仅 CCXT / 币安 WS 使用的加密代理 URL
    last_funding_slot TEXT,                                -- 模拟盘 8h 资金费率结算幂等槽
    admin_password_hash TEXT NOT NULL,                     -- 首次部署为空字符串，由 /api/auth/setup 原子写入
    cooldown_until TEXT,
    hwm_equity_usdt REAL NOT NULL DEFAULT 1000.0,
    day_start_equity_usdt REAL NOT NULL DEFAULT 1000.0,
    day_start_date_utc TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- 2. 净值与资金曲线快照表
CREATE TABLE IF NOT EXISTS equity_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    mode TEXT NOT NULL,                                    -- 'PAPER' | 'LIVE'
    timestamp TEXT NOT NULL,
    principal_usdt REAL NOT NULL,
    realized_pnl_usdt REAL NOT NULL,
    unrealized_pnl_usdt REAL NOT NULL,
    locked_profit_usdt REAL NOT NULL DEFAULT 0.0,
    equity_total_usdt REAL NOT NULL,
    sizing_base_usdt REAL NOT NULL,
    used_margin_usdt REAL NOT NULL,
    open_risk_usdt REAL NOT NULL,
    hwm_usdt REAL NOT NULL,
    drawdown_pct REAL NOT NULL,
    total_fees_usdt REAL NOT NULL DEFAULT 0.0,
    total_funding_usdt REAL NOT NULL DEFAULT 0.0,
    nav REAL NOT NULL DEFAULT 1.0
);
CREATE INDEX IF NOT EXISTS idx_equity_ts ON equity_snapshots(mode, timestamp DESC);

-- 3. 双模式独立资金账户表
CREATE TABLE IF NOT EXISTS capital_accounts (
    mode TEXT PRIMARY KEY,                                 -- 'PAPER' | 'LIVE'
    principal_usdt REAL NOT NULL DEFAULT 1000.0,
    withdrawn_profit_usdt REAL NOT NULL DEFAULT 0.0,
    nav_shares REAL NOT NULL DEFAULT 1000.0,
    hwm_equity_usdt REAL NOT NULL DEFAULT 1000.0,
    day_start_equity_usdt REAL NOT NULL DEFAULT 1000.0,
    day_start_date_utc TEXT NOT NULL,
    last_transfer_sync_ms INTEGER,
    sync_floor_ms INTEGER,
    updated_at TEXT NOT NULL
);

-- 4. 只追加出入金流水审计表
CREATE TABLE IF NOT EXISTS capital_transfers (
    id TEXT PRIMARY KEY,
    mode TEXT NOT NULL,                                    -- 'PAPER' | 'LIVE'
    transfer_type TEXT NOT NULL,                           -- 'DEPOSIT' | 'WITHDRAW'
    source TEXT NOT NULL DEFAULT 'MANUAL',                 -- 'MANUAL' | 'BINANCE_SYNC'
    exchange_tran_id TEXT,
    amount_usdt REAL NOT NULL,
    from_profit_usdt REAL NOT NULL DEFAULT 0.0,
    from_principal_usdt REAL NOT NULL DEFAULT 0.0,
    principal_before REAL NOT NULL,
    principal_after REAL NOT NULL,
    equity_before REAL NOT NULL,
    equity_after REAL NOT NULL,
    nav_before REAL NOT NULL DEFAULT 1.0,
    nav_after REAL NOT NULL DEFAULT 1.0,
    note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_transfers_mode_ts ON capital_transfers(mode, created_at DESC);
CREATE UNIQUE INDEX IF NOT EXISTS idx_transfers_mode_tran_id
    ON capital_transfers(mode, exchange_tran_id) WHERE exchange_tran_id IS NOT NULL;

-- 5. 活跃与历史交易剧本表
CREATE TABLE IF NOT EXISTS trade_theses (
    id TEXT PRIMARY KEY,
    mode TEXT NOT NULL,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,                                    -- 'LONG' | 'SHORT'
    status TEXT NOT NULL,                                  -- 'PENDING' | 'ACTIVE' | 'CLOSED' | 'CANCELLED'
    market_regime TEXT NOT NULL,
    htf_bias TEXT NOT NULL,
    entry_logic TEXT NOT NULL,
    invalidation_price REAL NOT NULL,
    tp_stages_json TEXT NOT NULL,
    expected_horizon TEXT NOT NULL,
    confidence REAL NOT NULL,
    latest_management_note TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_theses_status ON trade_theses(mode, status);

-- 6. 持仓与完整成交周期表
CREATE TABLE IF NOT EXISTS positions (
    id TEXT PRIMARY KEY,
    thesis_id TEXT NOT NULL REFERENCES trade_theses(id),
    mode TEXT NOT NULL,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,
    status TEXT NOT NULL,                                  -- 'OPEN' | 'CLOSED' | 'LIQUIDATED' | 'CLOSED_EXTERNAL'
    leverage INTEGER NOT NULL,
    margin_mode TEXT NOT NULL DEFAULT 'ISOLATED',
    qty_open REAL NOT NULL,
    qty_remaining REAL NOT NULL,
    avg_entry_price REAL NOT NULL,
    avg_exit_price REAL,
    initial_stop_loss REAL NOT NULL,
    current_stop_loss REAL NOT NULL,
    liquidation_price REAL NOT NULL,
    margin_used_usdt REAL NOT NULL,
    initial_risk_usdt REAL NOT NULL,
    realized_pnl_usdt REAL NOT NULL DEFAULT 0.0,
    unrealized_pnl_usdt REAL NOT NULL DEFAULT 0.0,
    fees_paid_usdt REAL NOT NULL DEFAULT 0.0,
    funding_paid_usdt REAL NOT NULL DEFAULT 0.0,
    mae_price REAL,
    mfe_price REAL,
    r_multiple REAL,
    close_reason TEXT,
    opened_at TEXT NOT NULL,
    closed_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_positions_mode_status ON positions(mode, status);
CREATE INDEX IF NOT EXISTS idx_positions_opened ON positions(mode, opened_at DESC);

-- 7. 委托与成交订单表
CREATE TABLE IF NOT EXISTS orders (
    id TEXT PRIMARY KEY,
    client_order_id TEXT NOT NULL UNIQUE,                  -- 'ta_' 前缀
    exchange_order_id TEXT,
    position_id TEXT REFERENCES positions(id),
    thesis_id TEXT REFERENCES trade_theses(id),
    mode TEXT NOT NULL,
    symbol TEXT NOT NULL,
    order_purpose TEXT NOT NULL,                           -- 'ENTRY' | 'STOP_LOSS' | 'TAKE_PROFIT' | 'PARTIAL_CLOSE' | 'CLOSE' | 'ROLLBACK'
    order_type TEXT NOT NULL,                              -- 'MARKET' | 'LIMIT' | 'STOP_MARKET' | 'TAKE_PROFIT_MARKET'
    side TEXT NOT NULL,                                    -- 'BUY' | 'SELL'
    reduce_only INTEGER NOT NULL DEFAULT 0,
    requested_price REAL,
    stop_price REAL,
    avg_fill_price REAL,
    qty REAL NOT NULL,
    filled_qty REAL NOT NULL DEFAULT 0.0,
    fee_usdt REAL NOT NULL DEFAULT 0.0,
    status TEXT NOT NULL,                                  -- 'NEW' | 'PARTIALLY_FILLED' | 'FILLED' | 'CANCELLED' | 'EXPIRED' | 'REJECTED'
    expire_at TEXT,
    error_message TEXT,
    leverage INTEGER,                                      -- 限价开仓单杠杆快照
    initial_risk_usdt REAL,                                -- 限价开仓单初始风险额
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_orders_mode_status ON orders(mode, status);
CREATE INDEX IF NOT EXISTS idx_orders_pos ON orders(position_id);

-- 8. AI 自设价格关注闹钟表
CREATE TABLE IF NOT EXISTS price_watch_alerts (
    id TEXT PRIMARY KEY,
    mode TEXT NOT NULL,
    symbol TEXT NOT NULL,
    direction TEXT NOT NULL,                               -- 'ABOVE' | 'BELOW' | 'ENTER_ZONE'
    price_low REAL NOT NULL,
    price_high REAL NOT NULL,
    intent_note TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ACTIVE',                 -- 'ACTIVE' | 'TRIGGERED' | 'EXPIRED' | 'DELETED'
    last_triggered_at TEXT,
    expires_at TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_alerts_active ON price_watch_alerts(mode, status, symbol);

-- 9. AI 决策思考与风控审计日志表
CREATE TABLE IF NOT EXISTS ai_decision_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    mode TEXT NOT NULL,
    role TEXT NOT NULL,                                    -- 'CHIEF_TRADER' | 'HELPER_NEWS' | 'HELPER_REFLECTION'
    trigger_type TEXT NOT NULL,
    trigger_summary TEXT NOT NULL,
    model_name TEXT NOT NULL,
    market_assessment TEXT,
    inner_monologue TEXT,
    raw_actions_json TEXT,
    risk_audit_json TEXT,
    execution_results_json TEXT,
    consumed_news_json TEXT,
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    cached_tokens INTEGER NOT NULL DEFAULT 0,
    latency_ms INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL,                                  -- 'SUCCESS' | 'PARSE_ERROR' | 'API_ERROR'
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ai_logs_created ON ai_decision_logs(mode, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_ai_logs_mode_role_id ON ai_decision_logs(mode, role, id DESC);

-- 10. 平仓复盘与长期经验表
CREATE TABLE IF NOT EXISTS trade_reflections (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    position_id TEXT NOT NULL UNIQUE REFERENCES positions(id),
    mode TEXT NOT NULL,
    symbol TEXT NOT NULL,
    regime_tag TEXT NOT NULL,
    outcome_tag TEXT NOT NULL,                             -- 'WIN_EXECUTED_WELL' | 'WIN_LUCKY' | 'LOSS_NORMAL_RISK' | 'LOSS_MISTAKE' | 'BREAKEVEN'
    realized_pnl_usdt REAL NOT NULL,
    r_multiple REAL,
    mae_pct REAL,
    mfe_pct REAL,
    holding_minutes INTEGER,
    what_worked TEXT NOT NULL,
    what_failed TEXT NOT NULL,
    actionable_rule TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_reflections_regime ON trade_reflections(mode, regime_tag, created_at DESC);
```

---

## 9. Web 管理后台与 API 安全规范

### 9.1 安全与分层重置机制

- **首次部署密码初始化**：无需在 `.env` 预置密码。首次访问时 `GET /api/auth/status` 返回 `initialized: false`，前端引导至原子一次性接口 `POST /api/auth/setup`（`WHERE admin_password_hash = ''` 并发防重放）写入 Argon2id 哈希并下发 `HttpOnly + SameSite=Strict` JWT Cookie。登录接口实施 IP 级限速（`5 次/分钟` + 指数锁定）。
- **静态密钥加密**：`SecretBox`（Fernet）加密存储币安密钥、LLM API Key 与代理地址，API 响应仅返回脱敏值。密钥文件自动持久化至 `<DATA_DIR>/.master.key` 与 `.jwt.key`（权限 `0600`）。
- **币安最小权限与反向代理**：API Key 仅开启「读取 + 合约交易」，严禁开启「提现」权限；公网部署建议前置 Caddy / Nginx 终结 TLS，不裸露 8000 端口。
- **分层数据库重置 (`ResetScope`)**：调用 `POST /api/database/reset` 需传入 `confirm: "RESET"`，先优雅停机并排空全部在途 AI / 网络任务，按外键安全顺序删除并执行 `PRAGMA wal_checkpoint(TRUNCATE)` + `VACUUM` 压缩（不创建本地备份）；实盘存在本地未平仓持仓时默认拦截（除非显式传入 `allow_open_live_positions: true`）：
  - `LIVE_LEDGER`：仅清空 `LIVE`（含 Demo）账本与划转同步水位，保留配置/密钥与 `PAPER` 数据。
  - `ALL_LEDGERS`：清空 `PAPER` + `LIVE` 全部 8 张交易/日志/划转表，保留密码、模型、密钥、代理与风控配置。
  - `FACTORY_RESET`：清空全部 10 张表并重建默认种子配置，同时清除会话 Cookie 回到首次设置密码页。

### 9.2 FastAPI REST / WebSocket 接口清单

| 方法 | 路径 | 功能说明 |
| :--- | :--- | :--- |
| `GET` | `/healthz` | 无鉴权健康检查（供升级脚本与反代探测） |
| `GET` | `/api/auth/status` | 查询初始化状态与登录态 |
| `POST` | `/api/auth/setup` | 首次部署一次性设置管理员密码 |
| `POST` | `/api/auth/login` / `/logout` | 密码登录（下发 JWT Cookie）与注销 |
| `GET` | `/api/auth/me` | 校验当前会话 |
| `GET` | `/api/dashboard/summary` | 引擎状态、模式、策略风格、本金、净值、`nav`、`twr_return_pct`、划转汇总、回撤、风险敞口与宏观态势 |
| `GET` | `/api/equity/history?range=7d` | 净值快照序列（含 `nav`）与区间内出入金标记点 |
| `GET` | `/api/positions/active` | 活跃持仓 + 绑定剧本 + 保护单 |
| `GET` | `/api/positions/history?page=1` | 历史平仓明细与胜率/盈亏比/平均 R 统计 |
| `GET` | `/api/orders/pending` | 未成交限价挂单与活跃条件单 |
| `GET` | `/api/alerts` | 活跃及近期已触发价格唤醒闹钟 |
| `GET` | `/api/news/buffer` | 内存新闻容器实时快照（待消费 RSS 队列、条数/上限、轮询与消费统计及倒计时） |
| `GET` | `/api/logs/decisions?role_group=all&page=1&page_size=10` | AI 决策思考、风控审计与执行结果日志分页查询（支持 `role_group=chief\|helper\|all`、默认每页 `10` 条，并返回 `consumed_news` / `total_pages`） |
| `GET` | `/api/reflections` | 平仓复盘经验库 |
| `POST` | `/api/control/start` / `pause` / `stop` | 启动（经对账）、暂停开新仓、优雅停止（排空在途任务） |
| `POST` | `/api/control/kill-switch` | **紧急全平**（需 `confirm: "KILL"`） |
| `POST` | `/api/control/reset-breaker` | 手动解除回撤熔断锁定 |
| `POST` | `/api/control/manual-wake` | 手动立即唤醒 AI 巡检 |
| `GET / PUT` | `/api/config` | 脱敏读取与热更新配置（含 `strategy_style` / `apply_style_preset`、白名单、风控、LLM 路由、币安环境、专用代理；有交易/划转后锁定直改本金） |
| `GET` | `/api/config/agy-status` | 探测本机 `agy` 安装路径与可用模型列表 |
| `POST` | `/api/config/test-llm` | 一键测试指定角色 LLM 连通性与结构化 JSON 输出 |
| `POST` | `/api/config/test-binance` | 一键测试币安 `MAINNET`/`DEMO` 与 CCXT 代理连通性 |
| `POST` | `/api/config/switch-mode` | 在 `PAPER` / `LIVE` 间切换（排空在途任务，双模式资金账户互不覆盖） |
| `POST` | `/api/paper/reset` | 模拟盘一键重置虚拟本金与账本（不影响 `LIVE`） |
| `GET` | `/api/capital/status` | 资金概览、NAV/TWR%、同步水位及实盘币安实时钱包/可用余额（未初始化时自动触发初始化） |
| `POST` | `/api/capital/sync-binance` | 立即执行币安专属账户余额对齐与全类型划转幂等同步 |
| `GET` | `/api/capital/transfers?page=1` | 分页查询资金划转审计流水 |
| `POST` | `/api/database/reset` | 分层数据库重置（`LIVE_LEDGER` / `ALL_LEDGERS` / `FACTORY_RESET`） |
| `WS` | `/ws/stream` | 实时推送 `decision_log`、`news_buffer`、`engine_state`、`alert`、`capital_transfer`（带 JWT 鉴权） |

### 9.3 前端技术栈与 5 个核心视图

技术栈：**React 19 + Bun (`frontend/build.ts`) + 原生 CSS + Lucide Icons**，构建产物输出至 `frontend/dist/` 由 FastAPI 静态托管。
1. **总览控制台**：状态灯与启停/暂停/手动唤醒/紧急全平按钮；本金卡片在 `LIVE` 模式下展示币安钱包/可用余额并提供 **`同步币安`** 按钮（免手动出入金）；总净值卡片主展示 `TWR%` / `NAV`；纯 SVG 净值图支持切换 **`账户净值 (USDT)`**（阶梯本金虚线 + 币安同步划转圆点）与 **`策略收益 (NAV)`**；下方实时展开 **`实时新闻容器`** 卡片（来源、紧急标记、入队时间与下次定时消费倒计时）。
2. **持仓与剧本**：活跃持仓、绑定的 `ActiveTradeThesis`、保护单、未成交限价单与价格闹钟。
3. **AI 思考流**：顶部提供可展开的 **`实时新闻容器`** 状态条（默认折叠），下方将 **`主脑思考流`**（`CHIEF_TRADER`）与 **`副脑思考流`**（`HELPER_NEWS` / `HELPER_REFLECTION`）分栏独立分页展示（每页最多 10 条），副脑新闻分析卡片可查看本次消费的新闻明细；WebSocket 实时推送并按角色准确分流。
4. **战绩与复盘**：胜率/盈亏比/平均 R、历史平仓明细、**资金划转流水表** 与 AI 复盘经验卡片。
5. **系统配置**：模式切换、模拟盘初始本金（`LIVE` 自动同步币安只读锁定）、**保守 / 平衡 / 进取策略预设**与硬风控表单、主/副模型路由与 `agy` 状态探测、币安 `MAINNET / DEMO` 与专用代理配置、连通性测试、修改密码，以及底部 **「危险操作 · 数据库重置」** 卡片与二次确认弹窗。

---

## 10. 工程目录结构与跨平台部署运维规范

### 10.1 仓库目录结构

```text
trade-agent/
├── docs/ARCHITECTURE.md            # 本文档（权威设计基线）
├── backend/
│   ├── pyproject.toml              # Python >= 3.11 依赖清单
│   ├── app/
│   │   ├── main.py                 # FastAPI 入口、单实例 flock、自动端口递增与静态托管
│   │   ├── config.py               # 路径解析、SecretBox (Fernet)、Argon2 密码哈希
│   │   ├── orchestrator.py         # TradingOrchestrator：状态机、Tick/异动驱动、出入金、划转同步与重置
│   │   ├── domain/                 # enums.py / models.py (Decimal & 策略预设) / schemas.py
│   │   ├── db/                     # database.py (10 表 DDL 与迁移) / repositories.py
│   │   ├── risk/risk_engine.py     # Rule 0 ~ Rule 6、NAV 与出入金等比例缩放
│   │   ├── perception/             # binance_ws.py / derivatives_poller.py / indicators.py / context_builder.py / news_macro_worker.py
│   │   ├── scheduler/wakeup_scheduler.py
│   │   ├── cognitive/              # llm_router.py / prompts.py / trader_agent.py / reflection_worker.py
│   │   ├── execution/              # broker.py / paper_broker.py / binance_live_broker.py / ccxt_utils.py / reconciler.py
│   │   └── api/                    # auth.py / routes.py / ws_hub.py
│   └── tests/                      # 9 个测试文件（pytest 全量覆盖风控、撮合、恢复、划转、重置、部署）
├── frontend/
│   ├── build.ts                    # Bun.build 打包脚本
│   └── src/                        # App.tsx / api.ts / styles.css / components/EquityChart.tsx / pages/
├── start.sh                        # 守护进程启动（自动识别 .venv，端口自动递增）
├── stop.sh                         # 阻塞优雅停止（等待全部在途任务结束）
├── .env.example                    # 可选环境变量模板
├── AGENTS.md                       # AI 编码助手维护规范
└── README.md                       # 用户快速上手与部署指南
```

### 10.2 环境变量速查表

所有环境变量均为可选（零配置 `.env` 亦可直接启动）：

| 变量名 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `TRADE_AGENT_DATA_DIR` | `./data` | 数据目录（存放 `trade_agent.db`、`.master.key`、`.jwt.key`、`.server.lock`、`server.log`） |
| `TRADE_AGENT_DB_PATH` | `<DATA_DIR>/trade_agent.db` | 显式覆盖 SQLite 文件路径 |
| `TRADE_AGENT_FRONTEND_DIST` | `./frontend/dist` | 显式覆盖前端静态产物路径 |
| `TRADE_AGENT_HOST` | `0.0.0.0` | 服务监听地址 |
| `TRADE_AGENT_PORT` | `8000` | 起始监听端口（占用时自动向后递增） |
| `TRADE_AGENT_MAX_PORT_TRIES` | `100` | 端口递增最大尝试次数 |
| `TRADE_AGENT_OFFLINE` | `0` | 设为 `1` 时禁止连接币安 WS / REST 与外部 RSS（用于测试/离线调试） |
| `MASTER_ENCRYPTION_KEY` | 自动生成 `.master.key` | Fernet 静态加密主密钥 |
| `JWT_SECRET_KEY` | 自动生成 `.jwt.key` | Web 会话 JWT 签名密钥 |
| `BINANCE_PROXY` | 空（直连） | 仅作用于 CCXT 与币安行情 WS 的代理兜底（WebUI 配置优先） |
| `AGY_CLI_BIN` | 自动探测 | 显式指定本地 `agy` 可执行文件路径 |

### 10.3 跨平台生产运维与实盘上线清单

1. **守护进程启停**：使用 `./start.sh` 与 `./stop.sh` 管理单进程生命周期（`stop.sh` 阻塞等待全部在途 AI 推理、复盘与网络请求完成后优雅退出）。
2. **网络地域与代理**：确认宿主机能访问 `https://fapi.binance.com/fapi/v1/ping` 返回 `{}`。若所在区域返回 HTTP `451`，在 WebUI 填写 HTTP / HTTPS / SOCKS5 代理并点「测试币安连通性」。
3. **系统时钟同步**：开启 NTP（Linux 用 `chrony` 或 `systemd-timesyncd`，macOS/Windows 保持自动校时），与 UTC 误差 `< 500ms`，防止币安 `-1021` 报错。
4. **SQLite 热备**：定期使用 `sqlite3 data/trade_agent.db ".backup '/backup/trade_agent_YYYYMMDD.db'"`（切勿运行中仅 `cp` 主库而忽略 `-wal`）；如需清空 Demo 预热账本再切主网，使用系统配置页的 **`仅重置实盘 (LIVE) 账本`**。
5. **先验证后放量**：建议先在 `PAPER` 或 `LIVE (Demo)` 完成链路与策略预热；切入 `MAINNET` 后先以小额资金运行观察 **NAV (`TWR%`)** 与回撤曲线，确认稳定再通过出入金 / 币安同步逐步加金。
