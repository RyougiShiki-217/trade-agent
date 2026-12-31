import React, { useCallback, useEffect, useRef, useState } from "react";
import { Activity, Bot, History, Layers, LogOut, Settings, ShieldCheck } from "lucide-react";
import {
  apiFetch,
  type ActivePosition,
  type CapitalTransferItem,
  type DashboardSummary,
  type DecisionLogPage,
  type EquityPoint,
  type EquityTransferMarker,
  type NewsBufferSnapshot,
} from "./api";
import { LoginPage } from "./pages/LoginPage";
import { OverviewTab } from "./pages/OverviewTab";
import { PositionsTab } from "./pages/PositionsTab";
import { LogsTab } from "./pages/LogsTab";
import { HistoryTab } from "./pages/HistoryTab";
import { SettingsTab } from "./pages/SettingsTab";

type TabKey = "overview" | "positions" | "logs" | "history" | "settings";

const LOGS_PAGE_SIZE = 10;

const EMPTY_LOG_PAGE = (role_group: "chief" | "helper"): DecisionLogPage => ({
  total: 0,
  page: 1,
  page_size: LOGS_PAGE_SIZE,
  total_pages: 1,
  role_group,
  items: [],
});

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
  const [chiefLogs, setChiefLogs] = useState<DecisionLogPage>(() => EMPTY_LOG_PAGE("chief"));
  const [helperLogs, setHelperLogs] = useState<DecisionLogPage>(() => EMPTY_LOG_PAGE("helper"));
  const chiefPageRef = useRef<number>(1);
  const helperPageRef = useRef<number>(1);
  const [newsBuffer, setNewsBuffer] = useState<NewsBufferSnapshot | null>(null);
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

  const fetchLogGroup = useCallback(async (group: "chief" | "helper", page: number): Promise<DecisionLogPage> => {
    const res = await apiFetch<DecisionLogPage>(
      `/api/logs/decisions?role_group=${group}&page=${page}&page_size=${LOGS_PAGE_SIZE}`
    );
    if (page > res.total_pages) {
      const clamped = Math.max(1, res.total_pages);
      if (group === "chief") chiefPageRef.current = clamped;
      else helperPageRef.current = clamped;
      return apiFetch<DecisionLogPage>(
        `/api/logs/decisions?role_group=${group}&page=${clamped}&page_size=${LOGS_PAGE_SIZE}`
      );
    }
    return res;
  }, []);

  const loadLogsPage = useCallback(
    async (group: "chief" | "helper", page: number) => {
      const safePage = Math.max(1, page);
      if (group === "chief") chiefPageRef.current = safePage;
      else helperPageRef.current = safePage;
      try {
        const res = await fetchLogGroup(group, safePage);
        if (group === "chief") setChiefLogs(res);
        else setHelperLogs(res);
      } catch (err: any) {
        if (err.message === "UNAUTHORIZED") {
          setAuthed(false);
        } else {
          showToast(`加载日志失败: ${err.message}`);
        }
      }
    },
    [fetchLogGroup, showToast]
  );

  const loadAll = useCallback(async () => {
    try {
      const [sum, eq, pos, ord, al, lgChief, lgHelper, hi, rf, cfg, tr, nb] = await Promise.all([
        apiFetch<DashboardSummary>("/api/dashboard/summary"),
        apiFetch<{ points: EquityPoint[]; transfers?: EquityTransferMarker[] }>("/api/equity/history?range=30d"),
        apiFetch<{ items: ActivePosition[] }>("/api/positions/active"),
        apiFetch<{ items: any[] }>("/api/orders/pending"),
        apiFetch<{ items: any[] }>("/api/alerts"),
        fetchLogGroup("chief", chiefPageRef.current),
        fetchLogGroup("helper", helperPageRef.current),
        apiFetch<{ stats: any; items: any[]; total: number }>("/api/positions/history?page=1&page_size=50"),
        apiFetch<{ items: any[] }>("/api/reflections"),
        apiFetch<any>("/api/config"),
        apiFetch<{ items: CapitalTransferItem[] }>("/api/capital/transfers?page=1&page_size=50"),
        apiFetch<NewsBufferSnapshot>("/api/news/buffer"),
      ]);
      setSummary(sum);
      setPoints(eq.points);
      setChartTransfers(eq.transfers || []);
      setTransfers(tr.items || []);
      setPositions(pos.items);
      setOrders(ord.items);
      setAlerts(al.items);
      setChiefLogs(lgChief);
      setHelperLogs(lgHelper);
      setNewsBuffer(nb);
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

  // Periodic polling + WebSocket live stream with auto-reconnect
  useEffect(() => {
    if (!authed) return;
    const timer = setInterval(loadAll, 10000);
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    let disposed = false;
    let ws: WebSocket | null = null;
    let reconnectTimer: ReturnType<typeof setTimeout> | null = null;

    const connectWs = () => {
      if (disposed) return;
      ws = new WebSocket(`${proto}//${location.host}/ws/stream`);
      ws.onmessage = (evt) => {
        try {
          const msg = JSON.parse(evt.data);
          if (msg.type === "decision_log") {
            const incoming = msg.data;
            const isChief = incoming?.role === "CHIEF_TRADER";
            if (isChief && chiefPageRef.current === 1) {
              setChiefLogs((prev) => {
                if (prev.items.some((it) => it.id === incoming.id)) return prev;
                const nextItems = [incoming, ...prev.items].slice(0, LOGS_PAGE_SIZE);
                const nextTotal = prev.total + 1;
                return {
                  ...prev,
                  total: nextTotal,
                  total_pages: Math.max(1, Math.ceil(nextTotal / LOGS_PAGE_SIZE)),
                  items: nextItems,
                };
              });
            } else if (!isChief && helperPageRef.current === 1) {
              setHelperLogs((prev) => {
                if (prev.items.some((it) => it.id === incoming.id)) return prev;
                const nextItems = [incoming, ...prev.items].slice(0, LOGS_PAGE_SIZE);
                const nextTotal = prev.total + 1;
                return {
                  ...prev,
                  total: nextTotal,
                  total_pages: Math.max(1, Math.ceil(nextTotal / LOGS_PAGE_SIZE)),
                  items: nextItems,
                };
              });
            }
            loadAll();
          } else if (msg.type === "news_buffer" && msg.data) {
            setNewsBuffer(msg.data);
          } else if (msg.type === "engine_state" || msg.type === "alert" || msg.type === "capital_transfer") {
            if (msg.type === "alert" && msg.data?.message) showToast(msg.data.message);
            loadAll();
          }
        } catch {
          // ignore
        }
      };
      ws.onclose = () => {
        if (!disposed) {
          reconnectTimer = setTimeout(connectWs, 3000);
        }
      };
    };

    connectWs();
    return () => {
      disposed = true;
      clearInterval(timer);
      if (reconnectTimer) clearTimeout(reconnectTimer);
      if (ws) ws.close();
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
            newsBuffer={newsBuffer}
            onAction={handleAction}
            onRefresh={loadAll}
            onToast={showToast}
          />
        )}
        {tab === "positions" && (
          <PositionsTab positions={positions} orders={orders} alerts={alerts} />
        )}
        {tab === "logs" && (
          <LogsTab
            chiefLogs={chiefLogs}
            helperLogs={helperLogs}
            onChiefPageChange={(p) => loadLogsPage("chief", p)}
            onHelperPageChange={(p) => loadLogsPage("helper", p)}
            newsBuffer={newsBuffer}
          />
        )}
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
