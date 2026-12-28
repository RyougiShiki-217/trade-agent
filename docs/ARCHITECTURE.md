# 加密货币 AI 自主合约交易系统 —— 详细需求与系统架构设计文档

> **文档版本**：v1.0  
> **状态**：待审阅（审阅通过后启动分阶段代码实施）  
> **目标环境**：单机私有部署（`2 vCPU / 4GB RAM` Linux 云服务器）  
> **首发交易所**：Binance U 本位永续合约（USDT-M Perpetual Futures）

---

## 1. 项目愿景与已确认需求基线

本系统旨在构建一个**像真实职业交易员一样独立思考、按计划执行、懂风险控制与复盘迭代**的加密货币合约 AI 交易软件。用户仅需指派本金额度，后续的市场感知、开平仓决策、杠杆设定、限价埋伏、分批止盈、推保本损与复盘全部由 AI 全自动完成，无需人工逐笔确认；同时在底层通过不可绕过的确定性代码风控网关兜底，防止大模型偶发幻觉导致灾难性爆仓。

| 维度 | 已确认决策 | 架构影响与设计原则 |
| :--- | :--- | :--- |
| **产品定位** | 个人自用私有部署，单用户 / 单资金池 | 无多租户与计费负担，聚焦交易质量、可靠性与观测透明度 |
| **目标服务器** | `2 vCPU / 4GB RAM` Linux 云服务器（无需升级） | 单进程 Python 异步单体 + SQLite (WAL) + 静态前端托管，常驻内存控制在 `200~350 MB` |
| **目标交易所** | 首发 **Binance U 本位永续合约** | 抽象统一 `IBroker` 接口层，未来可扩展 OKX / Hyperliquid |
| **模拟与实盘模式** | **真实实时盘面本地模拟撮合 (`PaperBroker`)** + **一键切换币安实盘 (`BinanceLiveBroker`)** | 接入币安主网真实行情与盘口，规避官方 Testnet 假流动性与异常插针失真 |
| **本金配额与收益规则** | 独立本金配额制，支持 **自动复利 (`COMPOUND`)** / **单利锁利 (`SIMPLE`)** 切换 | 严格限定在 `initial_principal_usdt` 配额内运作，绝不动用币安账户其余未授权余额 |
| **选币策略** | 固定主流币白名单（默认 `BTCUSDT`、`ETHUSDT`、`SOLUSDT`，后台可配） | 高流动性、低滑点、精准盯盘，避免中小市值山寨币插针 |
| **交易周期** | 日内波段与中短线趋势结合（`4H / 1H` 定大势与结构，`15m / 5m` 找入场） | 持仓几十分钟至数天，减少高频市价手续费磨损 |
| **操盘手法与仓位模式** | 专业成熟交易员手法：市价单、限价挂单埋伏与撤改、分批止盈、推保本损 / 移动止损、自设价格唤醒闹钟；强制 **逐仓 (`ISOLATED`) + 单向持仓 (`One-Way Mode`)** | 杜绝多空锁仓内耗与连环爆仓；严禁浮亏死扛逆势加仓（反马丁格尔） |
| **感知信息源** | 币安原生多周期 K 线量价与技术指标 + 合约衍生品数据（资金费率 / OI / 大户多空比 / CVD / 盘口失衡）+ 异步宏观日历与突发快讯避险 | 盘面博弈为主，宏观黑天鹅防御为辅；外部情报源 fail-open 设计 |
| **认知与大模型架构** | **单一主操盘手 (`Chief Trader`) + 异步轻量辅助 (`Helper`)** | 主脑维护连贯交易剧本（决策耗时 `5~10s`）；辅助脑异步压缩快讯与生成平仓复盘；统一 LLM 路由支持 Claude / OpenAI / Gemini / DeepSeek / OpenRouter 并统计 Token 成本 |
| **硬风控网关** | 职业级可配置确定性代码风控保险丝（零人工审批，但代码硬拦截越界指令） | 强制挂交易所端真实止损、以损定量、组合总敞口控制、杠杆上限、禁止放大止损、单日冷却与总回撤熔断停机 |
| **交互界面** | 轻量级 Web 数据管理后台（带密码登录保护） | 提供本金/风控/模型配置、一键启停与紧急全平（Kill Switch）、净值盈亏看板、持仓挂单与活跃剧本、AI 思考与风控审计日志流；不做重型 K 线标图 |

---

## 2. 总体系统架构与 2核4G 资源规划

### 2.1 六层模块化单体架构

系统在单个 Python `asyncio` 进程内运行 6 个高内聚、低耦合的子系统，通过内存事件队列与 `SQLite (WAL)` 持久化协同工作，省去独立数据库容器、Redis、Celery 与 Node 运行时开销。

```mermaid
flowchart TD
    subgraph EXT["外部服务层"]
        BN_WS["Binance USDT-M WebSocket\n(kline / markPrice / bookTicker / aggTrade)"]
        BN_REST["Binance USDT-M REST API\n(OI / Funding / 多空比 / 交易执行)"]
        NEWS["外部情报源\n(宏观日历 / 快讯 RSS / F&G 指数)"]
        LLM["云端多模型 API\n(Claude / OpenAI / Gemini / DeepSeek / OpenRouter)"]
    end

    subgraph CORE["trade-agent 单进程异步内核 (FastAPI + Asyncio)"]
        PER["1. 感知与情报层\n(WS Hub / Derivatives Poller /\n特征压缩 / 异步快讯摘要)"]
        SCH["2. 唤醒调度与事件总线\n(优先级队列 / 防抖冷却 / Single-Flight 锁)"]
        COG["3. 认知大脑与三层记忆层\n(Chief Trader / Helper / LLM Router /\n剧本 / 价格闹钟 / 复盘经验)"]
        RSK["4. 确定性硬风控网关\n(本金配额 / 以损定量 / 杠杆与敞口 /\n反马丁 / 双重回撤熔断)"]
        EXE["5. 双模式执行与对账层\n(IBroker -> PaperBroker | BinanceLiveBroker /\n原子止损 Bracket / 60s 状态对账)"]
        DB[("SQLite (WAL 模式)\n单文件持久化")]
        WEB["6. FastAPI REST / WebSocket\n+ 静态编译 React 管理后台"]
    end

    USER["用户浏览器\n(密码认证 / 看板 / 配置 / Kill Switch)"]

    BN_WS --> PER
    BN_REST --> PER
    NEWS --> PER
    PER --> SCH
    PER -->|"实时行情与盘口"| EXE
    SCH --> COG
    COG <--> LLM
    COG <--> DB
    COG -->|"结构化 JSON 动作"| RSK
    RSK -->|"拦截日志"| DB
    RSK -->|"风控放行指令"| EXE
    EXE <--> BN_REST
    EXE -->|"成交 / 平仓事件"| SCH
    EXE <--> DB
    WEB <--> DB
    WEB -->|"启停 / 参数热更新 / 紧急全平"| EXE
    USER <-->|"HTTPS / WSS"| WEB
```

### 2.2 2核4G 服务器资源预算

| 组件 | 预计常驻内存 (RSS) | CPU 占用特征 | 优化措施 |
| :--- | :--- | :--- | :--- |
| Linux 系统与基础守护进程 | `~350 MB` | `< 5%` | 默认关闭多余服务，开启 `chrony` 时间同步 |
| Python 3.11+ / FastAPI / Uvicorn (1 worker) | `~90 MB` | `< 3%` | 单 worker 异步事件循环，避免多进程重复建立 WS 与内存状态 |
| 行情缓存与指标计算 (`collections.deque` + NumPy/Pandas 轻量计算) | `~60 MB` | `< 5%` | 每个周期仅保留最近 `300` 根 K 线滚动窗口，按需在 K 线收线时增量重算指标 |
| SQLite (WAL) 内存页缓存与连接池 | `~40 MB` | `< 2%` | 配置 `cache_size = -16000` (16MB)、`synchronous = NORMAL` |
| 异步情报抓取 / LLM HTTP 客户端 / 静态文件服务 | `~50 MB` | 脉冲低占用 | React 生产包构建为纯静态资源由 FastAPI 托管，零 Node 进程常驻 |
| **应用合计** | **`~240 MB` (峰值 `~350 MB`)** | **日常 `< 10%`** | 剩余 `> 3 GB` 内存作为 OS 页缓存与安全余量 |

> **关键约束**：`uvicorn` 必须以 `--workers 1` 运行，以确保内存中的 `Single-Flight` 互斥锁、WS 行情缓存、唤醒调度器与 `PaperBroker` 撮合状态全局唯一。

---

## 3. 感知与情报子系统设计

### 3.1 行情与衍生品数据订阅

