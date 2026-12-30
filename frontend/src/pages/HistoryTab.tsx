import React from "react";
import type { CapitalTransferItem } from "../api";

export function HistoryTab({
  history,
  reflections,
  transfers = [],
}: {
  history: { stats: any; items: any[]; total: number };
  reflections: any[];
  transfers?: CapitalTransferItem[];
}) {
  return (
    <div>
      <div className="kpi-grid">
        <div className="kpi-card">
          <div className="kpi-label">历史总笔数</div>
          <div className="kpi-val mono">{history.total}</div>
        </div>
        <div className="kpi-card">
          <div className="kpi-label">胜率</div>
          <div className="kpi-val mono">{history.stats.win_rate_pct}%</div>
        </div>
        <div className="kpi-card">
          <div className="kpi-label">盈亏比 (Profit Factor)</div>
          <div className="kpi-val mono">{history.stats.profit_factor}</div>
        </div>
        <div className="kpi-card">
          <div className="kpi-label">平均 R 倍数</div>
          <div className="kpi-val mono">{history.stats.avg_r_multiple}R</div>
        </div>
      </div>

      <div className="card">
        <div className="card-title">历史已平仓交易明细</div>
        {history.items.length === 0 ? (
          <div className="empty-state">暂无历史平仓记录</div>
        ) : (
          <div className="table-wrap">
            <table>
              <thead>
                <tr>
                  <th>币种</th>
                  <th>方向/杠杆</th>
                  <th>开仓均价</th>
                  <th>平仓均价</th>
                  <th>净盈亏</th>
                  <th>R 倍数</th>
                  <th>手续费/资费</th>
                  <th>平仓原因</th>
                  <th>平仓时间</th>
                </tr>
              </thead>
              <tbody>
                {history.items.map((p) => (
                  <tr key={p.id}>
                    <td className="mono">{p.symbol}</td>
                    <td>
                      <span className={`badge ${p.side === "LONG" ? "badge-green" : "badge-red"}`}>
                        {p.side} {p.leverage}x
                      </span>
                    </td>
                    <td className="mono">{p.avg_entry_price}</td>
                    <td className="mono">{p.avg_exit_price ?? "-"}</td>
                    <td className={`mono ${p.realized_pnl_usdt >= 0 ? "pos-green" : "pos-red"}`}>
                      {p.realized_pnl_usdt >= 0 ? "+" : ""}{p.realized_pnl_usdt}
                    </td>
                    <td className="mono">{p.r_multiple != null ? `${p.r_multiple}R` : "-"}</td>
                    <td className="mono text-dim">{p.fees_paid_usdt} / {p.funding_paid_usdt}</td>
                    <td>{p.close_reason || p.status}</td>
                    <td className="text-dim">{p.closed_at ? p.closed_at.slice(0, 19).replace("T", " ") : "-"}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>

      <div className="card">
        <div className="card-title">资金划转流水 ({transfers.length})</div>
        {transfers.length === 0 ? (
          <div className="empty-state">暂无币安自动同步划转记录</div>
        ) : (
          <div className="table-wrap">
            <table>
              <thead>
                <tr>
                  <th>时间</th>
                  <th>类型</th>
                  <th>来源</th>
                  <th>金额 (USDT)</th>
                  <th>利润/本金拆分</th>
                  <th>权益变化</th>
                  <th>NAV</th>
                  <th>备注</th>
                </tr>
              </thead>
              <tbody>
                {transfers.map((t) => (
                  <tr key={t.id}>
                    <td className="text-dim">{t.created_at.slice(0, 19).replace("T", " ")}</td>
                    <td>
                      <span className={`badge ${t.type === "DEPOSIT" ? "badge-green" : "badge-amber"}`}>
                        {t.type === "DEPOSIT" ? "入金" : "出金"}
                      </span>
                    </td>
                    <td>
                      <span className={`badge ${t.source === "BINANCE_SYNC" ? "badge-blue" : "badge-dim"}`}>
                        {t.source === "BINANCE_SYNC" ? "币安自动同步" : "历史手动"}
                      </span>
                    </td>
                    <td className={`mono ${t.type === "DEPOSIT" ? "pos-green" : "pos-amber"}`}>
                      {t.type === "DEPOSIT" ? "+" : "-"}{t.amount_usdt.toFixed(2)}
                    </td>
                    <td className="mono text-dim">
                      {t.type === "WITHDRAW"
                        ? `利 ${t.from_profit_usdt.toFixed(2)} / 本 ${t.from_principal_usdt.toFixed(2)}`
                        : `本 +${t.amount_usdt.toFixed(2)}`}
                    </td>
                    <td className="mono text-dim">
                      {t.equity_before.toFixed(2)} → {t.equity_after.toFixed(2)}
                    </td>
                    <td className="mono">{t.nav_after.toFixed(4)}</td>
                    <td className="text-dim">{t.note || "-"}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>

      <div className="card">
        <div className="card-title">AI 平仓复盘与长期经验库 ({reflections.length})</div>
        {reflections.length === 0 ? (
          <div className="empty-state">平仓后将自动生成复盘经验卡片</div>
        ) : (
          <div className="ref-grid">
            {reflections.map((r) => (
              <div key={r.id} className="log-item" style={{ marginBottom: 0 }}>
                <div className="log-head">
                  <span className="mono"><strong>{r.symbol}</strong> · {r.regime_tag}</span>
                  <span className={`badge ${r.realized_pnl_usdt >= 0 ? "badge-green" : "badge-red"}`}>
                    {r.outcome_tag}
                  </span>
                </div>
                <div className="text-dim mono" style={{ fontSize: 12, marginBottom: 6 }}>
                  盈亏 {r.realized_pnl_usdt} USDT · MAE {r.mae_pct ?? "-"}% · MFE {r.mfe_pct ?? "-"}% · {r.holding_minutes ?? "-"} min
                </div>
                <div className="log-text"><strong>有效点：</strong>{r.what_worked}</div>
                <div className="log-text"><strong>待改进：</strong>{r.what_failed}</div>
                <div className="log-text pos-green"><strong>纪律沉淀：</strong>{r.actionable_rule}</div>
              </div>
            ))}
          </div>
        )}
      </div>
    </div>
  );
}
