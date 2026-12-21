import React, { useState } from "react";
import type { ActivePosition } from "../api";

export function PositionsTab({
  positions,
  orders,
  alerts,
}: {
  positions: ActivePosition[];
  orders: any[];
  alerts: any[];
}) {
  const [expanded, setExpanded] = useState<string | null>(null);

  return (
    <div>
      <div className="card">
        <div className="card-title">活跃持仓与交易剧本 ({positions.length})</div>
        {positions.length === 0 ? (
          <div className="empty-state">当前空仓等待中</div>
        ) : (
          <div className="table-wrap">
            <table>
              <thead>
                <tr>
                  <th>币种</th>
                  <th>方向/杠杆</th>
                  <th>数量</th>
                  <th>开仓均价</th>
                  <th>标记价</th>
                  <th>当前止损</th>
                  <th>强平价</th>
                  <th>剩余风险 R</th>
                  <th>浮盈亏 (USDT)</th>
                  <th>剧本</th>
                </tr>
              </thead>
              <tbody>
                {positions.map((p) => (
                  <React.Fragment key={p.id}>
                    <tr>
                      <td className="mono"><strong>{p.symbol}</strong></td>
                      <td>
                        <span className={`badge ${p.side === "LONG" ? "badge-green" : "badge-red"}`}>
                          {p.side} {p.leverage}x
                        </span>
                      </td>
                      <td className="mono">{p.qty_remaining}</td>
                      <td className="mono">{p.avg_entry_price}</td>
                      <td className="mono">{p.mark_price}</td>
                      <td className="mono">{p.current_stop_loss}</td>
                      <td className="mono text-dim">{p.liquidation_price}</td>
                      <td className="mono">{p.open_risk_usdt.toFixed(2)}</td>
                      <td className={`mono ${p.unrealized_pnl_usdt >= 0 ? "pos-green" : "pos-red"}`}>
                        {p.unrealized_pnl_usdt >= 0 ? "+" : ""}{p.unrealized_pnl_usdt.toFixed(2)}
                      </td>
                      <td>
                        <button className="btn" onClick={() => setExpanded(expanded === p.id ? null : p.id)}>
                          {expanded === p.id ? "收起" : "查看剧本"}
                        </button>
                      </td>
                    </tr>
                    {expanded === p.id && p.thesis && (
                      <tr className="expand-row">
                        <td colSpan={10}>
                          <div><strong>状态/大势：</strong>{p.thesis.market_regime} / {p.thesis.htf_bias} · 置信度 {(p.thesis.confidence * 100).toFixed(0)}% · 周期 {p.thesis.expected_horizon}</div>
                          <div><strong>入场逻辑：</strong>{p.thesis.entry_logic}</div>
                          <div><strong>失效止损价：</strong><span className="mono">{p.thesis.invalidation_price}</span></div>
                          {p.thesis.latest_management_note && (
                            <div><strong>最新复核：</strong>{p.thesis.latest_management_note}</div>
                          )}
                          <div style={{ marginTop: 6 }}>
                            <strong>保护单：</strong>
                            {p.protection_orders.map((o) => (
                              <span key={o.id} className="badge badge-dim" style={{ marginLeft: 6 }}>
                                {o.purpose} @ {o.stop_price} ({o.qty})
                              </span>
                            ))}
                          </div>
                        </td>
                      </tr>
                    )}
                  </React.Fragment>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>

      <div className="card">
        <div className="card-title">活跃挂单与条件保护单 ({orders.length})</div>
        {orders.length === 0 ? (
          <div className="empty-state">无未成交挂单</div>
        ) : (
          <div className="table-wrap">
            <table>
              <thead>
                <tr>
                  <th>币种</th>
                  <th>用途</th>
                  <th>类型</th>
                  <th>方向</th>
                  <th>委托/触发价</th>
                  <th>数量</th>
                  <th>状态</th>
                  <th>过期时间</th>
                </tr>
              </thead>
              <tbody>
                {orders.map((o) => (
                  <tr key={o.id}>
                    <td className="mono">{o.symbol}</td>
                    <td><span className="badge badge-blue">{o.purpose}</span></td>
                    <td className="mono">{o.type}</td>
                    <td className={o.side === "BUY" ? "pos-green" : "pos-red"}>{o.side}</td>
                    <td className="mono">{o.stop_price ?? o.requested_price ?? "-"}</td>
                    <td className="mono">{o.qty}</td>
                    <td className="mono">{o.status}</td>
                    <td className="text-dim">{o.expire_at ? o.expire_at.slice(0, 19).replace("T", " ") : "-"}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>

      <div className="card">
        <div className="card-title">AI 自设价格关注闹钟 ({alerts.length})</div>
        {alerts.length === 0 ? (
          <div className="empty-state">暂无价格关注闹钟</div>
        ) : (
          <div className="table-wrap">
            <table>
              <thead>
                <tr>
                  <th>币种</th>
                  <th>条件</th>
                  <th>关注区间</th>
                  <th>意图说明</th>
                  <th>状态</th>
                </tr>
              </thead>
              <tbody>
                {alerts.map((a) => (
                  <tr key={a.id}>
                    <td className="mono">{a.symbol}</td>
                    <td className="mono">{a.direction}</td>
                    <td className="mono">{a.price_low} ~ {a.price_high}</td>
                    <td>{a.intent_note}</td>
                    <td>
                      <span className={`badge ${a.status === "ACTIVE" ? "badge-green" : "badge-dim"}`}>
                        {a.status}
                      </span>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>
    </div>
  );
}
