import React, { useEffect, useState } from "react";
import { ChevronDown, ChevronUp, Newspaper } from "lucide-react";
import type { NewsBufferSnapshot } from "../api";

const CONSUME_REASON_LABEL: Record<string, string> = {
  SCHEDULED_1H: "定时 1h",
  CRITICAL_FALLBACK: "紧急兜底",
  ANOMALY_RECON: "异动侦察",
  CONSUMED: "已消费",
};

function sourceBadgeClass(source: string): string {
  if (source === "Fed" || source === "SEC") return "badge-purple";
  if (source === "BreakingWire") return "badge-amber";
  return "badge-blue";
}

function formatDuration(sec: number): string {
  if (sec < 60) return `${sec} 秒`;
  const mins = Math.floor(sec / 60);
  if (mins < 60) return `${mins} 分钟`;
  const hrs = Math.floor(mins / 60);
  const remMins = mins % 60;
  return remMins > 0 ? `${hrs} 小时 ${remMins} 分钟` : `${hrs} 小时`;
}

function formatTime(iso: string | null | undefined): string {
  if (!iso) return "-";
  return iso.slice(11, 19);
}

function formatDateTime(iso: string | null | undefined): string {
  if (!iso) return "-";
  return iso.slice(0, 19).replace("T", " ");
}

export function NewsBufferCard({
  newsBuffer,
  defaultExpanded = true,
}: {
  newsBuffer: NewsBufferSnapshot | null;
  defaultExpanded?: boolean;
}) {
  const [expanded, setExpanded] = useState(defaultExpanded);
  const [nowMs, setNowMs] = useState(() => Date.now());
  const [countdownBase, setCountdownBase] = useState<{ sec: number; atMs: number } | null>(null);

  useEffect(() => {
    if (newsBuffer?.next_consume_in_sec != null) {
      setCountdownBase({ sec: newsBuffer.next_consume_in_sec, atMs: Date.now() });
    } else {
      setCountdownBase(null);
    }
  }, [newsBuffer?.next_consume_in_sec, newsBuffer?.last_poll_at, newsBuffer?.last_consumed_at]);

  useEffect(() => {
    if (!countdownBase) return;
    const timer = setInterval(() => setNowMs(Date.now()), 1000);
    return () => clearInterval(timer);
  }, [countdownBase]);

  const remainingSec =
    countdownBase != null
      ? Math.max(0, countdownBase.sec - Math.floor((nowMs - countdownBase.atMs) / 1000))
      : null;

  const items = newsBuffer?.items ?? [];
  const count = newsBuffer?.count ?? 0;
  const capacity = newsBuffer?.capacity ?? 30;
  const hasCritical = items.some((it) => it.is_critical);
  const offline = Boolean(newsBuffer?.offline_mode);
  const engineActive = newsBuffer?.engine_active ?? true;

  const statusMeta = offline
    ? { label: "离线模式", cls: "badge-dim" }
    : !engineActive
      ? { label: "停机暂停", cls: "badge-dim" }
      : { label: "实时同步", cls: "badge-green" };

  const consumeReasonText = newsBuffer?.last_consume_reason
    ? CONSUME_REASON_LABEL[newsBuffer.last_consume_reason] || newsBuffer.last_consume_reason
    : "";

  const emptyMessage = !newsBuffer
    ? "正在加载内存新闻容器..."
    : offline
      ? "当前处于离线模式，已禁用外部 RSS 拉取"
      : !engineActive
        ? "引擎已停止或处于熔断状态，已暂停拉取新新闻"
        : newsBuffer.last_consumed_at
          ? `容器当前为空（上次已于 ${formatDateTime(newsBuffer.last_consumed_at)} 消费 ${newsBuffer.last_consumed_count} 条，等待新 RSS 入队）`
          : "容器当前为空，正在等待首次 RSS 轮询入队";

  return (
    <div className="card">
      <div className="card-title" style={{ marginBottom: expanded ? 10 : 0, flexWrap: "wrap" }}>
        <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
          <Newspaper size={15} color="#93c5fd" />
          <span>实时新闻容器（副脑待消费队列）</span>
          <span className="badge badge-blue mono">
            {count} / {capacity} 条
          </span>
          <span className={`badge ${statusMeta.cls}`}>{statusMeta.label}</span>
          {hasCritical && <span className="badge badge-red">含紧急快讯</span>}
        </div>
        <div style={{ display: "flex", alignItems: "center", gap: 10, flexWrap: "wrap" }}>
          {remainingSec != null && (
            <span className="text-dim mono" style={{ fontSize: 12 }}>
              下次定时消费：{remainingSec === 0 ? "就绪（待下轮轮询）" : formatDuration(remainingSec)}
            </span>
          )}
          <button
            className="btn"
            style={{ padding: "3px 9px", fontSize: 12 }}
            onClick={() => setExpanded((prev) => !prev)}
          >
            {expanded ? <ChevronUp size={13} /> : <ChevronDown size={13} />}
            {expanded ? "收起" : "展开"}
          </button>
        </div>
      </div>

      {expanded && (
        <>
          {newsBuffer && (
            <div className="news-meta-bar mono">
              <span>轮询周期：{formatDuration(newsBuffer.poll_interval_sec)}</span>
              <span>固定消费周期：{formatDuration(newsBuffer.consume_interval_sec)}</span>
              <span>最近轮询：{formatDateTime(newsBuffer.last_poll_at)}</span>
              <span>
                上次消费：
                {newsBuffer.last_consumed_at
                  ? `${formatDateTime(newsBuffer.last_consumed_at)}（${newsBuffer.last_consumed_count} 条 · ${consumeReasonText}）`
                  : "暂无"}
              </span>
            </div>
          )}

          {items.length === 0 ? (
            <div className="empty-state" style={{ padding: "18px 12px" }}>
              {emptyMessage}
            </div>
          ) : (
            <div className="news-buffer-list">
              {items.map((item, idx) => (
                <div key={`${item.headline}-${idx}`} className="news-buffer-item">
                  <div className="news-buffer-main">
                    <span className={`badge ${sourceBadgeClass(item.source)}`}>{item.source}</span>
                    {item.is_critical && <span className="badge badge-red">紧急</span>}
                    <span className="news-buffer-title">{item.title}</span>
                  </div>
                  <span className="text-dim mono" style={{ fontSize: 11.5, flexShrink: 0 }}>
                    {formatTime(item.buffered_at)}
                  </span>
                </div>
              ))}
            </div>
          )}
        </>
      )}
    </div>
  );
}