仅订阅白名单内币种（默认 `btcusdt`, `ethusdt`, `solusdt`），极大降低带宽与解析开销：

#### WebSocket 实时流（Binance 主网 `wss://fstream.binance.com/stream`）
- `<symbol>@kline_5m`、`@kline_15m`、`@kline_1h`、`@kline_4h`：驱动多周期 K 线滑动窗口与收线唤醒。
- `<symbol>@markPrice@1s`：标记价格与实时资金费率，驱动 `PaperBroker` 强平/止损触发及浮盈浮亏精确估值。
- `<symbol>@bookTicker`：买一/卖一最优盘口报价（Best Bid / Best Ask）及挂单量，用于计算价差、盘口失衡度（Orderbook Imbalance）与 `PaperBroker` 撮合滑点。
- `<symbol>@aggTrade`：逐笔成交聚合流，仅在内存中按 `5m / 15m` 桶实时累加 **主动买入成交额（Taker Buy）** 与 **主动卖出成交额（Taker Sell）**，计算 **CVD（累计成交量差）** 与大单冲击净值，不落盘原始逐笔数据以保护磁盘与内存。

#### REST 衍生品定时轮询（每 `5m` 错峰请求，严格遵守权重限速）
- `GET /fapi/v1/fundingRate`：近期资金费率与预测下次费率。
- `GET /futures/data/openInterestHist`（`period=15m`, `limit=16`）：合约未平仓量（OI）绝对值与 `15m / 1h / 4h` 变化率。
- `GET /futures/data/topLongShortPositionRatio`（`period=15m`, `limit=8`）：大户持仓多空比（人数比与持仓量比）。
- `GET /fapi/v1/depth`（`limit=20`，按需在 AI 唤醒前拉取）：计算买卖盘口前 20 档深度失衡率（`bid_vol / ask_vol`）与显著挂单墙价格。

#### 断线重连与数据补全
- WS 连续 `15s` 无心跳或断开时触发指数退避重连（`1s -> 2s -> 4s ... -> 30s`）。
- 重连成功后立即通过 REST `GET /fapi/v1/klines` 补齐缺失 K 线窗口，标记 `market_data_stale = False` 后才允许 AI 新开仓。如果数据断流超过 `60s`，风控网关禁止新开仓（但不影响交易所端已挂载的止损单）。

### 3.2 多周期上下文压缩协议（Unified Portfolio Snapshot）

系统绝不单独针对某一个币种孤立调用 LLM，而是在每次唤醒时将**所有白名单币种**压缩成一份约 **`1,500 ~ 2,500 Tokens`** 的统一组合快照，使 AI 能够横向比较 `BTC / ETH / SOL` 的强弱共振（例如大饼关键位滞涨时不做多弱势山寨/主流币）。

每个币种压缩包含以下结构化特征：
1. **市场状态摘要（按 `4H`、`1H`、`15m`、`5m` 分层）**：
   - `EMA20 / EMA50 / EMA200` 数值、斜率及相对位置（判断多空排列/趋势加速/均值回归）。
   - `ATR(14)` 绝对值与百分比（衡量当前波动率与止损合理宽度）。
   - `RSI(14)`、`MACD(12,26,9)` 柱状体斜率、布林带宽度百分位（挤压/扩张状态）。
   - 日内 `VWAP` 锚定偏离度。
   - 基于最近 `120` 根 K 线自动提取的 **关键结构位**：`Swing Highs / Swing Lows` 支撑阻力簇、`Volume Profile` 的 `POC`（控制点）/ `VAH`（价值区高点）/ `VAL`（价值区低点）。
2. **衍生品与资金博弈特征**：
   - 当前资金费率（及年化）、最近 `15m / 1h / 4h` OI 变化百分比（区分“增仓上涨”真突破与“减仓上涨”空头回补）。
   - 大户多空持仓比变化。
   - `15m / 1h` 主动买卖量差（CVD）与价格的**背离提示**（例如价格创新高但 CVD 下降）。
   - 前 20 档盘口深度失衡比率。
3. **近期量价序列**：仅附带 **`15m` 最近 24 根（6小时）** 与 **`1H` 最近 12 根** 的精简紧凑 OHLCV 数组（小数位按交易对 `tickSize` 截断，避免无意义 Token 浪费）。
4. **横向相对强弱（Relative Strength）**：输出各白名单币种 `1H / 4H / 24H` 涨跌幅与相对 `BTC` 汇率（如 `ETH/BTC`、`SOL/BTC`）的短线动量。

### 3.3 异步宏观与快讯避险管线

外部情报由独立后台协程低频运行（绝不阻塞主交易循环，采用 **Fail-Open** 策略：若外部源超时、429 或解析失败，仅记录日志并维持上一次状态或降级为 `UNKNOWN`，不影响盘面交易）：
- **数据源（零成本公开源）**：
  - 高影响宏观财经日历 JSON/RSS（如美国 CPI、PPI、非农 NFP、FOMC 利率决议、鲍威尔讲话）。
  - 加密货币突发快讯 RSS（如主流行业媒体与交易所公告源）。
  - 恐惧与贪婪指数（Fear & Greed Index，每日刷新）。
- **处理流程**：URL/标题哈希去重 -> 关键字初筛（`BTC`, `ETH`, `SOL`, `Binance`, `SEC`, `ETF`, `hack`, `depeg`, `CPI`, `FOMC`, `war`, `tariff` 等）-> 调用轻量 **Helper 模型** 输出严格 JSON 摘要：
  - `hazard_level`: `NORMAL` | `UPCOMING_HIGH_IMPACT_EVENT` | `BLACK_SWAN_ALERT`
  - `summary`: 1~2 句精炼中文结论
  - `next_high_impact_event`: 事件名称、UTC 时间、距离分钟数（若 `< 60m` 则提示 AI 谨慎开高杠杆新仓或收紧保护损）
  - `confidence`: `0.0 ~ 1.0`
- 若 `hazard_level == BLACK_SWAN_ALERT` 且 `confidence >= 0.75`，立即向唤醒调度器投递 `MACRO_BLACK_SWAN` 高优事件。

---

## 4. 事件驱动唤醒机制与生命周期状态机

### 4.1 引擎生命周期状态机

```mermaid
stateDiagram-v2
    [*] --> STOPPED
    STOPPED --> RECONCILING: 用户点击启动
    RECONCILING --> RUNNING: 交易所与本地账本对账一致
    RECONCILING --> PAUSED_NO_NEW_ENTRIES: 发现异常/数据缺失/人工挂起
    RUNNING --> PAUSED_NO_NEW_ENTRIES: 用户暂停开新仓 (保留现有仓位管理与止损)
    PAUSED_NO_NEW_ENTRIES --> RUNNING: 用户恢复运行
    RUNNING --> COOLDOWN_DAILY_LOSS: 单日回撤 >= d_daily (默认 6%)
    COOLDOWN_DAILY_LOSS --> RUNNING: 冷却时长到期 (默认 12h) 且无异常
    RUNNING --> HALTED_CIRCUIT_BREAKER: 总高点回撤 >= d_max (默认 25%)
    PAUSED_NO_NEW_ENTRIES --> HALTED_CIRCUIT_BREAKER: 总高点回撤 >= d_max
    RUNNING --> STOPPED: 用户点击停止 / 紧急全平 (Kill Switch)
    PAUSED_NO_NEW_ENTRIES --> STOPPED: 用户点击停止 / 紧急全平
    COOLDOWN_DAILY_LOSS --> STOPPED: 用户点击停止 / 紧急全平
    HALTED_CIRCUIT_BREAKER --> RECONCILING: 用户手动确认风险并重置熔断
```

**各状态权限约束**：
- `RUNNING`：全功能正常运作，AI 可开平仓、挂撤单、调整止盈止损。
- `PAUSED_NO_NEW_ENTRIES`：拦截一切 `OPEN_MARKET` / `PLACE_LIMIT_ENTRY`，但仍唤醒 AI 管理已有持仓（移损/止盈/平仓），确保在仓头寸不失管。
- `COOLDOWN_DAILY_LOSS`：触发时自动撤销所有未成交开仓挂单；已有持仓继续由交易所端止损单及 AI 保护性管理守护，禁止任何新开仓，冷却期满自动恢复 `RUNNING`。
- `HALTED_CIRCUIT_BREAKER`：触发时自动撤销全部挂单并**市价全平所有持仓**，彻底锁定系统，必须由用户在 Web 后台二次确认并手动解除熔断。

### 4.2 五级唤醒触发器与 Single-Flight 并发控制

