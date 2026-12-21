import React from "react";
import type { DecisionLog } from "../api";

const VERDICT_CLS: Record<string, string> = {
  APPROVED: "badge-green",
  CLAMPED: "badge-amber",
  REJECTED: "badge-red",
};

export function LogsTab({ logs }: { logs: DecisionLog[] }) {
  return (
    <div className="card">
      <div className="card-title">AI 实时思考与硬风控审计日志流 ({logs.length})</div>
      {logs.length === 0 ? (
        <div className="empty-state">暂无 AI 决策日志（启动引擎或点击“手动唤醒 AI”生成）</div>
      ) : (
        logs.map((l) => (
          <div key={l.id} className="log-item">
            <div className="log-head">
              <div style={{ display: "flex", gap: 6, flexWrap: "wrap", alignItems: "center" }}>
                <span className="badge badge-purple">{l.role}</span>
                <span className="badge badge-blue">{l.trigger_type}</span>
                <span className={`badge ${l.status === "SUCCESS" ? "badge-green" : "badge-red"}`}>
                  {l.status}
                </span>
                <span className="text-dim mono" style={{ fontSize: 12 }}>{l.model_name}</span>
              </div>
              <div className="text-dim mono" style={{ fontSize: 12 }}>
                {l.latency_ms}ms · ${Number(l.cost_usd || 0).toFixed(5)} · {l.created_at.slice(0, 19).replace("T", " ")}
              </div>
            </div>
            <div className="text-dim" style={{ fontSize: 12, marginBottom: 4 }}>
              触发摘要：{l.trigger_summary}
            </div>
            {l.market_assessment && (
              <div className="log-text">
                <strong>盘面判断：</strong>{l.market_assessment}
              </div>
            )}
            {l.inner_monologue && (
              <div className="log-text">
                <strong>内心独白：</strong>{l.inner_monologue}
              </div>
            )}
            {l.risk_audit && l.risk_audit.length > 0 && (
              <div className="audit-pill-row">
                {l.risk_audit.map((a, idx) => (
                  <span key={idx} className={`badge ${VERDICT_CLS[a.verdict] || "badge-dim"}`} title={a.reasons.join("; ")}>
                    {a.verdict} · {a.action}{a.symbol ? ` ${a.symbol}` : ""}
                    {a.reasons?.[0] ? ` — ${a.reasons[0]}` : ""}
                  </span>
                ))}
              </div>
            )}
          </div>
        ))
      )}
    </div>
  );
}
