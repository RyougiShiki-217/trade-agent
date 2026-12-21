import React from "react";
import type { EquityPoint } from "../api";

export function EquityChart({ points }: { points: EquityPoint[] }) {
  if (!points || points.length === 0) {
    return <div className="empty-state">暂无净值快照数据</div>;
  }

  const width = 920;
  const height = 220;
  const padX = 48;
  const padY = 20;

  const vals = points.flatMap((p) => [p.equity, p.principal, p.hwm]);
  const minV = Math.min(...vals);
  const maxV = Math.max(...vals);
  const span = Math.max(10, maxV - minV);
  const yMin = minV - span * 0.1;
  const yMax = maxV + span * 0.1;

  const xOf = (idx: number) =>
    points.length === 1
      ? width / 2
      : padX + (idx / (points.length - 1)) * (width - padX * 2);
  const yOf = (val: number) =>
    height - padY - ((val - yMin) / (yMax - yMin)) * (height - padY * 2);

  const linePath = points
    .map((p, i) => `${i === 0 ? "M" : "L"} ${xOf(i).toFixed(1)} ${yOf(p.equity).toFixed(1)}`)
    .join(" ");
  const areaPath =
    points.length === 1
      ? ""
      : `${linePath} L ${xOf(points.length - 1).toFixed(1)} ${(height - padY).toFixed(1)} L ${padX} ${(height - padY).toFixed(1)} Z`;

  const last = points[points.length - 1];
  const color = last.equity >= last.principal ? "#10b981" : "#ef4444";

  return (
    <div className="chart-box">
      <svg viewBox={`0 0 ${width} ${height}`} width="100%" height="220">
        <defs>
          <linearGradient id="eqGrad" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor={color} stopOpacity="0.28" />
            <stop offset="100%" stopColor={color} stopOpacity="0.02" />
          </linearGradient>
        </defs>
        {[0, 0.25, 0.5, 0.75, 1].map((t) => {
          const val = yMin + (yMax - yMin) * (1 - t);
          const y = padY + t * (height - padY * 2);
          return (
            <g key={t}>
              <line x1={padX} y1={y} x2={width - padX} y2={y} stroke="#243044" strokeWidth="1" />
              <text x={4} y={y + 4} fill="#8ea0ba" fontSize="11">
                {val.toFixed(0)}
              </text>
            </g>
          );
        })}
        <line
          x1={padX}
          y1={yOf(last.principal)}
          x2={width - padX}
          y2={yOf(last.principal)}
          stroke="#64748b"
          strokeDasharray="4 4"
          strokeWidth="1"
        />
        {areaPath && <path d={areaPath} fill="url(#eqGrad)" />}
        <path d={linePath} fill="none" stroke={color} strokeWidth="2.4" />
        {points.length === 1 && (
          <circle cx={xOf(0)} cy={yOf(last.equity)} r="5" fill={color} />
        )}
      </svg>
    </div>
  );
}