采用 **优先队列（Priority Queue）+ 防抖合并（Debounce）+ 单飞互斥锁（Single-Flight Mutex）**：同一时刻只允许存在一个进行中的主操盘手 LLM 决策调用；若决策期间有新事件到达，按最高优先级合并暂存，当前轮次完成后立即执行下一轮（并刷新最新盘面快照），杜绝并发冲突下单。

| 优先级 | 触发类型 (`trigger_type`) | 触发条件 | 冷却 / 防抖策略 |
| :---: | :--- | :--- | :--- |
| **P0** | `ORDER_FILL_OR_CLOSE` | 限价埋伏单成交、分批止盈单触发、止损单触发、强平或外部手工平仓 | **立即唤醒**，跳过常规冷却（`2s` 内多个成交事件合并为一次） |
| **P1** | `MACRO_BLACK_SWAN` | 情报管线判定 `BLACK_SWAN_ALERT` 且当前存在持仓或活跃挂单 | 同事件 ID 去重，全局冷却 `10m` |
| **P2** | `PRICE_WATCH_HIT` | 实时标记价格触发 AI 自设的 `PriceWatchAlert` 价位/区间 | 单闹钟冷却 `3m`（触发后自动置为 `TRIGGERED` 避免刷屏，AI 可重设） |
| **P3** | `VOLATILITY_OI_ANOMALY` | 任一白名单币种满足：`15m` 振幅 `> 2.0 * ATR(14)`，或 `15m` 成交量 `> 3.0 * MA20(Vol)`，或 `15m` OI 变动绝对值 `> 3.0%` | 单币种冷却 `15m`，全局最小间隔 `2m` |
| **P4** | `ADAPTIVE_HEARTBEAT` | **有持仓或有未成交挂单**：`15m` K 线收线后 `+2s`；**完全空仓且无挂单**：`1H` K 线收线后 `+2s` | 若前 `3m` 内刚完成更高优先级唤醒，则顺延跳过本次心跳以节省 Token |

> **关键设计**：`15m` 心跳在空仓时自动降频为 `1H` 心跳，既保证持仓时能敏锐跟踪结构与推进保本损，又能在垃圾横盘时间大幅降低无效 Token 消耗和“手痒乱开单”的概率。

---

## 5. AI 交易员认知、三层记忆与 Prompt / 动作协议

### 5.1 三层记忆架构（杜绝上下文失忆）

1. **活跃交易剧本 (`ActiveTradeThesis`)** — 工作记忆：
   - 绑定到每一笔**未成交限价开仓单**和**活跃持仓**。
   - 记录：`market_regime`（如 `TRENDING_UP` / `RANGING` / `BREAKOUT` / `VOLATILE_REVERSAL`）、`htf_bias`（`4H/1H` 大方向）、`entry_logic`（入场依据）、`invalidation_price`（逻辑失效价位）、`tp_stages`（计划中的分批止盈目标及比例）、`expected_horizon`（预期持仓时长）、`confidence`（0~1）、`latest_management_note`（最近一次持仓复核结论）。
   - 每次唤醒时原样注入主脑 Prompt，强制 AI 先审视自己当初为何开仓、失效条件是否被触发，杜绝因为一根 `5m` 小阴线恐慌乱平。
2. **价格关注闹钟 (`PriceWatchAlert`)** — 前瞻记忆：
   - 当 AI 判断“方向偏多但当前追高盈亏比差，等回踩 `ETH 3,120~3,150` 再考虑”时，调用 `UPSERT_PRICE_ALERT` 埋下唤醒哨兵。
   - 支持 `ABOVE`（上破）、`BELOW`（下破）、`ENTER_ZONE`（进入区间），附带 `intent_note` 与过期时间 `expires_at`。
3. **平仓复盘日记 (`TradeReflection`)** — 情景长期记忆：
   - 每当一笔仓位完全平仓后，后台异步触发一次轻量复盘任务（默认调用 `Helper` 模型，可配置用 `Chief` 模型）。
   - 输入该笔交易完整生命周期数据：原剧本、开平仓均价、已实现盈亏（扣除手续费与资金费率）、实际风险回报倍数（`R-Multiple`）、持仓时长、**最大不利偏移 `MAE`**（衡量止损是否太紧/太宽）、**最大有利偏移 `MFE`**（衡量止盈是否过早/贪婪回吐）。
   - 生成结构化教训（`outcome_tag`、`what_worked`、`what_failed`、`actionable_rule`、`regime_tag`）存入 SQLite。
   - 每次主脑唤醒时，自动检索 **最近 3 条 + 同市场状态 (`regime_tag`) 匹配度最高的 2 条**（最多 5 条，约 `300 Tokens`）注入系统上下文，形成闭环经验进化。

### 5.2 主操盘手（Chief Trader）System Prompt 核心原则

> 统一语言约定：所有运行时发送给 LLM 的系统提示词与回灌记忆上下文（`prompts.py`、`llm_router.py` 无头指令与重试提示、唤醒触发摘要、`MacroHazardState` 默认摘要、复盘兜底规则及连通性探测）统一使用英文，以提升指令遵循稳定性与 Token 效率。
>
> 联网情报分层（方案 A）：仅辅助情报脑（`HELPER_NEWS`）启用只读 Web Search（`enable_web_search=True`），负责每 30 分钟主动巡检未来 24h 宏观日历与突发风险，以及在 `VOLATILITY_OI_ANOMALY` 异动时先执行限时 fail-open 归因急查（严禁引用网页陈旧价格，实时报价仅取自币安 WebSocket）；主操盘手（`CHIEF_TRADER`）与复盘脑（`HELPER_REFLECTION`）保持零工具单轮推理，兼顾延迟与防 Prompt 注入隔离。

1. **反过度交易铁律**：空仓等待是职业交易员最常见的仓位。若当前多空结构矛盾、盈亏比不足或处于重大数据公布前夕，必须优先输出 `WAIT_NO_ACTION` 并挂好价格闹钟。
2. **自上而下共振原则**：以 `4H / 1H` 决定交易方向（顺大势优先）与核心支撑阻力；仅在 `15m / 5m` 出现结构确认、回踩确认或量价/CVD 背离时扣动扳机。
3. **最低盈亏比约束**：新开仓的第一/加权止盈目标相对止损的预期盈亏比必须满足 `Reward:Risk >= 1.5`（含预估手续费），否则放弃交易。
4. **剧本一致性约束**：持仓期间，除非逻辑失效价位被实体突破、关键结构反转或出现 `BLACK_SWAN_ALERT`，否则尊重预设止盈止损与持仓周期，不因盘中噪音频繁手动平仓。
5. **动态风险释放**：当浮盈达到 `>= 1.0R` 或命中 `TP1` 后，积极评估是否将止损推至保本位（覆盖双边手续费）或结构移动止损位，锁住下限风险并释放组合风险预算。
6. **只做决策与仓位意图，不心算底层下单精度**：AI 给出意图风险比例（`risk_pct`）或期望张数与止损价，最终下单数量、杠杆安全校验与交易精度由确定性硬风控引擎与执行层精确计算。

### 5.3 LLM 多模型路由

通过统一 `LLMRouter` 适配器（基于标准 HTTPX / LiteLLM 兼容接口或厂商原生 SDK）实现：
- 可独立配置 **`chief_trader` 模型**（例如 Claude 3.7/4 Sonnet、GPT-4o/o3、Gemini 2.5 Pro、DeepSeek R1/V3）与 **`helper` 轻量模型**（例如 Gemini Flash、GPT-4o-mini、DeepSeek V3）。
- 支持 OpenRouter 或任意 OpenAI 兼容 Base URL；同时支持 **`agy_cli`（本地 Antigravity CLI 无头免 Key 模式）**，通过隔离临时目录调用 `agy -p ... --output-format json --json-schema ... --sandbox` 复用本机订阅登录态。
- 每次调用均强制启用 Structured Outputs / JSON Mode 并经 **Pydantic v2** 严格校验；若 JSON 格式偶发损坏，最多自动带报错提示重试 `1` 次，仍失败则视为 `WAIT_NO_ACTION` 并记录告警。
- 自动记录每次调用的 `prompt_tokens`、`completion_tokens`、`cached_tokens`、`latency_ms` 供审计日志排查（不做美元费用计费统计）。

### 5.4 结构化决策输出 JSON Schema

