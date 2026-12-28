import React, { useCallback, useEffect, useState } from "react";
import { Activity, Bot, History, Layers, LogOut, Settings, ShieldCheck } from "lucide-react";
import {
  apiFetch,
  type ActivePosition,
  type CapitalTransferItem,
  type DashboardSummary,
  type DecisionLog,
  type EquityPoint,
  type EquityTransferMarker,
} from "./api";
import { LoginPage } from "./pages/LoginPage";
import { OverviewTab } from "./pages/OverviewTab";
import { PositionsTab } from "./pages/PositionsTab";
import { LogsTab } from "./pages/LogsTab";
import { HistoryTab } from "./pages/HistoryTab";
import { SettingsTab } from "./pages/SettingsTab";

type TabKey = "overview" | "positions" | "logs" | "history" | "settings";

export function App() {
  const [authed, setAuthed] = useState<boolean | null>(null);
  const [initialized, setInitialized] = useState<boolean>(true);
  const [tab, setTab] = useState<TabKey>("overview");
  const [summary, setSummary] = useState<DashboardSummary | null>(null);
  const [points, setPoints] = useState<EquityPoint[]>([]);
  const [chartTransfers, setChartTransfers] = useState<EquityTransferMarker[]>([]);
  const [transfers, setTransfers] = useState<CapitalTransferItem[]>([]);
  const [positions, setPositions] = useState<ActivePosition[]>([]);
  const [orders, setOrders] = useState<any[]>([]);
  const [alerts, setAlerts] = useState<any[]>([]);
  const [logs, setLogs] = useState<DecisionLog[]>([]);
  const [history, setHistory] = useState<{ stats: any; items: any[]; total: number }>({
    stats: { win_rate_pct: 0, profit_factor: 0, avg_r_multiple: 0 },
    items: [],
    total: 0,
  });
  const [reflections, setReflections] = useState<any[]>([]);
  const [config, setConfig] = useState<any>(null);
  const [toast, setToast] = useState("");

  const showToast = useCallback((msg: string) => {
    setToast(msg);
    setTimeout(() => setToast((cur) => (cur === msg ? "" : cur)), 3200);
  }, []);

  const loadAll = useCallback(async () => {
    try {
      const [sum, eq, pos, ord, al, lg, hi, rf, cfg, tr] = await Promise.all([
        apiFetch<DashboardSummary>("/api/dashboard/summary"),
        apiFetch<{ points: EquityPoint[]; transfers?: EquityTransferMarker[] }>("/api/equity/history?range=30d"),
        apiFetch<{ items: ActivePosition[] }>("/api/positions/active"),
        apiFetch<{ items: any[] }>("/api/orders/pending"),
        apiFetch<{ items: any[] }>("/api/alerts"),
        apiFetch<{ items: DecisionLog[] }>("/api/logs/decisions?page=1&page_size=50"),
        apiFetch<{ stats: any; items: any[]; total: number }>("/api/positions/history?page=1&page_size=50"),
        apiFetch<{ items: any[] }>("/api/reflections"),
        apiFetch<any>("/api/config"),
        apiFetch<{ items: CapitalTransferItem[] }>("/api/capital/transfers?page=1&page_size=50"),
      ]);
      setSummary(sum);
      setPoints(eq.points);
      setChartTransfers(eq.transfers || []);
      setTransfers(tr.items || []);
      setPositions(pos.items);
      setOrders(ord.items);
      setAlerts(al.items);
      setLogs(lg.items);
      setHistory(hi);
      setReflections(rf.items);
      setConfig((prev: any) =>
        prev &&
        prev.updated_at === cfg.updated_at &&
        prev.execution_mode === cfg.execution_mode &&
        prev.agy_cli_detected === cfg.agy_cli_detected
          ? prev
          : cfg
      );
      setAuthed(true);
    } catch (err: any) {
      if (err.message === "UNAUTHORIZED") {
        try {
          const st = await apiFetch<{ initialized: boolean; authenticated: boolean }>("/api/auth/status");
          setInitialized(st.initialized);
        } catch {
          // ignore status sync errors
        }
        setAuthed(false);
      }
    }
  }, []);

  const checkAuthAndLoad = useCallback(async () => {
    try {
      const st = await apiFetch<{ initialized: boolean; authenticated: boolean }>("/api/auth/status");
      setInitialized(st.initialized);
      if (!st.initialized || !st.authenticated) {
        setAuthed(false);
        return;
      }
      await loadAll();
    } catch {
      setAuthed(false);
    }
  }, [loadAll]);

  useEffect(() => {
    checkAuthAndLoad();
  }, [checkAuthAndLoad]);

  // Periodic polling + WebSocket live stream
  useEffect(() => {
    if (!authed) return;
    const timer = setInterval(loadAll, 10000);
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    const ws = new WebSocket(`${proto}//${location.host}/ws/stream`);
    ws.onmessage = (evt) => {
      try {
        const msg = JSON.parse(evt.data);
        if (msg.type === "decision_log") {
          setLogs((prev) => [msg.data, ...prev].slice(0, 100));
          loadAll();
        } else if (msg.type === "engine_state" || msg.type === "alert" || msg.type === "capital_transfer") {
          if (msg.type === "alert" && msg.data?.message) showToast(msg.data.message);
          loadAll();
        }
      } catch {
        // ignore
      }
    };
    return () => {
      clearInterval(timer);
      ws.close();
    };
  }, [authed, loadAll, showToast]);

  const handleAction = async (path: string, body?: any, okMsg?: string) => {
    try {
      await apiFetch(path, {
        method: "POST",
        body: body ? JSON.stringify(body) : undefined,
      });
      if (okMsg) showToast(okMsg);
      await loadAll();
    } catch (err: any) {
      showToast(`操作失败: ${err.message}`);
    }
  };

  const handleLogout = async () => {
    await apiFetch("/api/auth/logout", { method: "POST" });
    setAuthed(false);
  };

  if (authed === null) {
    return <div className="login-shell text-dim">正在连接 trade-agent 后台...</div>;
  }
  if (!authed) {
    return (
      <LoginPage
        initialized={initialized}
        onSuccess={() => {
          setInitialized(true);
          loadAll();
        }}
      />
    );
  }

  return (
    <div className="app-shell">
      <header className="topbar">
        <div className="brand">
          <ShieldCheck size={20} color="#3b82f6" />
          <span>trade-agent</span>
        </div>
        <nav className="nav-tabs">
          <button className={`nav-tab ${tab === "overview" ? "active" : ""}`} onClick={() => setTab("overview")}>
            <Activity size={14} /> 总览控制台
          </button>
          <button className={`nav-tab ${tab === "positions" ? "active" : ""}`} onClick={() => setTab("positions")}>
            <Layers size={14} /> 持仓与剧本
          </button>
          <button className={`nav-tab ${tab === "logs" ? "active" : ""}`} onClick={() => setTab("logs")}>
            <Bot size={14} /> AI 思考流
          </button>
          <button className={`nav-tab ${tab === "history" ? "active" : ""}`} onClick={() => setTab("history")}>
            <History size={14} /> 战绩与复盘
          </button>
          <button className={`nav-tab ${tab === "settings" ? "active" : ""}`} onClick={() => setTab("settings")}>
            <Settings size={14} /> 系统配置
          </button>
        </nav>
        <button className="btn" onClick={handleLogout}>
          <LogOut size={13} /> 退出
        </button>
      </header>

      <main className="content">
        {tab === "overview" && summary && (
          <OverviewTab
            summary={summary}
            points={points}
            transfers={chartTransfers}
            onAction={handleAction}
            onRefresh={loadAll}
            onToast={showToast}
          />
        )}
        {tab === "positions" && (
          <PositionsTab positions={positions} orders={orders} alerts={alerts} />
        )}
        {tab === "logs" && <LogsTab logs={logs} />}
        {tab === "history" && (
          <HistoryTab history={history} reflections={reflections} transfers={transfers} />
        )}
        {tab === "settings" && config && (
          <SettingsTab config={config} onSaved={loadAll} onToast={showToast} />
        )}
      </main>

      {toast && <div className="toast">{toast}</div>}
    </div>
  );
}
