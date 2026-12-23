export interface DashboardSummary {
  engine_state: string;
  execution_mode: "PAPER" | "LIVE";
  binance_env?: "MAINNET" | "DEMO";
  capital_mode: "COMPOUND" | "SIMPLE";
  ws_connected: boolean;
  offline_mode: boolean;
  is_thinking: boolean;
  cooldown_until: string | null;
  principal_usdt: number;
  equity_total_usdt: number;
  active_equity_usdt: number;
  locked_profit_usdt: number;
  sizing_base_usdt: number;
  realized_pnl_usdt: number;
  unrealized_pnl_usdt: number;
  total_return_pct: number;
  used_margin_usdt: number;
  available_balance_usdt: number;
  open_risk_usdt: number;
  max_portfolio_risk_usdt: number;
  hwm_usdt: number;
  daily_drawdown_pct: number;
  total_drawdown_pct: number;
  total_fees_usdt: number;
  total_funding_usdt: number;
  open_position_count: number;
  pending_order_count: number;
  token_cost: {
    total_cost_usd: number;
    total_tokens: number;
    today_cost_usd: number;
    today_tokens: number;
    total_calls: number;
  };
  macro_hazard: {
    hazard_level: string;
    summary: string;
    next_high_impact_event: string | null;
    minutes_to_event: number | null;
    fear_greed_index: number | null;
    fear_greed_label: string | null;
  };
  mark_prices: Record<string, number>;
}

export interface EquityPoint {
  timestamp: string;
  principal: number;
  equity: number;
  locked_profit: number;
  hwm: number;
  drawdown_pct: number;
  open_risk: number;
}

export interface ActivePosition {
  id: string;
  symbol: string;
  side: "LONG" | "SHORT";
  leverage: number;
  qty_open: number;
  qty_remaining: number;
  avg_entry_price: number;
  mark_price: number;
  initial_stop_loss: number;
  current_stop_loss: number;
  liquidation_price: number;
  margin_used_usdt: number;
  initial_risk_usdt: number;
  open_risk_usdt: number;
  realized_pnl_usdt: number;
  unrealized_pnl_usdt: number;
  fees_paid_usdt: number;
  funding_paid_usdt: number;
  opened_at: string;
  thesis: {
    market_regime: string;
    htf_bias: string;
    entry_logic: string;
    invalidation_price: number;
    expected_horizon: string;
    confidence: number;
    latest_management_note: string | null;
    tp_stages: { price: number; close_pct: number; filled: boolean }[];
  } | null;
  protection_orders: {
    id: string;
    purpose: string;
    type: string;
    side: string;
    stop_price: number | null;
    qty: number;
    status: string;
  }[];
}

export interface DecisionLog {
  id: number;
  role: string;
  trigger_type: string;
  trigger_summary: string;
  model_name: string;
  market_assessment: string | null;
  inner_monologue: string | null;
  risk_audit: {
    action: string;
    symbol: string | null;
    verdict: "APPROVED" | "CLAMPED" | "REJECTED";
    reasons: string[];
    approved_qty?: number | null;
    approved_leverage?: number | null;
  }[];
  execution_results: {
    action: string;
    symbol?: string | null;
    ok: boolean;
    detail?: string;
  }[];
  prompt_tokens: number;
  completion_tokens: number;
  cost_usd: number;
  latency_ms: number;
  status: string;
  created_at: string;
}

export async function apiFetch<T = any>(path: string, opts: RequestInit = {}): Promise<T> {
  const headers: Record<string, string> = {
    "Content-Type": "application/json",
    ...(opts.headers as Record<string, string> | undefined),
  };
  const resp = await fetch(path, {
    credentials: "include",
    ...opts,
    headers,
  });
  if (resp.status === 401) {
    throw new Error("UNAUTHORIZED");
  }
  if (!resp.ok) {
    let msg = `HTTP ${resp.status}`;
    try {
      const data = await resp.json();
      msg = data.detail || msg;
    } catch {
      // ignore
    }
    throw new Error(msg);
  }
  return resp.json();
}