```json
{
  "market_assessment": "BTC 4H 上升趋势完整，1H 放量回踩 96,200 支撑且 CVD 企稳；ETH 相对 BTC 偏弱；SOL 资金费率略高不宜追多。",
  "inner_monologue": "当前 BTC 处于关键结构位上方，符合 15m 顺势回踩剧本。选择在 96,350 挂限价多单埋伏而非市价追高，止损放在前低 95,480 下方留出 0.25x ATR 缓冲，目标分两批止盈于 97,900 和 99,200。",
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
        "entry_logic": "4H 多头结构 + 1H POC 与前高顶底转换支撑 + 15m 缩量回踩",
        "invalidation_price": 95480.0,
        "expected_horizon": "4h-24h",
        "confidence": 0.72
      }
    },
    {
      "action": "UPSERT_PRICE_ALERT",
      "symbol": "SOLUSDT",
      "direction": "ENTER_ZONE",
      "price_low": 212.0,
      "price_high": 214.5,
      "intent_note": "等待 SOL 回调至 4H EMA20 附近且资金费率回落后复核做多机会",
      "expire_minutes": 720
    }
  ]
}
```

#### 支持的全部动作联合类型（`actions[].action`）

| 动作名 | 必填关键字段 | 说明 |
| :--- | :--- | :--- |
| `OPEN_MARKET` | `symbol`, `side`, `leverage`, `risk_pct` 或 `qty`, `stop_loss`, `take_profits[]`, `thesis` | 市价立即开仓（原子挂载交易所端止损与分批止盈） |
| `PLACE_LIMIT_ENTRY` | 同上 + `limit_price`, `expire_minutes` | 在指定价格挂限价开仓埋伏单，超时未成交自动撤单 |
| `MODIFY_TPSL` | `symbol`, `new_stop_loss`(可选), `new_take_profits[]`(可选), `reason` | 推保本损、移动止损或调整止盈目标（硬风控禁止放大止损） |
| `PARTIAL_CLOSE` | `symbol`, `close_pct` (`1~99`), `reason` | 市价减仓指定比例，剩余仓位同步更新止损单数量 |
| `CLOSE_POSITION` | `symbol`, `reason` | 市价全平指定币种持仓并撤销其关联保护单 |
| `CANCEL_PENDING_ORDER` | `order_id`, `reason` | 撤销指定未成交限价开仓单 |
| `UPSERT_PRICE_ALERT` | `symbol`, `direction`, `price_low`, `price_high`, `intent_note`, `expire_minutes` | 新增或更新 AI 价格唤醒闹钟 |
| `DELETE_PRICE_ALERT` | `alert_id`, `reason` | 删除已失效的价格唤醒闹钟 |
| `WAIT_NO_ACTION` | `reason` | 本轮观望，不执行任何交易变更 |

---

## 6. 确定性硬风控引擎与数学公式

硬风控引擎（`RiskEngine`）完全由确定性 Python 代码实现，LLM **无任何参数或权限可以绕过它**。所有阈值均存储在 `system_config` 中供用户随时在后台调整。

### Rule 0：独立本金配额与风险计算基数

设用户指派的初始本金配额为 $P_0$，系统账本追踪的累计已实现盈亏（扣除手续费与资金费率）为 $\text{PnL}_{\text{realized}}$，当前未实现浮盈亏为 $\text{PnL}_{\text{unrealized}}$：

- **自动复利模式 (`COMPOUND`)**（默认）：

$$E_{\text{current}} = P_0 + \text{PnL}_{\text{realized}} + \text{PnL}_{\text{unrealized}}$$

$$E_{\text{base}} = P_0 + \text{PnL}_{\text{realized}} + \min(0, \text{PnL}_{\text{unrealized}})$$

> 设计意图：下单风险基数 $E_{\text{base}}$ 采纳“**不把未落袋浮盈提前放大加杠杆，但立即承认浮亏缩减仓位**”的保守机构准则，杜绝单边行情浮盈滚动满仓后一次急回调吞噬本金。
>
> **出入金与利润提取**：系统通过 `capital_accounts`（双模式隔离）维护有效本金池 $P$、累计已提取利润 $W_p$ 与基金份额 `nav_shares`。记留存已实现盈亏 $R_{\text{net}} = \text{PnL}_{\text{realized}} - W_p$，则 $E_{\text{current}} = P + R_{\text{net}} + \text{PnL}_{\text{unrealized}}$。出金时优先扣减可提留存利润 $\min(\Delta, \max(0, R_{\text{net}}))$，不足部分扣减本金池 $P$；在 `SIMPLE` 模式下仅提取锁定利润不会改变本金池与 `active_equity`。同时按划转前净值 $\text{NAV}$ 申购/赎回份额，确保时间加权收益率 $\text{TWR\%} = (\text{NAV} - 1)\times 100\%$ 不受出入金稀释。

- **单利锁利模式 (`SIMPLE`)**：

$$P_{\text{locked}} = \max(0, \text{PnL}_{\text{realized}})$$

$$E_{\text{base}} = P_0 + \min(0, \text{PnL}_{\text{realized}}) + \min(0, \text{PnL}_{\text{unrealized}})$$

正的已实现利润全部进入锁定利润池 $P_{\text{locked}}$，绝不参与后续风险敞口放大；若发生亏损则仍实时缩减下单基数。

- **实盘可用余额守卫**：在 `BinanceLiveBroker` 模式下，额外校验币安实际合约可用余额是否满足：

$$\text{binance\_available\_usdt} \ge \text{Margin}_{\text{required}} \times 1.05$$

### Rule 1：强制真实止损与止损距离/强平安全垫校验

1. 所有 `OPEN_MARKET` / `PLACE_LIMIT_ENTRY` 必须包含合法 `stop_loss`（多单满足 $P_{\text{sl}} < P_{\text{entry}}$，空单满足 $P_{\text{sl}} > P_{\text{entry}}$），否则直接硬拒绝。
2. **最小止损距离**（防止过窄噪音扫损或手续费吞噬）：

$$\frac{|P_{\text{entry}} - P_{\text{sl}}|}{P_{\text{entry}}} \ge d_{\min} \quad (\text{默认 } d_{\min} = 0.30\%)$$

3. **逐仓强平安全垫**（止损必须显著早于逐仓强平价 $P_{\text{liq}}$ 触发，防止穿仓）：

$$|P_{\text{entry}} - P_{\text{sl}}| \le 0.70 \times |P_{\text{entry}} - P_{\text{liq}}|$$

其中近似逐仓强平价按币安维持保证金率 $m_{\text{maint}}$（主流行情首档约 `0.4%~0.5%`，实际读取交易所层级表）计算：

$$P_{\text{liq, long}} \approx P_{\text{entry}} \times \left(1 - \frac{1}{L} + m_{\text{maint}}\right), \qquad P_{\text{liq, short}} \approx P_{\text{entry}} \times \left(1 + \frac{1}{L} - m_{\text{maint}}\right)$$

### Rule 2：以损定量（Risk-Based Position Sizing）

根据用户配置的**单笔最大亏损比例** $r_{\text{single}}$（默认 `2.0%`）以及 AI 期望的 `risk_pct`，取有效风险率 $r_{\text{eff}} = \min(\text{risk\_pct}, r_{\text{single}})$：

$$R_{\max} = E_{\text{base}} \times r_{\text{eff}}$$

$$Q_{\max} = \frac{R_{\max}}{|P_{\text{entry}} - P_{\text{sl}}| + 2 \cdot P_{\text{entry}} \cdot f_{\text{taker}}}$$

其中 $f_{\text{taker}}$ 为单边吃单手续费率（默认 `0.0005`，即 `0.05%`），分母纳入双边手续费以防止实际触发止损后亏损超限。
- 若 AI 指定了 `qty` 且超过 $Q_{\max}$，或计算后超出保证金上限，风控网关执行 **自动向保守方向钳制（Clamp Down）** 并按交易所 `stepSize` 向下取整。
- 若钳制后的名义价值低于交易所 `minNotional`（如币安部分主流币最小 `5 USDT` / `100 USDT` 门槛），则拒绝该笔开仓并记录原因。

### Rule 3：杠杆封顶与保证金占用上限

- 强制满足 $1 \le L \le L_{\max}$（默认 $L_{\max} = 15\text{x}$）。若 AI 请求杠杆超过 $L_{\max}$，自动钳制到 $L_{\max}$。
- **单币种最大保证金占用**：$\text{Margin}_{\text{symbol}} \le 0.40 \times E_{\text{base}}$。
- **账户总已用保证金上限**：$\sum \text{Margin}_{\text{all}} \le 0.80 \times E_{\text{base}}$（始终预留 `>= 20%` 缓冲金防滑点与资金费率扣除）。

### Rule 4：组合总风险敞口预算（Portfolio Open Risk Budget）

- **最大并发持仓数**（含已挂出未成交的限价开仓单）：默认 `2`（上限不超过白名单币种数量）。
- 对所有活跃持仓与未成交限价开仓单，计算其**当前止损距离对应的剩余下行风险**：

