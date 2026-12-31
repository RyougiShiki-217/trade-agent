import React, { useState } from "react";
import type { DecisionLog, DecisionLogPage, NewsBufferSnapshot } from "../api";
import { NewsBufferCard } from "../components/NewsBufferCard";

const VERDICT_CLS: Record<string, string> = {
  APPROVED: "badge-green",
  CLAMPED: "badge-amber",
  REJECTED: "badge-red",
};

function splitHeadline(headline: string): { source: string; title: string } {
  if (headline.startsWith("[")) {
    const end = headline.indexOf("]");
    if (end > 1) {
      const source = headline.slice(1, end).trim() || "RSS";
      const title = headline.slice(end + 1).trim();
      return { source, title: title || headline };
    }
  }
  return { source: "RSS", title: headline };
}

function newsSourceBadgeClass(source: string): string {
  if (source === "Fed" || source === "SEC") return "badge-purple";
  if (source === "BreakingWire") return "badge-amber";
  if (source === "QuickSearch") return "badge-green";
  return "badge-blue";
}

function roleTextLabels(role: string): { assess: string; detail: string } {
  if (role === "HELPER_NEWS") return { assess: "风险评级", detail: "情报摘要" };
  if (role === "HELPER_REFLECTION") return { assess: "复盘标签", detail: "纪律沉淀" };
  return { assess: "盘面判断", detail: "内心独白" };
}

function PaginationBar({
  pageData,
  onPageChange,
}: {
  pageData: DecisionLogPage;
  onPageChange: (page: number) => void;
}) {
  const { total, page, page_size, total_pages } = pageData;
  return (
    <div className="pagination-bar">
      <div className="text-dim mono" style={{ fontSize: 12 }}>
        共 {total} 条 · 每页 {page_size} 条 · 第 {page} / {total_pages} 页
      </div>
      <div className="btn-group" style={{ gap: 6 }}>
        <button
          className="btn"
          style={{ padding: "4px 10px", fontSize: 12 }}
          disabled={page <= 1}
          onClick={() => onPageChange(1)}
        >
          首页
        </button>
        <button
          className="btn"
          style={{ padding: "4px 10px", fontSize: 12 }}
          disabled={page <= 1}
          onClick={() => onPageChange(page - 1)}
        >
          上一页
        </button>
        <button
          className="btn"
          style={{ padding: "4px 10px", fontSize: 12 }}
          disabled={page >= total_pages}
          onClick={() => onPageChange(page + 1)}
        >
          下一页
        </button>
        <button
          className="btn"
          style={{ padding: "4px 10px", fontSize: 12 }}
          disabled={page >= total_pages}
          onClick={() => onPageChange(total_pages)}
        >
          末页
        </button>
      </div>
    </div>
  );
}

function DecisionLogItem({ log }: { log: DecisionLog }) {
  const labels = roleTextLabels(log.role);
  const consumed = log.consumed_news ?? [];

  return (
    <div className="log-item">
      <div className="log-head">
        <div style={{ display: "flex", gap: 6, flexWrap: "wrap", alignItems: "center" }}>
          <span className={`badge ${log.role === "CHIEF_TRADER" ? "badge-blue" : "badge-purple"}`}>
            {log.role}
          </span>
          <span className="badge badge-blue">{log.trigger_type}</span>
          <span className={`badge ${log.status === "SUCCESS" ? "badge-green" : "badge-red"}`}>
            {log.status}
          </span>
          <span className="text-dim mono" style={{ fontSize: 12 }}>{log.model_name}</span>
        </div>
        <div className="text-dim mono" style={{ fontSize: 12 }}>
          {log.latency_ms}ms · {log.created_at.slice(0, 19).replace("T", " ")}
        </div>
      </div>

      <div className="text-dim" style={{ fontSize: 12, marginBottom: 4 }}>
        触发摘要：{log.trigger_summary}
      </div>

      {log.market_assessment && (
        <div className="log-text">
          <strong>{labels.assess}：</strong>{log.market_assessment}
        </div>
      )}

      {log.inner_monologue && (
        <div className="log-text">
          <strong>{labels.detail}：</strong>{log.inner_monologue}
        </div>
      )}

      {log.role === "HELPER_NEWS" && (
        <div className="consumed-news-box">
          {consumed.length > 0 ? (
            <>
              <div className="consumed-news-title">
                本次消费新闻 ({consumed.length} 条)
              </div>
              <div className="consumed-news-list">
                {consumed.map((headline, idx) => {
                  const { source, title } = splitHeadline(headline);
                  return (
                    <div key={`${log.id}-${idx}-${headline}`} className="consumed-news-item">
                      <span className={`badge ${newsSourceBadgeClass(source)}`}>{source}</span>
                      <span className="consumed-news-text">{title}</span>
                    </div>
                  );
                })}
              </div>
            </>
          ) : (
            <div className="text-dim" style={{ fontSize: 12 }}>
              本次消费新闻：无记录（早期日志或仅网页搜索侦察）
            </div>
          )}
        </div>
      )}

      {log.risk_audit && log.risk_audit.length > 0 && (
        <div className="audit-pill-row">
          {log.risk_audit.map((a, idx) => (
            <span
              key={idx}
              className={`badge ${VERDICT_CLS[a.verdict] || "badge-dim"}`}
              title={a.reasons.join("; ")}
            >
              {a.verdict} · {a.action}{a.symbol ? ` ${a.symbol}` : ""}
              {a.reasons?.[0] ? ` — ${a.reasons[0]}` : ""}
            </span>
          ))}
        </div>
      )}
    </div>
  );
}

export function LogsTab({
  chiefLogs,
  helperLogs,
  onChiefPageChange,
  onHelperPageChange,
  newsBuffer = null,
}: {
  chiefLogs: DecisionLogPage;
  helperLogs: DecisionLogPage;
  onChiefPageChange: (page: number) => void;
  onHelperPageChange: (page: number) => void;
  newsBuffer?: NewsBufferSnapshot | null;
}) {
  const [activeGroup, setActiveGroup] = useState<"chief" | "helper">("chief");
  const current = activeGroup === "chief" ? chiefLogs : helperLogs;
  const handlePageChange = activeGroup === "chief" ? onChiefPageChange : onHelperPageChange;

  return (
    <div>
      <NewsBufferCard newsBuffer={newsBuffer} defaultExpanded={false} />
      <div className="card">
        <div className="card-title" style={{ flexWrap: "wrap", gap: 10 }}>
          <span>AI 实时思考与硬风控审计日志流</span>
          <div className="sub-tabs">
            <button
              className={`sub-tab ${activeGroup === "chief" ? "active" : ""}`}
              onClick={() => setActiveGroup("chief")}
            >
              主脑思考流 ({chiefLogs.total})
            </button>
            <button
              className={`sub-tab ${activeGroup === "helper" ? "active" : ""}`}
              onClick={() => setActiveGroup("helper")}
            >
              副脑思考流 ({helperLogs.total})
            </button>
          </div>
        </div>

        {current.items.length === 0 ? (
          <div className="empty-state">
            {activeGroup === "chief"
              ? "暂无主脑决策日志（启动引擎或点击“手动唤醒 AI”生成）"
              : "暂无副脑思考日志（RSS 消费、异动侦察或平仓复盘后生成）"}
          </div>
        ) : (
          current.items.map((l) => <DecisionLogItem key={l.id} log={l} />)
        )}

        <PaginationBar pageData={current} onPageChange={handlePageChange} />
      </div>
    </div>
  );
}
