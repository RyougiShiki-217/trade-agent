import React from "react";
import type { EquityPoint, EquityTransferMarker } from "../api";

export function EquityChart({
  points,
  transfers = [],
  viewMode = "equity",
}: {
  points: EquityPoint[];
  transfers?: EquityTransferMarker[];
  viewMode?: "equity" | "nav";
}) {
  if (!points || points.length === 0) {
    return <div className="empty-state">暂无净值快照数据</div>;
  }

  const width = 920;
  const height = 220;
  const padX = 54;
  const padY = 20;

  const isNav = viewMode === "nav";
  const seriesVals = isNav ? points.map((p) => p.nav ?? 1.0) : points.map((p) => p.equity);
  const baseVals = isNav ? [1.0] : points.flatMap((p) => [p.principal, p.hwm]);
  const allVals = [...seriesVals, ...baseVals];
  const minV = Math.min(...allVals);
  const maxV = Math.max(...allVals);
  const span = Math.max(isNav ? 0.02 : 10, maxV - minV);
  const yMin = minV - span * 0.12;
  const yMax = maxV + span * 0.12;

  const xOf = (idx: number) =>
    points.length === 1
      ? width / 2
      : padX + (idx / (points.length - 1)) * (width - padX * 2);
  const yOf = (val: number) =>
    height - padY - ((val - yMin) / (yMax - yMin)) * (height - padY * 2);

  const linePath = seriesVals
    .map((v, i) => `${i === 0 ? "M" : "L"} ${xOf(i).toFixed(1)} ${yOf(v).toFixed(1)}`)
    .join(" ");
  const areaPath =
    points.length === 1
      ? ""
      : `${linePath} L ${xOf(points.length - 1).toFixed(1)} ${(height - padY).toFixed(1)} L ${padX} ${(height - padY).toFixed(1)} Z`;

  const principalPath =
    !isNav && points.length > 1
      ? points
          .map((p, i) => `${i === 0 ? "M" : "L"} ${xOf(i).toFixed(1)} ${yOf(p.principal).toFixed(1)}`)
          .join(" ")
      : "";

  const last = points[points.length - 1];
  const lastVal = seriesVals[seriesVals.length - 1];
  const color = isNav
    ? lastVal >= 1.0
      ? "#10b981"
      : "#ef4444"
    : last.equity >= last.principal
      ? "#10b981"
      : "#ef4444";

  const pointTimes = points.map((p) => Date.parse(p.timestamp));
  const markers = !isNav
    ? transfers
        .map((tr) => {
          const ts = Date.parse(tr.timestamp);
          if (!Number.isFinite(ts) || points.length === 0) return null;
          let bestIdx = 0;
          let bestDiff = Infinity;
          for (let i = 0; i < pointTimes.length; i++) {
            const diff = Math.abs(pointTimes[i] - ts);
            if (diff < bestDiff) {
              bestDiff = diff;
              bestIdx = i;
            }
          }
          return { tr, idx: bestIdx };
        })
        .filter((x): x is { tr: EquityTransferMarker; idx: number } => x !== null)
    : [];

  return (
    <div className="chart-box">
      <svg viewBox={`0 0 ${width} ${height}`} width="100%" height="220">
        <defs>
          <linearGradient id={isNav ? "navGrad" : "eqGrad"} x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor={color} stopOpacity="0.28" />
            <stop offset="100%" stopColor={color} stopOpacity="0.02" />
          </linearGradient>
        </defs>
        {[0, 0.25, 0.5, 0.75, 1].map((t) => {
          const val = yMin + (yMax - yMin) * (1 - t);
          const y = padY + t * (height - padY * 2);
          const label = isNav ? `${((val - 1) * 100).toFixed(1)}%` : val.toFixed(0);
          return (
            <g key={t}>
              <line x1={padX} y1={y} x2={width - padX} y2={y} stroke="#243044" strokeWidth="1" />
              <text x={4} y={y + 4} fill="#8ea0ba" fontSize="11">
                {label}
              </text>
            </g>
          );
        })}
        {isNav ? (
          <line
            x1={padX}
            y1={yOf(1.0)}
            x2={width - padX}
            y2={yOf(1.0)}
            stroke="#64748b"
            strokeDasharray="4 4"
            strokeWidth="1"
          />
        ) : principalPath ? (
          <path
            d={principalPath}
            fill="none"
            stroke="#64748b"
            strokeDasharray="4 4"
            strokeWidth="1.2"
          />
        ) : (
          <line
            x1={padX}
            y1={yOf(last.principal)}
            x2={width - padX}
            y2={yOf(last.principal)}
            stroke="#64748b"
            strokeDasharray="4 4"
            strokeWidth="1"
          />
        )}
        {areaPath && <path d={areaPath} fill={`url(#${isNav ? "navGrad" : "eqGrad"})`} />}
        <path d={linePath} fill="none" stroke={color} strokeWidth="2.4" />
        {points.length === 1 && (
          <circle cx={xOf(0)} cy={yOf(lastVal)} r="5" fill={color} />
        )}
        {markers.map(({ tr, idx }) => (
          <circle
            key={tr.id}
            cx={xOf(idx)}
            cy={yOf(points[idx].equity)}
            r="4.5"
            fill={tr.type === "DEPOSIT" ? "#10b981" : "#f59e0b"}
            stroke="#0b0f17"
            strokeWidth="1.5"
          >
            <title>
              {`${tr.type === "DEPOSIT" ? "入金" : "出金"} ${tr.amount_usdt} USDT (${tr.source === "BINANCE_SYNC" ? "币安自动同步" : "历史手动"})${tr.note ? ` · ${tr.note}` : ""}`}
            </title>
          </circle>
        ))}
      </svg>
    </div>
  );
}