$$R_{\text{open}, i} = \max\left(0,\; \text{direction}_i \cdot (P_{\text{entry}, i} - P_{\text{sl}, i}) \cdot Q_i + 2 \cdot P_{\text{entry}, i} \cdot Q_i \cdot f_{\text{taker}}\right)$$

其中多单 $\text{direction}_i = +1$，空单 $\text{direction}_i = -1$。
- **铁律**：新单加入后必须满足：

$$\sum_i R_{\text{open}, i} + R_{\text{new}} \le r_{\text{portfolio}} \times E_{\text{base}} \quad (\text{默认 } r_{\text{portfolio}} = 5.0\%)$$

> **亮点机制**：当一笔持仓的止损被 AI 推至**保本位（覆盖双边手续费）**时，其 $R_{\text{open}, i} = 0$，它不再占用组合总风险预算，系统允许 AI 在零额外风险敞口下寻找下一个机会（接近专业基金经理的“Free-Roll”风控哲学）。

### Rule 5：反马丁格尔与严禁扩大止损铁律

1. **禁止浮亏加仓**：若目标币种当前已存在持仓且 `unrealized_pnl <= 0`，硬拒绝一切同方向 `OPEN_MARKET` 与 `PLACE_LIMIT_ENTRY` 加仓请求。仅当已有持仓浮盈 (`unrealized_pnl > 0`) 且新加仓满足全部风控预算时允许顺势浮盈加仓（默认关闭，可在后台勾选开启）。
2. **禁止移远止损**：在 `MODIFY_TPSL` 中：
   - 多单必须满足 `new_stop_loss >= current_stop_loss`（只允许上移保护，严禁下移扛单）。
   - 空单必须满足 `new_stop_loss <= current_stop_loss`（只允许下移保护，严禁上移扛单）。
   - 同时校验 `new_stop_loss` 不得穿越当前标记价（避免直接触发瞬时市价扫损；若确实需要立即平仓，应调用 `CLOSE_POSITION`）。

### Rule 6：双重回撤熔断机制

1. **单日亏损冷却 (`COOLDOWN_DAILY_LOSS`)**：
   - 以 UTC `00:00` 权益快照 $E_{\text{day\_start}}$ 为基准，若单日回撤满足：

   $$\frac{E_{\text{day\_start}} - E_{\text{current}}}{E_{\text{day\_start}}} \ge d_{\text{daily}} \quad (\text{默认 } d_{\text{daily}} = 6.0\%)$$

   自动撤销所有未成交开仓挂单并进入 `COOLDOWN_DAILY_LOSS` 状态（默认冷却 `12h`）。
2. **总历史高点最大回撤熔断 (`HALTED_CIRCUIT_BREAKER`)**：
   - 实时追踪权益历史高点 $\text{HWM} = \max(P_0, \text{历史最高 } E_{\text{current}})$（单利模式下扣除锁定利润计算回撤基线），若满足：

   $$\frac{\text{HWM} - E_{\text{current}}}{\text{HWM}} \ge d_{\text{max}} \quad (\text{默认 } d_{\text{max}} = 25.0\%)$$

   立即触发 `emergency_close_all()`：撤销全部挂单、市价全平所有持仓、锁死引擎状态为 `HALTED_CIRCUIT_BREAKER` 并等待人工干预重置。
3. **出入金基线等比例缩放（NAV 口径）**：当划转导致 `active_equity` 从 $E_{\text{before}}$ 变为 $E_{\text{after}}$（且均大于 0）时，先对齐 UTC 零点再按 $\text{scale} = E_{\text{after}} / E_{\text{before}}$ 等比例缩放 `hwm_equity_usdt` 与 `day_start_equity_usdt`，使出入金瞬间总回撤%与当日回撤%严格不变（防止入金稀释亏损逃避止损，也杜绝大额出金误触发熔断）。

### 6.1 原子 Bracket 下单与失败回滚时序

绝不允许出现“开仓单成交了，但止损单挂失败导致裸奔”的状态。执行流程如下：

```mermaid
sequenceDiagram
    participant AI as Chief Trader Agent
    participant RSK as Deterministic Risk Engine
    participant BRK as IBroker (Live / Paper)
    participant EX as Binance USDT-M

    AI->>RSK: 提交 OPEN_MARKET (带 stop_loss 与 take_profits)
    RSK->>RSK: 校验 Rule 0 ~ Rule 6 并计算钳制后 qty / leverage
    alt 风控拒绝
        RSK-->>AI: 记录审计日志 (REJECTED) 并跳过执行
    else 风控通过 (APPROVED / CLAMPED)
        RSK->>BRK: open_bracket_order(symbol, side, qty, leverage, sl, tps)
        BRK->>EX: 1. 确保 ISOLATED 模式与目标杠杆
        BRK->>EX: 2. 下达主市价开仓单 (clientOrderId = ta_...)
        EX-->>BRK: 主单成交 (avgPrice, executedQty)
        BRK->>EX: 3. 挂载 STOP_MARKET (workingType=MARK_PRICE, reduceOnly=true)
        alt 止损单挂载失败 (重试 2 次仍失败)
            BRK->>EX: 紧急执行 reduceOnly 市价全平回滚!
            EX-->>BRK: 回滚平仓完成
            BRK-->>RSK: 抛出 BracketRollbackError (记录高危告警)
        else 止损单挂载成功
            BRK->>EX: 4. 挂载分批 TAKE_PROFIT_MARKET (reduceOnly=true)
            BRK-->>RSK: 返回完整成交与保护单快照 (写入 SQLite)
        end
    end
```

---

## 7. 双模式执行层与状态对账容灾

### 7.1 统一 `IBroker` 抽象协议

```python
class IBroker(Protocol):
    async def initialize(self, symbols: list[str]) -> None: ...
    async def get_account_balance(self) -> AccountBalance: ...
    async def get_positions(self) -> list[BrokerPosition]: ...
    async def get_open_orders(self, symbol: str | None = None) -> list[BrokerOrder]: ...
    async def set_leverage_and_margin_mode(self, symbol: str, leverage: int) -> None: ...
    async def open_bracket_order(self, req: OpenBracketRequest) -> BracketResult: ...
    async def place_limit_bracket_order(self, req: LimitBracketRequest) -> BrokerOrder: ...
    async def update_tpsl(self, symbol: str, new_sl: Decimal | None, new_tps: list[TPStage] | None) -> None: ...
    async def close_position(self, symbol: str, close_pct: Decimal = Decimal("100")) -> BrokerOrder: ...
    async def cancel_order(self, symbol: str, order_id: str) -> None: ...
    async def emergency_close_all(self, reason: str) -> list[BrokerOrder]: ...
```

### 7.2 `PaperBroker`（真实盘面本地模拟撮合引擎）

直接使用 Binance 主网实时 WebSocket 数据源，在本地持久化维护虚拟合约账户，力求无限逼近实盘体验：
- **市价成交价格与滑点**：开多/平空取实时 `best_ask * (1 + slippage_bps)`；开空/平多取实时 `best_bid * (1 - slippage_bps)`（默认 `slippage_bps = 2`，即 `0.02%`）。
- **限价挂单撮合**：仅当实时 `best_ask <= limit_price`（买单）或 `best_bid >= limit_price`（卖单）时判定成交（不模拟插针瞬间未击穿盘口的虚假成交）。成交立即触发 `ORDER_FILL_OR_CLOSE` 并在本地挂载关联止损/止盈条件单。
- **手续费模型**：`maker_fee = 0.0002`（`0.02%`），`taker_fee = 0.0005`（`0.05%`），可后台按 VIP 等级调整。
- **止损 / 止盈 / 强平触发**：在每秒 `markPrice@1s` 回调中精确检查条件单触发价与逐仓强平价，触发后按当前盘口价加滑点成交并结算已实现盈亏。
- **资金费率结算**：每到 UTC `00:00 / 08:00 / 16:00`，按实际持仓名义价值与最新 `fundingRate` 自动扣除或补贴资金费用，记录至账本。

### 7.3 `BinanceLiveBroker`（币安实盘执行引擎）

