import React, { useState } from "react";
import { AlertTriangle, ArrowDownCircle, ArrowUpCircle, Pause, Play, RefreshCw, RotateCcw, Square, Zap } from "lucide-react";
import { apiFetch, type CapitalStatus, type DashboardSummary, type EquityPoint, type EquityTransferMarker } from "../api";
import { EquityChart } from "../components/EquityChart";

const STATE_META: Record<string, { label: string; cls: string }> = {
  RUNNING: { label: "运行中", cls: "badge-green" },
  RECONCILING: { label: "对账中", cls: "badge-blue" },
  PAUSED_NO_NEW_ENTRIES: { label: "暂停开新仓", cls: "badge-amber" },
  COOLDOWN_DAILY_LOSS: { label: "单日亏损冷却", cls: "badge-amber" },
  HALTED_CIRCUIT_BREAKER: { label: "回撤熔断锁定", cls: "badge-red" },
  STOPPED: { label: "已停止", cls: "badge-dim" },
};

export function OverviewTab({
  summary,
  points,
  transfers = [],
  onAction,
  onRefresh,
  onToast,
}: {
  summary: DashboardSummary;
  points: EquityPoint[];
  transfers?: EquityTransferMarker[];
  onAction: (path: string, body?: any, okMsg?: string) => Promise<void>;
  onRefresh: () => Promise<void>;
  onToast: (msg: string) => void;
}) {
  const [killOpen, setKillOpen] = useState(false);
  const [confirmText, setConfirmText] = useState("");
  const [chartView, setChartView] = useState<"equity" | "nav">("equity");
  const [transferModal, setTransferModal] = useState<"DEPOSIT" | "WITHDRAW" | null>(null);
  const [transferAmount, setTransferAmount] = useState("");
  const [transferNote, setTransferNote] = useState("");
  const [transferBusy, setTransferBusy] = useState(false);
  const [syncingBinance, setSyncingBinance] = useState(false);
  const [capStatus, setCapStatus] = useState<CapitalStatus | null>(null);

  const st = STATE_META[summary.engine_state] || { label: summary.engine_state, cls: "badge-dim" };
  const totalPnl = summary.realized_pnl_usdt + summary.unrealized_pnl_usdt;
  const pnlCls = totalPnl >= 0 ? "pos-green" : "pos-red";
  const twrPct = summary.twr_return_pct ?? summary.total_return_pct;
  const navVal = summary.nav ?? 1.0;

  const openTransferModal = async (kind: "DEPOSIT" | "WITHDRAW") => {
    setTransferModal(kind);
    setTransferAmount("");
    setTransferNote("");
    setCapStatus(null);
    try {
      const cs = await apiFetch<CapitalStatus>("/api/capital/status");
      setCapStatus(cs);
    } catch (err: any) {
      onToast(`读取资金状态失败: ${err.message}`);
    }
  };

  const submitTransfer = async () => {
    if (!transferModal) return;
    const amt = Number(transferAmount);
    if (!Number.isFinite(amt) || amt <= 0) {
      onToast("请输入大于 0 的划转金额");
      return;
    }
    setTransferBusy(true);
    try {
      await apiFetch("/api/capital/transfer", {
        method: "POST",
        body: JSON.stringify({
          type: transferModal,
          amount_usdt: amt,
          note: transferNote.trim(),
        }),
      });
      onToast(
        transferModal === "DEPOSIT"
          ? `已登记入金 +${amt.toFixed(2)} USDT（NAV 与回撤比例已自动保护）`
          : `已登记出金 -${amt.toFixed(2)} USDT（NAV 与回撤比例已自动保护）`
      );
      setTransferModal(null);
      await onRefresh();
    } catch (err: any) {
      onToast(`划转失败: ${err.message}`);
    } finally {
      setTransferBusy(false);
    }
  };

  const handleSyncBinance = async () => {
    setSyncingBinance(true);
    try {
      const res = await apiFetch<{ synced: number; anchored?: boolean }>("/api/capital/sync-binance", {
        method: "POST",
      });
      if (res.anchored) {
        onToast("已锚定币安划转同步水位，后续新划转将自动入账");
      } else if (res.synced > 0) {
        onToast(`已从币安同步 ${res.synced} 笔 USDT 划转记录`);
      } else {
        onToast("币安无新的 USDT 划转记录");
      }
      await onRefresh();
    } catch (err: any) {
      onToast(`同步币安划转失败: ${err.message}`);
    } finally {
      setSyncingBinance(false);
    }
  };

  const handleInitFromBinance = async () => {
    setSyncingBinance(true);
    try {
      const res = await apiFetch<{ principal_usdt: number }>("/api/capital/init-from-binance", {
        method: "POST",
      });
      onToast(`已按币安合约余额初始化实盘起点：${res.principal_usdt.toFixed(2)} USDT`);
      await onRefresh();
    } catch (err: any) {
      onToast(`初始化失败: ${err.message}`);
    } finally {
      setSyncingBinance(false);
    }
  };

  const previewAmt = Number(transferAmount);
  const hasPreview = Number.isFinite(previewAmt) && previewAmt > 0 && capStatus !== null;
  const previewEquity = hasPreview
    ? transferModal === "DEPOSIT"
      ? capStatus!.equity_total_usdt + previewAmt
      : Math.max(0, capStatus!.equity_total_usdt - previewAmt)
    : null;

  return (
    <div>
      <div className="card">
        <div className="control-bar">
          <div style={{ display: "flex", alignItems: "center", gap: 10, flexWrap: "wrap" }}>
            <span className={`badge ${st.cls}`}>{st.label}</span>
            <span
              className={`badge ${
                summary.execution_mode === "PAPER"
                  ? "badge-blue"
                  : summary.binance_env === "DEMO"
                    ? "badge-amber"
                    : "badge-red"
              }`}
            >
              {summary.execution_mode === "PAPER"
                ? "模拟盘 PAPER (本地撮合)"
                : summary.binance_env === "DEMO"
                  ? "币安模拟交易 LIVE (Demo)"
                  : "实盘 LIVE (币安主网)"}
            </span>
            <span className="badge badge-purple">
              {summary.capital_mode === "COMPOUND" ? "自动复利" : "单利锁利"}
            </span>
            <span
              className={`badge ${
                summary.strategy_style === "CONSERVATIVE"
                  ? "badge-green"
                  : summary.strategy_style === "AGGRESSIVE"
                    ? "badge-amber"
                    : "badge-blue"
              }`}
            >
              {summary.strategy_style === "CONSERVATIVE"
                ? "保守风格"
                : summary.strategy_style === "AGGRESSIVE"
                  ? "进取风格"
                  : "平衡风格"}
            </span>
            <span className={`badge ${summary.ws_connected ? "badge-green" : "badge-dim"}`}>
              {summary.offline_mode ? "离线模式" : summary.ws_connected ? "WS 行情正常" : "WS 未连接"}
            </span>
            {summary.is_thinking && <span className="badge badge-blue">AI 思考决策中...</span>}
          </div>

          <div className="btn-group">
            {summary.engine_state === "HALTED_CIRCUIT_BREAKER" && (
              <button
                className="btn btn-amber"
                onClick={() => onAction("/api/control/reset-breaker", undefined, "已解除回撤熔断并进入暂停态")}
              >
                <RotateCcw size={14} /> 解除熔断
              </button>
            )}
            <button
              className="btn btn-green"
              disabled={summary.engine_state === "RUNNING" || summary.engine_state === "HALTED_CIRCUIT_BREAKER"}
              onClick={() => onAction("/api/control/start", undefined, "引擎已启动")}
            >
              <Play size={14} /> 启动
            </button>
            <button
              className="btn btn-amber"
              disabled={summary.engine_state !== "RUNNING"}
              onClick={() => onAction("/api/control/pause", undefined, "已暂停开新仓（保留持仓管理）")}
            >
              <Pause size={14} /> 暂停开新仓
            </button>
            <button
              className="btn"
              disabled={summary.engine_state === "STOPPED"}
              onClick={() => onAction("/api/control/stop", undefined, "已停止调度器（保留已有止损单）")}
            >
              <Square size={14} /> 停止
            </button>
            <button
              className="btn btn-primary"
              onClick={() => onAction("/api/control/manual-wake", undefined, "已投递手动巡检唤醒指令")}
            >
              <Zap size={14} /> 手动唤醒 AI
            </button>
            <button className="btn btn-danger" onClick={() => setKillOpen(true)}>
              <AlertTriangle size={14} /> 紧急全平
            </button>
          </div>
        </div>
      </div>

      <div className="kpi-grid">
        <div className="kpi-card">
          <div className="kpi-label">有效本金池 / 风险基数</div>
          <div className="kpi-val mono">{summary.principal_usdt.toFixed(2)}</div>
          <div className="kpi-sub mono">
            E_base: {summary.sizing_base_usdt.toFixed(2)} USDT
            {(summary.total_deposited_usdt || 0) > 0 || (summary.total_withdrawn_usdt || 0) > 0
              ? ` · 入 ${(summary.total_deposited_usdt || 0).toFixed(0)} / 出 ${(summary.total_withdrawn_usdt || 0).toFixed(0)}`
              : ""}
          </div>
          <div className="btn-group" style={{ marginTop: 8, gap: 6 }}>
            <button
              className="btn"
              style={{ padding: "3px 8px", fontSize: 11 }}
              onClick={() => openTransferModal("DEPOSIT")}
            >
              <ArrowDownCircle size={12} /> 入金
            </button>
            <button
              className="btn"
              style={{ padding: "3px 8px", fontSize: 11 }}
              onClick={() => openTransferModal("WITHDRAW")}
            >
              <ArrowUpCircle size={12} /> 出金
            </button>
            {summary.execution_mode === "LIVE" && (
              <button
                className="btn"
                style={{ padding: "3px 8px", fontSize: 11 }}
                disabled={syncingBinance}
                onClick={handleSyncBinance}
              >
                <RefreshCw size={11} /> {syncingBinance ? "同步中..." : "同步币安"}
              </button>
            )}
            {summary.execution_mode === "LIVE" && !summary.has_ledger_activity && (
              <button
                className="btn btn-primary"
                style={{ padding: "3px 8px", fontSize: 11 }}
                disabled={syncingBinance}
                onClick={handleInitFromBinance}
              >
                对齐币安余额
              </button>
            )}
          </div>
        </div>
        <div className="kpi-card">
          <div className="kpi-label">当前总净值</div>
          <div className={`kpi-val mono ${pnlCls}`}>{summary.equity_total_usdt.toFixed(2)}</div>
          <div className="kpi-sub mono">
            TWR {twrPct >= 0 ? "+" : ""}{twrPct.toFixed(2)}% (NAV {navVal.toFixed(4)}) · 盈亏 {totalPnl >= 0 ? "+" : ""}{totalPnl.toFixed(2)}
          </div>
        </div>
        <div className="kpi-card">
          <div className="kpi-label">锁定利润 (单利模式)</div>
          <div className="kpi-val mono pos-green">{summary.locked_profit_usdt.toFixed(2)}</div>
          <div className="kpi-sub mono">
            HWM: {summary.hwm_usdt.toFixed(2)}
            {(summary.withdrawn_profit_usdt || 0) > 0
              ? ` · 已提利 ${(summary.withdrawn_profit_usdt || 0).toFixed(2)}`
              : " USDT"}
          </div>
        </div>
        <div className="kpi-card">
          <div className="kpi-label">组合在险敞口 (Open Risk)</div>
          <div className="kpi-val mono">
            {summary.open_risk_usdt.toFixed(2)} / {summary.max_portfolio_risk_usdt.toFixed(2)}
          </div>
          <div className="kpi-sub">
            持仓 {summary.open_position_count} · 挂单 {summary.pending_order_count}
          </div>
        </div>
        <div className="kpi-card">
          <div className="kpi-label">当日 / 总回撤</div>
          <div className="kpi-val mono">
            {summary.daily_drawdown_pct.toFixed(2)}% / {summary.total_drawdown_pct.toFixed(2)}%
          </div>
          <div className="kpi-sub mono">
            手续费 {summary.total_fees_usdt.toFixed(2)} · 资费 {summary.total_funding_usdt.toFixed(2)}
          </div>
        </div>
      </div>

      <div className="card">
        <div className="card-title">
          <div style={{ display: "flex", alignItems: "center", gap: 10, flexWrap: "wrap" }}>
            <span>
              {chartView === "equity"
                ? "账户净值曲线（虚线为有效本金阶梯，圆点为出入金）"
                : "策略收益曲线（基金份额 NAV / 时间加权收益率，剔除出入金跳变）"}
            </span>
            <div className="btn-group" style={{ gap: 4 }}>
              <button
                className={`btn ${chartView === "equity" ? "btn-primary" : ""}`}
                style={{ padding: "3px 10px", fontSize: 11 }}
                onClick={() => setChartView("equity")}
              >
                账户净值 (USDT)
              </button>
              <button
                className={`btn ${chartView === "nav" ? "btn-primary" : ""}`}
                style={{ padding: "3px 10px", fontSize: 11 }}
                onClick={() => setChartView("nav")}
              >
                策略收益 (NAV)
              </button>
            </div>
          </div>
          <span className="text-dim" style={{ fontSize: 12 }}>
            宏观态势：{summary.macro_hazard.hazard_level}
            {summary.macro_hazard.fear_greed_index != null
              ? ` · 恐贪指数 ${summary.macro_hazard.fear_greed_index}`
              : ""}
          </span>
        </div>
        <EquityChart points={points} transfers={transfers} viewMode={chartView} />
        <div className="text-dim" style={{ fontSize: 12, marginTop: 8 }}>
          {summary.macro_hazard.summary}
        </div>
      </div>

      <div className="card">
        <div className="card-title">
          <span>实时标记价格</span>
          <RefreshCw size={13} className="text-dim" />
        </div>
        {Object.keys(summary.mark_prices).length === 0 ? (
          <div className="empty-state">尚未收到实时行情报价</div>
        ) : (
          <div style={{ display: "flex", gap: 16, flexWrap: "wrap" }}>
            {Object.entries(summary.mark_prices).map(([sym, price]) => (
              <div key={sym} className="mono" style={{ padding: "6px 12px", background: "var(--bg)", borderRadius: 8, border: "1px solid var(--border)" }}>
                <strong>{sym}</strong>: {price}
              </div>
            ))}
          </div>
        )}
      </div>

      {transferModal && (
        <div className="modal-backdrop">
          <div className="modal">
            <h3 style={{ marginTop: 0 }}>
              {transferModal === "DEPOSIT" ? "登记入金 (+ USDT)" : "登记出金 (- USDT)"}
              {" · "}
              <span className="text-dim" style={{ fontSize: 13 }}>
                {summary.execution_mode === "LIVE" ? "实盘 LIVE" : "模拟盘 PAPER"}
              </span>
            </h3>

            {summary.execution_mode === "LIVE" && transferModal === "DEPOSIT" && (
              <p className="text-dim" style={{ fontSize: 12, marginTop: 0, lineHeight: 1.5 }}>
                实盘模式下，你在币安 App 划转 USDT 后系统每 60s 会自动识别入账（或点「同步币安」），无需手动重复填写；下方手动录入仅用于 Demo 领水、特殊补录或反向冲正。
              </p>
            )}
            {summary.execution_mode === "LIVE" && transferModal === "WITHDRAW" && (
              <p className="text-dim" style={{ fontSize: 12, marginTop: 0, lineHeight: 1.5 }}>
                建议先在此登记出金（立即缩小 AI 可支配额度），再去币安 App 提现，避免 AI 按旧本金开大仓。
              </p>
            )}

            {capStatus && (
              <div
                className="mono"
                style={{
                  background: "var(--bg)",
                  border: "1px solid var(--border)",
                  borderRadius: 8,
                  padding: "8px 12px",
                  fontSize: 12,
                  marginBottom: 12,
                  lineHeight: 1.7,
                }}
              >
                <div>当前总净值: {capStatus.equity_total_usdt.toFixed(2)} USDT · 下单基数: {capStatus.sizing_base_usdt.toFixed(2)} USDT · NAV: {capStatus.nav.toFixed(4)}</div>
                {capStatus.capital_mode === "SIMPLE" && transferModal === "WITHDRAW" && (
                  <div className="pos-green">单利模式优先扣减锁定利润: {capStatus.locked_profit_usdt.toFixed(2)} USDT（超出部分扣本金）</div>
                )}
                {transferModal === "WITHDRAW" && (
                  <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
                    <span>当前最大可提: <strong>{capStatus.max_withdrawable_usdt.toFixed(2)} USDT</strong></span>
                    <button
                      type="button"
                      className="btn"
                      style={{ padding: "2px 8px", fontSize: 11 }}
                      onClick={() => setTransferAmount(String(capStatus.max_withdrawable_usdt))}
                    >
                      填入最大
                    </button>
                  </div>
                )}
                {summary.execution_mode === "LIVE" && capStatus.exchange_wallet_balance_usdt != null && (
                  <div>币安合约钱包实时余额: {capStatus.exchange_wallet_balance_usdt.toFixed(2)} USDT</div>
                )}
              </div>
            )}

            <div className="field" style={{ marginBottom: 12 }}>
              <label>划转金额 (USDT)</label>
              <input
                type="number"
                step="0.01"
                min="0"
                value={transferAmount}
                onChange={(e) => setTransferAmount(e.target.value)}
                placeholder="例如：100"
              />
            </div>
            <div className="field" style={{ marginBottom: 12 }}>
              <label>备注（可选）</label>
              <input
                value={transferNote}
                onChange={(e) => setTransferNote(e.target.value)}
                placeholder={transferModal === "DEPOSIT" ? "例如：12月定投 / 反向冲正" : "例如：提取利润 / 更正误录"}
              />
            </div>
            {previewEquity !== null && capStatus && (
              <div className="text-dim mono" style={{ fontSize: 12, marginBottom: 12 }}>
                预计总净值：{capStatus.equity_total_usdt.toFixed(2)} → <strong>{previewEquity.toFixed(2)} USDT</strong>（NAV 与回撤%保持不变）
              </div>
            )}

            <div className="btn-group" style={{ justifyContent: "flex-end" }}>
              <button className="btn" onClick={() => setTransferModal(null)} disabled={transferBusy}>
                取消
              </button>
              <button
                className={`btn ${transferModal === "DEPOSIT" ? "btn-green" : "btn-amber"}`}
                disabled={transferBusy}
                onClick={submitTransfer}
              >
                {transferBusy
                  ? "提交中..."
                  : transferModal === "DEPOSIT"
                    ? "确认入金"
                    : "确认出金"}
              </button>
            </div>
          </div>
        </div>
      )}

      {killOpen && (
        <div className="modal-backdrop">
          <div className="modal">
            <h3 style={{ marginTop: 0, color: "#fca5a5" }}>确认执行紧急全平 (Kill Switch)？</h3>
            <p className="text-dim">
              此操作会立即撤销全部挂单、以市价平掉当前模式下的所有持仓并停机。请输入 <strong>KILL</strong> 确认。
            </p>
            <div className="field" style={{ marginBottom: 14 }}>
              <input
                value={confirmText}
                onChange={(e) => setConfirmText(e.target.value)}
                placeholder="输入 KILL"
              />
            </div>
            <div className="btn-group" style={{ justifyContent: "flex-end" }}>
              <button className="btn" onClick={() => { setKillOpen(false); setConfirmText(""); }}>
                取消
              </button>
              <button
                className="btn btn-danger-solid"
                disabled={confirmText !== "KILL"}
                onClick={async () => {
                  await onAction("/api/control/kill-switch", { confirm: "KILL" }, "紧急全平已完成并停机");
                  setKillOpen(false);
                  setConfirmText("");
                }}
              >
                确认全平并停机
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