- **轻量单模块 CCXT 接入**：统一通过 `backend/app/execution/ccxt_utils.py` 按需导入 `from ccxt.async_support.binanceusdm import binanceusdm`（严禁顶层 `import ccxt`，避免加载 100+ 交易所定义导致 ~80 MB RSS 额外常驻内存）；覆盖 `BinanceLiveBroker`、`BinanceWebSocketHub.backfill_klines` 与 `DerivativesPoller`。
- **双环境支持（仅保留 `MAINNET` 与 `DEMO`，移除旧版 `TESTNET`）**：`MAINNET` 连接 `fapi.binance.com`；`DEMO` 通过 `enable_demo_trading(True)` 连接币安统一模拟交易 `demo-fapi.binance.com`（`https://demo.binance.com`），同时保留主网 `fapiData` 用于衍生品情绪数据轮询（旧库若残留 `'TESTNET'` 在读取时安全映射为 `DEMO`）。
- **专用 CCXT / 币安代理**：支持通过 WebUI 配置加密存储的 `proxy_url_enc`（或环境变量 `BINANCE_PROXY` 回退），兼容 HTTP / HTTPS `CONNECT` / SOCKS4 / SOCKS5（含 `socks5h` 远端 DNS 与 `aiohttp_trust_env=False` 防止系统代理泄漏），且**严格仅作用于 CCXT 与币安行情 WebSocket**，不接管 `LLMRouter` 或 `NewsMacroWorker`。
- **启动安全初始化**：自动对白名单每个币种调用 `set_margin_mode(ISOLATED)` 与 `set_position_mode(One-Way / dualSidePosition=false)`；若检测到账户存在非本系统挂单或异常全仓持仓，阻断进入 `RUNNING` 并在后台告警。
- **订单幂等与归属标识**：所有由本系统发出的订单均携带前缀 **`ta_<short_uuid>`** 的 `newClientOrderId`，避免误删或误管用户在币安 App 上手工操作的其他订单。
- **条件单类型与 CCXT v4 `algoOrder` 路由**：统一使用 `STOP_MARKET` 与 `TAKE_PROFIT_MARKET`，强制设置 `workingType = "MARK_PRICE"`（防现货/合约盘口瞬时插针误扫损）及 `reduceOnly = True`（绝不允许止盈止损单意外反向开仓）；通过 CCXT v4 的 `algoOrder` 端点（`trigger=True`）执行挂单、查询（`openAlgoOrders`）与撤单。
- **精度严格量化**：从币安 `exchangeInfo` 加载各币种 `tickSize`、`stepSize`、`minQty`、`minNotional`，使用 Python `Decimal` 精确计算与截断（严禁浮点数直接传给交易所接口）。
- **先挂新单再撤旧单**（针对 `update_tpsl`）：修改止损价时，先成功提交新 `STOP_MARKET` 单，确认受理后再撤销旧止损单，杜绝修改窗口期内仓位短时裸奔；若交易所返回 `reduceOnly` 额度冲突报错，则执行原子替换并捕获异常回滚。

### 7.4 状态对账与容灾恢复 (`StateReconciler`)

系统启动时及运行期间每 **`60s`** 执行一次双向状态对账：
- **场景 A（服务器重启/断电恢复）**：从 SQLite 加载活跃剧本与本金账本，拉取交易所真实持仓与挂单，无缝接管已有保护单与 `15m` 持仓管理心跳。
- **场景 B（用户在币安 App 手工平仓）**：发现本地记录为 `OPEN` 但交易所已无持仓 -> 自动拉取成交明细核算实际盈亏、标记本地仓位为 `CLOSED_EXTERNAL`、撤销遗留孤儿止盈止损单、补写复盘日记并推送 `ORDER_FILL_OR_CLOSE` 事件通知 AI。
- **场景 C（交易所持仓缺少保护性止损单）**：立即触发高危告警，自动按原剧本的 `invalidation_price` 补挂止损单；若原止损价已被跌破则直接执行市价保护平仓。

---

## 8. SQLite (WAL) 数据库表结构设计

数据库文件默认位于 `/data/trade_agent.db`，启动时固定执行：
```sql
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA foreign_keys = ON;
PRAGMA cache_size = -16000;
```

### 8.1 完整 DDL（10 张核心表）

```sql
-- 1. 系统运行配置表 (含加密存储的 API 密钥、风控阈值、模型路由、运行模式)
CREATE TABLE IF NOT EXISTS system_config (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    engine_state TEXT NOT NULL DEFAULT 'STOPPED',
    execution_mode TEXT NOT NULL DEFAULT 'PAPER',          -- 'PAPER' | 'LIVE'
    capital_mode TEXT NOT NULL DEFAULT 'COMPOUND',         -- 'COMPOUND' | 'SIMPLE'
    strategy_style TEXT NOT NULL DEFAULT 'BALANCED',       -- 'CONSERVATIVE' | 'BALANCED' | 'AGGRESSIVE'
    initial_principal_usdt REAL NOT NULL DEFAULT 1000.0,
    whitelist_symbols_json TEXT NOT NULL DEFAULT '["BTCUSDT","ETHUSDT","SOLUSDT"]',
    -- 风控参数 JSON (max_leverage, single_risk_pct, portfolio_risk_pct, min_sl_pct, daily_dd_pct, max_dd_pct 等)
    risk_params_json TEXT NOT NULL,
    -- LLM 路由配置 JSON (chief_model, helper_model, base_urls, pricing, 加密后的 api_keys)
    llm_config_json TEXT NOT NULL,
    -- 交易所加密密钥 (Fernet 加密)
    binance_api_key_enc TEXT,
    binance_api_secret_enc TEXT,
    -- 币安接口环境: 'MAINNET' | 'DEMO'
    binance_env TEXT NOT NULL DEFAULT 'MAINNET',
    -- CCXT / 币安专用代理地址 (Fernet 加密)
    proxy_url_enc TEXT,
    -- 模拟盘最近一次资金费率结算槽 (防重启窗口内重复扣费)
    last_funding_slot TEXT,
    -- 管理员登录密码哈希 (argon2 / bcrypt)
    admin_password_hash TEXT NOT NULL,
    cooldown_until TEXT,
    hwm_equity_usdt REAL NOT NULL DEFAULT 1000.0,
    day_start_equity_usdt REAL NOT NULL DEFAULT 1000.0,
    day_start_date_utc TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- 2. 净值与资金曲线快照表 (每 5 分钟及每次平仓后记录)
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

-- 2b. 双模式独立资金账户表 (本金池、已提利润、基金份额、回撤基线与币安同步水位)
CREATE TABLE IF NOT EXISTS capital_accounts (
    mode TEXT PRIMARY KEY,                                 -- 'PAPER' | 'LIVE'
    principal_usdt REAL NOT NULL DEFAULT 1000.0,
    withdrawn_profit_usdt REAL NOT NULL DEFAULT 0.0,
    nav_shares REAL NOT NULL DEFAULT 1000.0,
    hwm_equity_usdt REAL NOT NULL DEFAULT 1000.0,
    day_start_equity_usdt REAL NOT NULL DEFAULT 1000.0,
    day_start_date_utc TEXT NOT NULL,
    last_transfer_sync_ms INTEGER,
    updated_at TEXT NOT NULL
);

-- 2c. 只追加的出入金流水审计表 (币安 TRANSFER 自动同步按 tranId 幂等防重)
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

-- 3. 活跃与历史交易剧本表 (ActiveTradeThesis)
CREATE TABLE IF NOT EXISTS trade_theses (
    id TEXT PRIMARY KEY,                                   -- UUID
    mode TEXT NOT NULL,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,                                    -- 'LONG' | 'SHORT'
    status TEXT NOT NULL,                                  -- 'PENDING' | 'ACTIVE' | 'CLOSED' | 'CANCELLED'
    market_regime TEXT NOT NULL,
    htf_bias TEXT NOT NULL,
    entry_logic TEXT NOT NULL,
    invalidation_price REAL NOT NULL,
    tp_stages_json TEXT NOT NULL,                          -- JSON array of {price, close_pct, filled}
    expected_horizon TEXT NOT NULL,
    confidence REAL NOT NULL,
    latest_management_note TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_theses_status ON trade_theses(mode, status);

-- 4. 持仓与完整成交周期表 (每一笔从开仓到归零的交易生命周期)
CREATE TABLE IF NOT EXISTS positions (
    id TEXT PRIMARY KEY,                                   -- UUID
    thesis_id TEXT NOT NULL REFERENCES trade_theses(id),
    mode TEXT NOT NULL,                                    -- 'PAPER' | 'LIVE'
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,                                    -- 'LONG' | 'SHORT'
    status TEXT NOT NULL,                                  -- 'OPEN' | 'CLOSED' | 'LIQUIDATED' | 'CLOSED_EXTERNAL'
    leverage INTEGER NOT NULL,
    margin_mode TEXT NOT NULL DEFAULT 'ISOLATED',
    qty_open REAL NOT NULL,                                -- 初始总开仓量
    qty_remaining REAL NOT NULL,                           -- 当前剩余量
    avg_entry_price REAL NOT NULL,
    avg_exit_price REAL,
    initial_stop_loss REAL NOT NULL,
    current_stop_loss REAL NOT NULL,
    liquidation_price REAL NOT NULL,
    margin_used_usdt REAL NOT NULL,
    initial_risk_usdt REAL NOT NULL,                       -- 用于计算真实 R-Multiple
    realized_pnl_usdt REAL NOT NULL DEFAULT 0.0,
    unrealized_pnl_usdt REAL NOT NULL DEFAULT 0.0,
    fees_paid_usdt REAL NOT NULL DEFAULT 0.0,
    funding_paid_usdt REAL NOT NULL DEFAULT 0.0,
    mae_price REAL,                                        -- 最大不利价格 (计算 MAE)
    mfe_price REAL,                                        -- 最大有利价格 (计算 MFE)
    r_multiple REAL,
    close_reason TEXT,
    opened_at TEXT NOT NULL,
    closed_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_positions_mode_status ON positions(mode, status);
CREATE INDEX IF NOT EXISTS idx_positions_opened ON positions(mode, opened_at DESC);

-- 5. 委托与成交订单表
CREATE TABLE IF NOT EXISTS orders (
    id TEXT PRIMARY KEY,                                   -- 本地 UUID
    client_order_id TEXT NOT NULL UNIQUE,                  -- 'ta_...' 幂等 ID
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
    leverage INTEGER,                                      -- 限价开仓单杠杆快照（防重启丢失）
    initial_risk_usdt REAL,                                -- 限价开仓单初始风险额（防重启丢失）
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_orders_mode_status ON orders(mode, status);
CREATE INDEX IF NOT EXISTS idx_orders_pos ON orders(position_id);

-- 6. AI 自设价格关注闹钟表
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

-- 7. AI 决策思考与风控审计日志表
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
    risk_audit_json TEXT,                                  -- 每个动作的 APPROVED / CLAMPED / REJECTED 及原因
    execution_results_json TEXT,
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    cached_tokens INTEGER NOT NULL DEFAULT 0,
    latency_ms INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL,                                  -- 'SUCCESS' | 'PARSE_ERROR' | 'API_ERROR'
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ai_logs_created ON ai_decision_logs(mode, created_at DESC);

-- 8. 平仓复盘与长期经验表 (TradeReflection)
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

## 9. 轻量级 Web 管理后台与 API 安全规范

### 9.1 云端公网部署安全设计

由于服务运行在个人公网云服务器上并可能托管币安实盘 API Key，安全基线如下：
1. **后台认证**：无需在 `.env` 配置明文初始密码；首次部署时 `system_config.admin_password_hash` 为空字符串，前端通过 `GET /api/auth/status` 识别后弹出初始化页面，提交至原子一次性接口 `POST /api/auth/setup`（`WHERE admin_password_hash = ''` 并发防重放）完成 `argon2id` 哈希落库并签发短期 `HttpOnly + SameSite=Strict` JWT 会话 Cookie；登录接口实施 IP 级速率限制（`5次/分钟`，连续失败指数锁定）。
2. **静态加密存储**：首次启动自动通过环境变量 `MASTER_ENCRYPTION_KEY` 初始化 `cryptography.fernet` 加密器，币安 `API Key / Secret`、大模型 `API Keys` 与 CCXT / 币安代理地址 `proxy_url_enc` 入库前全部加密，前端回显一律脱敏（API Key 展示 `sk-...a1b2`，带认证的代理地址通过 `mask_proxy_url` 隐藏密码）。
3. **币安 API 权限最小化**：严格要求用户创建 API Key 时 **仅开启“合约交易”与“读取”权限，绝对禁止开启“提现”权限**，并在币安后台绑定该 2核4G 服务器的公网固定 IP 白名单。
4. **HTTPS 反向代理**：生产部署建议前置轻量 Caddy / Nginx 终结 TLS（仅开放 443 端口，不对公网裸露 uvicorn 8000 端口）。

### 9.2 FastAPI 接口规范

| 方法 | 路径 | 功能说明 |
| :--- | :--- | :--- |
| `GET` | `/api/auth/status` | 查询系统是否已完成首次密码初始化与当前登录态 |
| `POST` | `/api/auth/setup` | 首次部署一次性设置管理员密码并自动登录 |
| `POST` | `/api/auth/login` | 密码登录并下发 JWT Cookie |
| `POST` | `/api/auth/logout` | 注销会话 |
| `GET` | `/api/dashboard/summary` | 获取当前引擎状态、模式、本金配额、净值、锁定利润、HWM、当日回撤、总风险敞口、Token 今日/累计成本 |
| `GET` | `/api/equity/history?range=7d` | 获取净值曲线快照序列（用于轻量面积/折线图渲染） |
| `GET` | `/api/positions/active` | 获取当前持仓 + 绑定交易剧本 + 活跃保护单 |
| `GET` | `/api/positions/history?page=1` | 分页查询历史平仓记录与复盘摘要 |
| `GET` | `/api/orders/pending` | 获取未成交限价开仓埋伏单与止盈止损条件单 |
| `GET` | `/api/alerts` | 获取 AI 自设活跃及近期已触发价格唤醒闹钟 |
| `GET` | `/api/logs/decisions?page=1` | 分页查询 AI 决策思考、风控审计与执行结果日志 |
| `GET` | `/api/reflections` | 查询 AI 平仓复盘经验库 |
| `POST` | `/api/control/start` | 启动引擎（经 `RECONCILING` 进入 `RUNNING`） |
| `POST` | `/api/control/pause` | 暂停开新仓（进入 `PAUSED_NO_NEW_ENTRIES`） |
| `POST` | `/api/control/stop` | 停止调度器（不自动平仓，保留交易所端已有止损单） |
| `POST` | `/api/control/kill-switch` | **紧急全平**：撤销全部挂单 + 市价全平所有持仓 + 停机（需前端二次确认参数） |
| `POST` | `/api/control/reset-breaker` | 手动解除回撤熔断锁定 |
| `POST` | `/api/control/manual-wake` | 手动立即唤醒 AI 执行一次盘面巡检与决策 |
| `GET / PUT` | `/api/config` | 读取（脱敏）与热更新本金配额、复利/单利模式、白名单币种、风控参数、模型路由、API Keys、币安环境（`MAINNET`/`DEMO`）与 CCXT 专用代理（`proxy_url` / `clear_proxy`） |
| `GET` | `/api/config/agy-status` | 探测本机 `agy` CLI 可执行文件、登录态与可用模型列表 |
| `POST` | `/api/config/test-llm` | 一键测试指定角色（Chief / Helper）大模型连通性与结构化 JSON 输出 |
| `POST` | `/api/config/test-binance` | 一键测试币安 `MAINNET`/`DEMO` 与 CCXT 代理连通性（可选校验 Key 鉴权与 USDT 可用余额） |
| `POST` | `/api/config/switch-mode` | 在 `PAPER` 与 `LIVE` 之间切换（强制要求无未处理异常并重新执行启动对账） |
| `POST` | `/api/paper/reset` | 模拟盘一键重置虚拟本金与账本（不影响 `LIVE` 资金账户） |
| `GET` | `/api/capital/status` | 查询当前模式资金概览、NAV/TWR%、最大可提金额及实盘币安实时余额 |
| `POST` | `/api/capital/transfer` | 登记手动入金/出金（含反向冲正，与 AI 决策锁互斥） |
| `POST` | `/api/capital/sync-binance` | 立即从币安 `/fapi/v1/income` (`TRANSFER`) 幂等同步实盘 USDT 出入金 |
| `POST` | `/api/capital/init-from-binance` | 实盘空账本一键对齐币安合约钱包余额并锚定同步水位 |
| `GET` | `/api/capital/transfers?page=1` | 分页查询当前模式的资金划转流水 |
| `POST` | `/api/database/reset` | 分层数据库重置（`LIVE_LEDGER` / `ALL_LEDGERS` / `FACTORY_RESET`，需 `confirm: "RESET"`，优雅停机等待在途任务后直接清理，无本地备份） |
| `WS` | `/ws/stream` | 实时向前端推送：引擎状态、实时持仓浮盈亏、最新日志条目、风控告警（带 JWT 鉴权） |

### 9.3 轻量级 Web 管理后台 5 个核心视图

严格遵循“**轻量数据后台、不做重型 K 线标图**”的定位，采用 React + Vite + Tailwind CSS + Lucide Icons 构建纯静态 SPA：
1. **总览控制台**：引擎运行状态灯与快捷按钮（启动 / 暂停开新仓 / 停止 / 手动唤醒 / **红色紧急全平 Kill Switch**）；顶部核心 KPI 卡片（指派本金、当前净值、锁定利润、可用风控预算、今日/累计收益率、回撤与手续费/资费）；轻量 SVG 净值曲线。
2. **持仓、挂单与剧本**：实时持仓表格（方向、杠杆、均价、标记价、当前止损、强平价、剩余风险 `R`、浮盈亏）；展开可查看 AI 撰写的**交易剧本与最新复核笔记**；下方展示未成交限价埋伏单及 AI 自设的价格唤醒闹钟。
3. **AI 思考与风控审计日志流**：通过 WebSocket 实时滚动的时间线，直观展示每次唤醒的触发原因、耗时、Token 成本、`market_assessment`、`inner_monologue`（内心独白），以及每个动作在风控网关的徽章状态（`APPROVED` / `CLAMPED` / `REJECTED` 及具体拦截公式结果）。
4. **历史战绩与复盘账本**：历史交易明细（胜率、盈亏比、平均 R 倍数、累计手续费与资金费率、最大回撤、MAE/MFE），与 AI 自动撰写的复盘经验卡片。
5. **系统参数配置**：本金配额与复利/单利切换、交易模式（`PAPER` / `LIVE`）与币安环境（`MAINNET` / `DEMO`）切换、主流币白名单配置、硬风控数字表单、主脑/辅助脑模型路由与 API Key 安全录入、CCXT / 币安专用代理配置（HTTP / HTTPS / SOCKS5）、一键连通性测试（LLM / 币安）、修改登录密码。

---

## 10. 工程目录结构、2核4G 部署运维清单与五阶段路线图

### 10.1 推荐工程目录结构

```text
/root/trade-agent/
├── docs/
│   └── ARCHITECTURE.md               # 本文档
├── backend/
│   ├── pyproject.toml                # 依赖管理 (fastapi, uvicorn, httpx, websockets, pydantic, cryptography, aiosqlite, numpy, ccxt, aiohttp-socks, socksio)
│   ├── app/
│   │   ├── main.py                   # FastAPI 入口、生命周期管理与静态前端托管
│   │   ├── config.py                 # 环境变量与 Fernet 加解密工具
│   │   ├── db/
│   │   │   ├── database.py           # SQLite WAL 连接与建表迁移
│   │   │   └── repositories.py       # 结构化 CRUD 仓储层
│   │   ├── domain/
│   │   │   ├── models.py             # 核心领域模型 (Decimal 金额/数量类型)
│   │   │   ├── enums.py              # 状态机与动作枚举
│   │   │   └── schemas.py            # AI 决策 JSON 输出 Pydantic 强校验模型
│   │   ├── perception/
│   │   │   ├── binance_ws.py         # Binance USDT-M 多流 WebSocket 订阅与重连
│   │   │   ├── derivatives_poller.py # OI / Funding / 多空比 / 盘口深度轮询
│   │   │   ├── indicators.py         # EMA / ATR / RSI / MACD / VWAP / VP / CVD 计算
│   │   │   ├── context_builder.py    # 统一多币种压缩快照构造器
│   │   │   └── news_macro_worker.py  # 异步快讯与宏观日历摘要器
│   │   ├── scheduler/
│   │   │   └── wakeup_scheduler.py   # 5 级优先队列、防抖冷却、Single-Flight 锁
│   │   ├── cognitive/
│   │   │   ├── llm_router.py         # 多模型路由适配器
│   │   │   ├── prompts.py            # Chief Trader 与 Helper 系统提示词
│   │   │   ├── trader_agent.py       # 主操盘手推理编排
│   │   │   └── reflection_worker.py  # 异步平仓复盘日记生成与检索
│   │   ├── risk/
│   │   │   └── risk_engine.py        # Rule 0 ~ Rule 6 确定性硬风控引擎
│   │   ├── execution/
│   │   │   ├── broker.py             # IBroker 抽象接口
│   │   │   ├── paper_broker.py       # 真实盘面本地模拟撮合引擎
│   │   │   ├── binance_live_broker.py# Binance 实盘原子 Bracket 执行引擎（CCXT binanceusdm + algoOrder）
│   │   │   ├── ccxt_utils.py         # 单模块按需导入 ccxt.async_support.binanceusdm 工厂与工具
│   │   │   └── reconciler.py         # 启动及 60s 周期状态对账容灾
│   │   └── api/
│   │       ├── auth.py               # JWT + Argon2 + 登录限速
│   │       ├── routes.py             # REST API 路由
│   │       └── ws_hub.py             # 前端实时推送广播中心
│   └── tests/                        # 单元测试 (重点覆盖风控数学公式与模拟撮合)
├── frontend/
│   ├── package.json
│   ├── vite.config.ts
│   └── src/
│       ├── api/                      # Axios / WS 客户端
│       ├── pages/                    # 5 个核心管理视图
│       └── components/               # KPI 卡片、状态灯、日志时间线等轻量组件
├── data/                             # 运行时数据目录 (trade_agent.db, 日志文件，加入 .gitignore)
├── start.sh                          # 后台守护进程一键启动脚本（仅守护模式，端口自动递增）
└── stop.sh                           # 阻塞优雅停止脚本（等待全部在途 AI / 网络任务完成再退出）
```

### 10.2 2核4G 云服务器部署运维清单

- **服务器地域选择**：确保云服务器公网 IP 位于 Binance Futures API 允许访问的地区（如东京 / 新加坡 / 香港之外合规区域，需提前实测 `curl https://fapi.binance.com/fapi/v1/ping` 返回 `{}`）。
- **时钟严格同步**：必须启用 `chrony` 或 `systemd-timesyncd`，确保本地时间与 UTC 误差 `< 500ms`，杜绝 Binance `-1021 Timestamp for this request is outside of the recvWindow` 报错。
- **数据备份**：SQLite 处于 WAL 模式，定时任务每日使用 `sqlite3 /data/trade_agent.db ".backup '/backup/trade_agent_YYYYMMDD.db'"` 执行热备份（切勿直接粗暴 `cp` 运行中的主库文件而忽略 `-wal`）。
- **日志清理与 Swap**：为 `2C4G` 机器配置 `1~2 GB` Swap 作为极端安全垫；`ai_decision_logs` 与 `equity_snapshots` 默认保留 `90` 天明细（后台可调），保持单库文件体积长期 `< 200 MB`。
- **上实盘前硬性验收**：至少先在 **`PAPER` 真实盘面模拟模式** 下连续稳定运行 `7~14` 天，核对：模拟成交价格合理性、资金费率扣除准确、止损触发果断、单日亏损冷却有效、Token 日均成本符合预期，最后再将小额本金（例如 `100~300 USDT`）切入 `LIVE` 验证实盘下单与对账闭环。

### 10.3 五阶段增量开发路线图

| 阶段 | 核心交付物 | 完成验收标准 |
| :--- | :--- | :--- |
| **Phase 1：骨架、数据库与硬风控内核** | 项目工程初始化、SQLite WAL 建表、配置加解密、`RiskEngine` (Rule 0 ~ Rule 6) 完整实现 | `pytest` 100% 覆盖：本金复利/单利公式、以损定量、强平安全垫、反马丁拒绝、禁止移远止损、双重回撤熔断 |
| **Phase 2：感知引擎与 `PaperBroker` 模拟撮合** | Binance WS 多流订阅与重连补全、衍生品轮询、多周期指标与压缩快照、`PaperBroker` 真实盘面撮合 | 实时打印 `BTC/ETH/SOL` 压缩快照（核验 Token `< 2,500`）；模拟市价/限价挂单、分批止盈、止损触发与资金费率结算精确无误 |
| **Phase 3：认知大脑、唤醒调度与复盘闭环** | `LLMRouter`、`Chief Trader` 推理、5 级唤醒队列与 Single-Flight 锁、价格闹钟、异步宏观避险与平仓复盘日记 | `PAPER` 模式下完整自主跑通“唤醒 -> 思考 -> 风控 -> 模拟下单 -> 推保本损 -> 平仓 -> 自动复盘入库”闭环 |
| **Phase 4：轻量级 Web 管理后台与部署脚本** | FastAPI 全量接口与 JWT 鉴权、WebSocket 实时流、React 5 个管理视图、`start.sh` / `stop.sh` 一键启停守护脚本 | 浏览器可安全登录配置模型与本金、实时围观净值与内心独白、验证 Kill Switch 与暂停/恢复指令，内存占用 `< 350 MB` |
| **Phase 5：`BinanceLiveBroker` 实盘接入与容灾对账** | 币安实盘原子 Bracket 执行、`ta_` 幂等标识、`MARK_PRICE` 条件单、`StateReconciler` 60s 对账与手工平仓感知 | 使用极小资金实测：开仓挂止损、止损挂载失败回滚演练、改止损（先挂后撤）、重启恢复接管与手工平仓自动对账 |
