import React, { useEffect, useRef, useState } from "react";
import { AlertTriangle, RefreshCcw, Save } from "lucide-react";
import { apiFetch } from "../api";

const DEFAULT_AGY_MODELS: { id: string; label: string }[] = [
  { id: "gemini-4-neon-high", label: "Gemini Neon (High)" },
  { id: "gemini-4-neon-xhigh", label: "Gemini Neon (XHigh)" },
  { id: "gemini-4-neon-medium", label: "Gemini Neon (Medium)" },
  { id: "gemini-4-neon-low", label: "Gemini Neon (Low)" },
  { id: "gemini-4-carbon-high", label: "Gemini Carbon (High)" },
  { id: "gemini-4-carbon-medium", label: "Gemini Carbon (Medium)" },
  { id: "gemini-4-carbon-low", label: "Gemini Carbon (Low)" },
  { id: "gemini-helium-high", label: "Gemini Helium (High)" },
  { id: "gemini-helium-xhigh", label: "Gemini Helium (XHigh)" },
  { id: "gemini-helium-medium", label: "Gemini Helium (Medium)" },
  { id: "gemini-helium-low", label: "Gemini Helium (Low)" },
  { id: "gemini-4-hydrogen-high", label: "Gemini Hydrogen (High)" },
  { id: "gemini-4-hydrogen-xhigh", label: "Gemini Hydrogen (XHigh)" },
  { id: "gemini-4-hydrogen-medium", label: "Gemini Hydrogen (Medium)" },
  { id: "gemini-4-hydrogen-low", label: "Gemini Hydrogen (Low)" },
  { id: "gemini-pro-orchestrator-neon", label: "Orchestrator (Neon)" },
  { id: "gemini-pro-orchestrator", label: "Orchestrator (Carbon)" },
  { id: "claude-opus-5-5-high", label: "Claude Opus 5.5 (High)" },
  { id: "claude-opus-5-5-medium", label: "Claude Opus 5.5 (Medium)" },
  { id: "claude-opus-5-5-low", label: "Claude Opus 5.5 (Low)" },
  { id: "claude-sonnet-5-5-high", label: "Claude Sonnet 5.5 (High)" },
  { id: "claude-sonnet-5-5-medium", label: "Claude Sonnet 5.5 (Medium)" },
  { id: "claude-sonnet-5-5-low", label: "Claude Sonnet 5.5 (Low)" },
];

type StrategyStyleId = "CONSERVATIVE" | "BALANCED" | "AGGRESSIVE" | "CUSTOM";

const STYLE_PRESET_META: {
  id: StrategyStyleId;
  label: string;
  desc: string;
}[] = [
  {
    id: "CONSERVATIVE",
    label: "保守 CONSERVATIVE",
    desc: "严控回撤优先：单利锁利、4H+1H 严格共振、宏观异常观望，单笔风险 1.0% / 最高 6x / R:R ≥ 2.0 / 最多 1 仓。",
  },
  {
    id: "BALANCED",
    label: "平衡 BALANCED",
    desc: "机构波段默认档：自动复利、顺大势找回踩共振，单笔风险 2.0% / 最高 15x / R:R ≥ 1.5 / 最多 2 仓。",
  },
  {
    id: "AGGRESSIVE",
    label: "进取 AGGRESSIVE",
    desc: "主动捕捉高胜率机会：趋势延续 + 区间极值/突破 + 积极挂限价单，单笔风险 3.0% / 最高 20x / R:R ≥ 1.2 / 最多 3 仓。",
  },
  {
    id: "CUSTOM",
    label: "自定义 CUSTOM",
    desc: "自由组合收益模式、全部硬风控参数与可选 AI 策略补充指令；手动修改下方参数也会自动切换为自定义。",
  },
];

export function SettingsTab({
  config,
  onSaved,
  onToast,
}: {
  config: any;
  onSaved: () => Promise<void>;
  onToast: (msg: string) => void;
}) {
  const [principal, setPrincipal] = useState(String(config.initial_principal_usdt));
  const [capitalMode, setCapitalMode] = useState(config.capital_mode);
  const [strategyStyle, setStrategyStyle] = useState<StrategyStyleId>(
    config.strategy_style || "BALANCED"
  );
  const [customStrategyPrompt, setCustomStrategyPrompt] = useState<string>(
    config.custom_strategy_prompt || ""
  );
  const [whitelist, setWhitelist] = useState((config.whitelist_symbols || []).join(", "));
  const [risk, setRisk] = useState<any>({ ...config.risk_params });
  const [chief, setChief] = useState<any>({ ...config.llm_config.chief, api_key: "" });
  const [helper, setHelper] = useState<any>({ ...config.llm_config.helper, api_key: "" });
  const [bnKey, setBnKey] = useState("");
  const [bnSecret, setBnSecret] = useState("");
  const [binanceEnv, setBinanceEnv] = useState<string>(config.binance_env === "DEMO" ? "DEMO" : "MAINNET");
  const [proxyUrl, setProxyUrl] = useState<string>(
    config.proxy_has_auth ? "" : config.proxy_url_masked || ""
  );
  const [clearProxy, setClearProxy] = useState(false);
  const [testingBinance, setTestingBinance] = useState(false);
  const [newPwd, setNewPwd] = useState("");
  const [saving, setSaving] = useState(false);
  const [resetScope, setResetScope] = useState<"LIVE_LEDGER" | "ALL_LEDGERS" | "FACTORY_RESET" | null>(null);
  const [resetConfirm, setResetConfirm] = useState("");
  const [resetPrincipal, setResetPrincipal] = useState("");
  const [allowOpenLive, setAllowOpenLive] = useState(false);
  const [resettingDb, setResettingDb] = useState(false);
  const [dirty, setDirty] = useState(false);
  const syncedUpdatedAtRef = useRef<string>(config.updated_at);
  const [testingRole, setTestingRole] = useState<"chief" | "helper" | null>(null);
  const [probingAgy, setProbingAgy] = useState(false);
  const [customAgyModel, setCustomAgyModel] = useState<{ chief: boolean; helper: boolean }>({
    chief: false,
    helper: false,
  });
  const [agyStatus, setAgyStatus] = useState<{
    detected: boolean;
    path: string | null;
    models: { id: string; label: string }[];
  }>({
    detected: Boolean(config.agy_cli_detected),
    path: config.agy_cli_path || null,
    models: [],
  });

  const agyModelList = agyStatus.models.length > 0 ? agyStatus.models : DEFAULT_AGY_MODELS;

  const refreshAgyStatus = async (customPath?: string, forceRefresh = false) => {
    setProbingAgy(true);
    try {
      const candidate =
        customPath !== undefined
          ? customPath
          : chief.provider === "agy_cli" && chief.base_url && chief.base_url !== "agy"
            ? chief.base_url
            : "";
      const params = new URLSearchParams();
      if (candidate) params.set("path", candidate);
      if (forceRefresh) params.set("refresh", "1");
      const qs = params.toString() ? `?${params.toString()}` : "";
      const res = await apiFetch(`/api/config/agy-status${qs}`);
      setAgyStatus(res);
    } catch {
      // ignore probe errors silently on mount
    } finally {
      setProbingAgy(false);
    }
  };

  useEffect(() => {
    refreshAgyStatus("");
  }, []);

  const onProviderChange = (role: "chief" | "helper", newProvider: string) => {
    setDirty(true);
    const cur = role === "chief" ? chief : helper;
    const setter = role === "chief" ? setChief : setHelper;
    if (newProvider === "agy_cli") {
      setCustomAgyModel((prev) => ({ ...prev, [role]: false }));
      const preferred = role === "chief" ? "gemini-4-carbon-high" : "gemini-4-hydrogen-low";
      const defaultModel = agyModelList.some((m) => m.id === preferred) ? preferred : "default";
      const modelLow = (cur.model || "").trim().toLowerCase();
      const replaceModel =
        !modelLow ||
        modelLow === "gpt-4o" ||
        modelLow === "gpt-4o-mini" ||
        modelLow === "gemini-4-carbon" ||
        modelLow === "gemini-4-hydrogen" ||
        modelLow.startsWith("claude-3") ||
        modelLow.startsWith("gemini-1.") ||
        modelLow.startsWith("gemini-2.");
      setter({
        ...cur,
        provider: newProvider,
        model: replaceModel ? defaultModel : cur.model,
        base_url: agyStatus.path || "agy",
      });
    } else if (newProvider === "openai" && (cur.base_url === "agy" || cur.base_url.endsWith("/agy"))) {
      setter({ ...cur, provider: newProvider, base_url: "https://api.openai.com/v1" });
    } else if (newProvider === "anthropic" && (cur.base_url === "agy" || cur.base_url.endsWith("/agy"))) {
      setter({ ...cur, provider: newProvider, base_url: "https://api.anthropic.com" });
    } else if (newProvider === "gemini" && (cur.base_url === "agy" || cur.base_url.endsWith("/agy"))) {
      setter({ ...cur, provider: newProvider, base_url: "https://generativelanguage.googleapis.com" });
    } else {
      setter({ ...cur, provider: newProvider });
    }
  };

  const testLLM = async (role: "chief" | "helper") => {
    const slot = role === "chief" ? chief : helper;
    setTestingRole(role);
    try {
      const res = await apiFetch("/api/config/test-llm", {
        method: "POST",
        body: JSON.stringify({
          role,
          provider: slot.provider,
          model: slot.model,
          base_url: slot.base_url,
          ...(slot.api_key ? { api_key: slot.api_key } : {}),
        }),
      });
      if (res.ok) {
        onToast(`${role === "chief" ? "主操盘手" : "辅助脑"} 连通成功 (${res.model} · ${res.latency_ms}ms)`);
      } else {
        onToast(`连通失败: ${res.error || res.status}`);
      }
    } catch (err: any) {
      onToast(`连通测试异常: ${err.message}`);
    } finally {
      setTestingRole(null);
    }
  };

  useEffect(() => {
    if (config.updated_at === syncedUpdatedAtRef.current) {
      return;
    }
    syncedUpdatedAtRef.current = config.updated_at;
    setPrincipal(String(config.initial_principal_usdt));
    setCapitalMode(config.capital_mode);
    setStrategyStyle(config.strategy_style || "BALANCED");
    setCustomStrategyPrompt(config.custom_strategy_prompt || "");
    setWhitelist((config.whitelist_symbols || []).join(", "));
    setRisk({ ...config.risk_params });
    setChief({ ...config.llm_config.chief, api_key: "" });
    setHelper({ ...config.llm_config.helper, api_key: "" });
    setBinanceEnv(config.binance_env === "DEMO" ? "DEMO" : "MAINNET");
    setProxyUrl(config.proxy_has_auth ? "" : config.proxy_url_masked || "");
    setClearProxy(false);
    setDirty(false);
  }, [config.updated_at]);

  const saveAll = async () => {
    setSaving(true);
    try {
      await apiFetch("/api/config", {
        method: "PUT",
        body: JSON.stringify({
          capital_mode: capitalMode,
          strategy_style: strategyStyle,
          custom_strategy_prompt: customStrategyPrompt,
          ...(config.execution_mode === "PAPER" && !config.has_ledger_activity
            ? { initial_principal_usdt: Number(principal) }
            : {}),
          whitelist_symbols: whitelist.split(",").map((s: string) => s.trim().toUpperCase()).filter(Boolean),
          risk_params: risk,
          chief_llm: {
            provider: chief.provider,
            model: chief.provider === "agy_cli" ? (chief.model || "").trim() || "default" : chief.model,
            base_url: chief.base_url,
            ...(chief.api_key ? { api_key: chief.api_key } : {}),
          },
          helper_llm: {
            provider: helper.provider,
            model: helper.provider === "agy_cli" ? (helper.model || "").trim() || "default" : helper.model,
            base_url: helper.base_url,
            ...(helper.api_key ? { api_key: helper.api_key } : {}),
          },
          ...(bnKey ? { binance_api_key: bnKey } : {}),
          ...(bnSecret ? { binance_api_secret: bnSecret } : {}),
          binance_env: binanceEnv,
          proxy_url: proxyUrl,
          clear_proxy: clearProxy,
          ...(newPwd ? { new_admin_password: newPwd } : {}),
        }),
      });
      setBnKey("");
      setBnSecret("");
      setClearProxy(false);
      setNewPwd("");
      setDirty(false);
      onToast("配置已加密保存并热生效");
      await onSaved();
    } catch (err: any) {
      onToast(`保存失败: ${err.message}`);
    } finally {
      setSaving(false);
    }
  };

  const testBinance = async () => {
    setTestingBinance(true);
    try {
      const res = await apiFetch("/api/config/test-binance", {
        method: "POST",
        body: JSON.stringify({
          binance_env: binanceEnv,
          proxy_url: proxyUrl,
          clear_proxy: clearProxy,
          ...(bnKey ? { binance_api_key: bnKey } : {}),
          ...(bnSecret ? { binance_api_secret: bnSecret } : {}),
        }),
      });
      if (res.ok) {
        const proxyTag = res.using_proxy ? `走代理 ${res.proxy_masked || ""}`.trim() : "直连";
        const balTag = res.auth_tested ? ` · 可用 ${res.usdt_available} USDT` : " · 未填Key仅测行情";
        onToast(
          `币安 ${res.env} 连通成功 (${proxyTag} · ${res.latency_ms}ms · BTC=${res.btc_price ?? "-"}${balTag})`
        );
      } else {
        onToast(`币安连通失败 (${res.env}): ${res.error || "未知错误"}`);
      }
    } catch (err: any) {
      onToast(`币安连通测试异常: ${err.message}`);
    } finally {
      setTestingBinance(false);
    }
  };

  const switchMode = async (mode: "PAPER" | "LIVE") => {
    try {
      await apiFetch("/api/config/switch-mode", {
        method: "POST",
        body: JSON.stringify({ mode }),
      });
      onToast(`已切换至 ${mode} 模式（需重新点击启动）`);
      await onSaved();
    } catch (err: any) {
      onToast(`切换失败: ${err.message}`);
    }
  };

  const resetPaper = async () => {
    try {
      await apiFetch("/api/paper/reset", {
        method: "POST",
        body: JSON.stringify({ principal_usdt: Number(principal) }),
      });
      onToast("模拟盘账本已重置");
      await onSaved();
    } catch (err: any) {
      onToast(`重置失败: ${err.message}`);
    }
  };

  const openResetModal = (scope: "LIVE_LEDGER" | "ALL_LEDGERS" | "FACTORY_RESET") => {
    setResetScope(scope);
    setResetConfirm("");
    setResetPrincipal("");
    setAllowOpenLive(false);
  };

  const executeDatabaseReset = async () => {
    if (!resetScope || resetConfirm !== "RESET") return;
    setResettingDb(true);
    try {
      const payload: Record<string, any> = {
        scope: resetScope,
        confirm: "RESET",
        allow_open_live_positions: allowOpenLive,
      };
      if (resetScope !== "FACTORY_RESET" && resetPrincipal.trim()) {
        const parsed = Number(resetPrincipal);
        if (!Number.isFinite(parsed) || parsed <= 0) {
          onToast("重置后的初始本金必须大于 0");
          setResettingDb(false);
          return;
        }
        payload.principal_usdt = parsed;
      }
      const res = await apiFetch<{ ok: boolean; requires_setup?: boolean }>("/api/database/reset", {
        method: "POST",
        body: JSON.stringify(payload),
      });
      setResetScope(null);
      setResetConfirm("");
      if (res.requires_setup) {
        onToast("已恢复出厂设置，请重新初始化管理员密码");
      } else if (resetScope === "LIVE_LEDGER") {
        onToast("已清空实盘（LIVE）账本并保持系统配置不变");
      } else {
        onToast("已清空全部交易账本并保持系统配置不变");
      }
      await onSaved();
    } catch (err: any) {
      onToast(`数据库重置失败: ${err.message}`);
    } finally {
      setResettingDb(false);
    }
  };

  const applyStrategyPreset = (styleId: StrategyStyleId) => {
    setStrategyStyle(styleId);
    setDirty(true);
    if (styleId === "CUSTOM") {
      onToast("已切换为「自定义 CUSTOM」模式，请按需调整下方参数及可选 AI 策略补充指令后保存");
      return;
    }
    const preset = config.strategy_presets?.[styleId];
    if (preset) {
      if (preset.capital_mode) {
        setCapitalMode(preset.capital_mode);
      }
      if (preset.risk_params) {
        setRisk((prev: any) => ({ ...prev, ...preset.risk_params }));
      }
    }
    const meta = STYLE_PRESET_META.find((m) => m.id === styleId);
    onToast(`已套用「${meta?.label || styleId}」预设参数，可继续微调后点击保存`);
  };

  const renderModelField = (role: "chief" | "helper") => {
    const slot = role === "chief" ? chief : helper;
    const setter = role === "chief" ? setChief : setHelper;
    if (slot.provider !== "agy_cli") {
      return (
        <div className="field">
          <label>Model</label>
          <input
            value={slot.model}
            onChange={(e) => {
              setter({ ...slot, model: e.target.value });
              setDirty(true);
            }}
          />
        </div>
      );
    }

    if (customAgyModel[role]) {
      return (
        <div className="field">
          <label style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
            <span>Model（自定义输入）</span>
            <button
              type="button"
              style={{
                background: "none",
                border: "none",
                padding: 0,
                color: "var(--accent, #58a6ff)",
                cursor: "pointer",
                fontSize: 12,
              }}
              onClick={() => {
                setCustomAgyModel((prev) => ({ ...prev, [role]: false }));
                if (!(slot.model || "").trim()) {
                  setter({ ...slot, model: "default" });
                  setDirty(true);
                }
              }}
            >
              返回下拉列表
            </button>
          </label>
          <input
            value={slot.model}
            onChange={(e) => {
              setter({ ...slot, model: e.target.value });
              setDirty(true);
            }}
            placeholder="输入模型 ID，或填 default 跟随默认"
          />
        </div>
      );
    }

    const currentVal = (slot.model || "").trim() || "default";
    const inList = currentVal === "default" || agyModelList.some((m) => m.id === currentVal);
    return (
      <div className="field">
        <label>
          {agyStatus.models.length > 0
            ? `Model（已从本机 agy models 同步 ${agyStatus.models.length} 个模型）`
            : "Model（自动读取本机 agy models）"}
        </label>
        <select
          value={currentVal}
          onChange={(e) => {
            if (e.target.value === "__custom__") {
              setCustomAgyModel((prev) => ({ ...prev, [role]: true }));
              return;
            }
            setter({ ...slot, model: e.target.value });
            setDirty(true);
          }}
        >
          <option value="default">跟随本机 agy 默认模型 (default · 免选自动)</option>
          {!inList && (
            <option value={currentVal}>{currentVal} (当前已存)</option>
          )}
          {agyModelList.map((m) => (
            <option key={m.id} value={m.id}>
              {m.label} ({m.id})
            </option>
          ))}
          <option value="__custom__">自定义输入其他模型 ID...</option>
        </select>
      </div>
    );
  };

  return (
    <div>
      <div className="card">
        <div className="card-title">
          <span>运行模式与本金配额</span>
          <div className="btn-group">
            <button
              className={`btn ${config.execution_mode === "PAPER" ? "btn-primary" : ""}`}
              onClick={() => switchMode("PAPER")}
            >
              模拟盘 PAPER
            </button>
            <button
              className={`btn ${config.execution_mode === "LIVE" ? "btn-danger-solid" : ""}`}
              onClick={() => switchMode("LIVE")}
            >
              {binanceEnv === "DEMO"
                ? "币安模拟交易 LIVE (Demo)"
                : "实盘 LIVE (主网)"}
            </button>
            <button className="btn" onClick={resetPaper}>
              <RefreshCcw size={13} /> 重置模拟盘
            </button>
          </div>
        </div>
        <div className="form-grid">
          <div className="field">
            <label>
              {config.execution_mode === "LIVE"
                ? "账户本金 (USDT · 币安自动同步)"
                : "模拟盘初始本金 (USDT)"}
            </label>
            <input
              type="number"
              value={principal}
              disabled={config.execution_mode === "LIVE" || Boolean(config.has_ledger_activity)}
              onChange={(e) => { setPrincipal(e.target.value); setDirty(true); }}
            />
            {config.execution_mode === "LIVE" ? (
              <div className="text-dim" style={{ fontSize: 11, marginTop: 4 }}>
                实盘模式直接以币安 U 本位合约账户全部 USDT 为准，自动识别划转入出金（推荐使用独立子账户）
              </div>
            ) : (
              config.has_ledger_activity && (
                <div className="text-dim" style={{ fontSize: 11, marginTop: 4 }}>
                  模拟盘已有交易记录，如需调整本金请点击上方「重置模拟盘」
                </div>
              )
            )}
          </div>
          <div className="field">
            <label>收益管理模式</label>
            <select
              value={capitalMode}
              onChange={(e) => {
                setCapitalMode(e.target.value);
                if (strategyStyle !== "CUSTOM") setStrategyStyle("CUSTOM");
                setDirty(true);
              }}
            >
              <option value="COMPOUND">自动复利 (COMPOUND)</option>
              <option value="SIMPLE">单利锁利 (SIMPLE)</option>
            </select>
          </div>
          <div className="field">
            <label>主流币白名单（逗号分隔）</label>
            <input value={whitelist} onChange={(e) => { setWhitelist(e.target.value); setDirty(true); }} />
          </div>
        </div>
      </div>

      <div className="card">
        <div className="card-title">
          <span>策略风格预设（AI 操盘风格 + 推荐风控参数）</span>
          <div className="btn-group">
            {STYLE_PRESET_META.map((item) => (
              <button
                key={item.id}
                type="button"
                className={`btn ${strategyStyle === item.id ? "btn-primary" : ""}`}
                onClick={() => applyStrategyPreset(item.id)}
              >
                {item.label}
              </button>
            ))}
          </div>
        </div>
        <div className="text-dim" style={{ fontSize: 12, lineHeight: 1.5, marginBottom: 12 }}>
          {STYLE_PRESET_META.find((m) => m.id === strategyStyle)?.desc}
          {" "}（切换档位会自动填充下方收益模式与风控建议值，仍可手动微调；点击底部「保存全部配置」后生效）
        </div>
        <div className="card-title" style={{ marginTop: 4 }}>确定性硬风控参数（AI 不可绕过）</div>
        <div className="form-grid">
          {[
            ["max_leverage", "最高杠杆上限 (x)"],
            ["single_risk_pct", "单笔最大亏损 (%)"],
            ["portfolio_risk_pct", "组合总风险敞口 (%)"],
            ["max_concurrent_positions", "最大并发持仓币种"],
            ["min_sl_pct", "最小止损距离 (%)"],
            ["max_symbol_margin_pct", "单币保证金上限 (%)"],
            ["max_total_margin_pct", "总保证金上限 (%)"],
            ["daily_dd_pct", "单日亏损冷却阈值 (%)"],
            ["cooldown_hours", "单日冷却时长 (h)"],
            ["max_dd_pct", "总高点熔断阈值 (%)"],
            ["min_rr_ratio", "最低预期盈亏比"],
            ["slippage_bps", "模拟盘滑点 (bps)"],
          ].map(([k, label]) => (
            <div key={k} className="field">
              <label>{label}</label>
              <input
                type="number"
                step="any"
                value={risk[k]}
                onChange={(e) => {
                  setRisk({ ...risk, [k]: Number(e.target.value) });
                  if (k !== "slippage_bps" && strategyStyle !== "CUSTOM") {
                    setStrategyStyle("CUSTOM");
                  }
                  setDirty(true);
                }}
              />
            </div>
          ))}
        </div>
        {strategyStyle === "CUSTOM" && (
          <div className="field" style={{ marginTop: 12 }}>
            <label>自定义 AI 策略补充指令（可选，最多 2000 字，仅在 CUSTOM 模式下生效）</label>
            <textarea
              rows={4}
              maxLength={2000}
              value={customStrategyPrompt}
              onChange={(e) => {
                setCustomStrategyPrompt(e.target.value);
                setDirty(true);
              }}
              placeholder="例如：Prefer 4H pullback entries near VAL/POC; avoid trading right before FOMC; move stop-loss to breakeven at +1.0R.（推荐使用英文；无法绕过确定性硬风控规则）"
              style={{
                width: "100%",
                background: "var(--bg)",
                color: "var(--text)",
                border: "1px solid var(--border)",
                borderRadius: 8,
                padding: "8px 10px",
                fontFamily: "inherit",
                fontSize: 13,
                resize: "vertical",
              }}
            />
          </div>
        )}
      </div>

      <div className="card">
        <div className="card-title">
          <span>大模型路由配置（支持 API Key 与本地 agy 免 Key 模式）</span>
          <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
            {agyStatus.detected ? (
              <span className="badge badge-green">
                已检测到本机 agy: {agyStatus.path}
              </span>
            ) : (
              <span className="badge badge-amber">
                未检测到 agy（可在下方填写绝对路径如 /root/.local/bin/agy 后点重新检测）
              </span>
            )}
            <button
              className="btn"
              disabled={probingAgy}
              onClick={() => refreshAgyStatus(undefined, true)}
            >
              <RefreshCcw size={12} /> {probingAgy ? "检测中..." : "重新检测 agy"}
            </button>
          </div>
        </div>

        <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", margin: "6px 0 10px" }}>
          <h4 style={{ margin: 0, fontSize: 13 }}>主操盘手 (Chief Trader)</h4>
          <button
            className="btn"
            disabled={testingRole !== null}
            onClick={() => testLLM("chief")}
          >
            {testingRole === "chief" ? "测试中..." : "测试连通性"}
          </button>
        </div>
        <div className="form-grid" style={{ marginBottom: 14 }}>
          <div className="field">
            <label>Provider</label>
            <select value={chief.provider} onChange={(e) => onProviderChange("chief", e.target.value)}>
              <option value="openai">OpenAI / 兼容接口 (DeepSeek / OpenRouter)</option>
              <option value="anthropic">Anthropic Claude</option>
              <option value="gemini">Google Gemini</option>
              <option value="agy_cli">Antigravity CLI (agy 本地免 Key 模式)</option>
            </select>
          </div>
          {renderModelField("chief")}
          <div className="field">
            <label>{chief.provider === "agy_cli" ? "agy 命令路径" : "Base URL"}</label>
            <input
              value={chief.base_url}
              onChange={(e) => { setChief({ ...chief, base_url: e.target.value }); setDirty(true); }}
              placeholder={chief.provider === "agy_cli" ? "默认 agy，也可填绝对路径" : ""}
            />
          </div>
          <div className="field">
            {chief.provider === "agy_cli" ? (
              <>
                <label>认证方式</label>
                <div className="mono" style={{ padding: "8px 10px", background: "var(--bg)", border: "1px solid var(--border)", borderRadius: 8, color: "var(--text-dim)", fontSize: 12 }}>
                  本地 CLI 调用（免 API Key）
                </div>
              </>
            ) : (
              <>
                <label>API Key（已存: {chief.api_key_masked || "未配置"}）</label>
                <input type="password" value={chief.api_key} onChange={(e) => { setChief({ ...chief, api_key: e.target.value }); setDirty(true); }} placeholder="留空表示不修改" />
              </>
            )}
          </div>
        </div>

        <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", margin: "6px 0 10px" }}>
          <h4 style={{ margin: 0, fontSize: 13 }}>辅助情报与复盘脑 (Helper · 联网情报/异动急查/复盘)</h4>
          <button
            className="btn"
            disabled={testingRole !== null}
            onClick={() => testLLM("helper")}
          >
            {testingRole === "helper" ? "测试中..." : "测试连通性"}
          </button>
        </div>
        <div className="form-grid">
          <div className="field">
            <label>Provider</label>
            <select value={helper.provider} onChange={(e) => onProviderChange("helper", e.target.value)}>
              <option value="openai">OpenAI / 兼容接口</option>
              <option value="anthropic">Anthropic Claude</option>
              <option value="gemini">Google Gemini</option>
              <option value="agy_cli">Antigravity CLI (agy 本地免 Key 模式)</option>
            </select>
          </div>
          {renderModelField("helper")}
          <div className="field">
            <label>{helper.provider === "agy_cli" ? "agy 命令路径" : "Base URL"}</label>
            <input
              value={helper.base_url}
              onChange={(e) => { setHelper({ ...helper, base_url: e.target.value }); setDirty(true); }}
              placeholder={helper.provider === "agy_cli" ? "默认 agy，也可填绝对路径" : ""}
            />
          </div>
          <div className="field">
            {helper.provider === "agy_cli" ? (
              <>
                <label>认证方式</label>
                <div className="mono" style={{ padding: "8px 10px", background: "var(--bg)", border: "1px solid var(--border)", borderRadius: 8, color: "var(--text-dim)", fontSize: 12 }}>
                  本地 CLI 调用（免 API Key）
                </div>
              </>
            ) : (
              <>
                <label>API Key（已存: {helper.api_key_masked || "未配置"}）</label>
                <input type="password" value={helper.api_key} onChange={(e) => { setHelper({ ...helper, api_key: e.target.value }); setDirty(true); }} placeholder="留空表示不修改" />
              </>
            )}
          </div>
        </div>
      </div>

      <div className="card">
        <div className="card-title">
          <span>币安接口环境、API 密钥与 CCXT 代理</span>
          <button className="btn" disabled={testingBinance} onClick={testBinance}>
            {testingBinance ? "测试中..." : "测试币安连通性"}
          </button>
        </div>
        {binanceEnv === "DEMO" && (
          <div className="badge badge-blue" style={{ display: "block", marginBottom: 12, padding: "8px 10px", lineHeight: 1.5, whiteSpace: "normal" }}>
            币安统一模拟交易 (Demo Trading)：登录 <strong>https://demo.binance.com</strong> 进入「API 管理」创建专用 Demo API Key，填入下方保存后切换至「币安模拟交易 LIVE (Demo)」并点击启动，即可在币安模拟盘网页查看自动下单与止损单。
          </div>
        )}
        <div className="form-grid">
          <div className="field">
            <label>币安接口环境</label>
            <select
              value={binanceEnv}
              onChange={(e) => {
                setBinanceEnv(e.target.value);
                setDirty(true);
              }}
            >
              <option value="MAINNET">主网实盘 (fapi.binance.com)</option>
              <option value="DEMO">币安模拟交易 Demo Trading (demo-fapi.binance.com)</option>
            </select>
          </div>
          <div className="field">
            <label>Binance API Key（已存: {config.binance_api_key_masked || "未配置"}）</label>
            <input type="password" value={bnKey} onChange={(e) => { setBnKey(e.target.value); setDirty(true); }} placeholder="仅开启合约交易，禁止提现" />
          </div>
          <div className="field">
            <label>Binance API Secret</label>
            <input type="password" value={bnSecret} onChange={(e) => { setBnSecret(e.target.value); setDirty(true); }} placeholder="留空表示不修改" />
          </div>
          <div className="field">
            <label style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
              <span>CCXT 币安代理 Proxy URL（支持 HTTP / HTTPS / SOCKS5，仅用于币安接口与行情）</span>
              {config.has_proxy && (
                <button
                  type="button"
                  style={{
                    background: "none",
                    border: "none",
                    padding: 0,
                    color: clearProxy ? "#fca5a5" : "var(--accent, #58a6ff)",
                    cursor: "pointer",
                    fontSize: 12,
                  }}
                  onClick={() => {
                    const next = !clearProxy;
                    setClearProxy(next);
                    if (next) setProxyUrl("");
                    setDirty(true);
                  }}
                >
                  {clearProxy ? "取消清空" : "清空已存代理"}
                </button>
              )}
            </label>
            <input
              value={proxyUrl}
              disabled={clearProxy}
              onChange={(e) => {
                setProxyUrl(e.target.value);
                setClearProxy(false);
                setDirty(true);
              }}
              placeholder={
                clearProxy
                  ? "保存后将清空代理并恢复直连"
                  : config.proxy_has_auth
                    ? `已存认证代理 ${config.proxy_url_masked}（留空不改）`
                    : "仅币安/CCXT走此代理，如 http://127.0.0.1:7890 或 socks5://127.0.0.1:1080（留空直连）"
              }
            />
          </div>
          <div className="field">
            <label>修改管理员登录密码（可选）</label>
            <input type="password" value={newPwd} onChange={(e) => { setNewPwd(e.target.value); setDirty(true); }} placeholder="至少 6 位" />
          </div>
        </div>
      </div>

      <div style={{ display: "flex", alignItems: "center", gap: 12, flexWrap: "wrap", marginBottom: 16 }}>
        <button className="btn btn-primary" disabled={saving} onClick={saveAll}>
          <Save size={15} /> {saving ? "保存中..." : "保存全部配置"}
        </button>
        {dirty && (
          <span className="badge badge-amber">
            配置已修改，请点击「保存全部配置」持久化生效
          </span>
        )}
      </div>

      <div className="card" style={{ borderColor: "rgba(239, 68, 68, 0.4)" }}>
        <div className="card-title" style={{ color: "#fca5a5" }}>
          <span style={{ display: "inline-flex", alignItems: "center", gap: 6 }}>
            <AlertTriangle size={15} /> 危险操作 · 数据库重置（不保留本地备份）
          </span>
        </div>
        <div className="text-dim" style={{ fontSize: 12, marginBottom: 12, lineHeight: 1.6 }}>
          执行前系统会先优雅停机并阻塞等待所有在途 AI 推理/网络请求结束，随后直接清理对应数据并压缩 SQLite 文件，不保留本地备份文件。
        </div>
        <div className="btn-group">
          <button
            type="button"
            className="btn btn-danger"
            onClick={() => openResetModal("LIVE_LEDGER")}
          >
            仅重置实盘 (LIVE) 账本
          </button>
          <button
            type="button"
            className="btn btn-danger"
            onClick={() => openResetModal("ALL_LEDGERS")}
          >
            清空全部交易账本 (PAPER + LIVE)
          </button>
          <button
            type="button"
            className="btn btn-danger-solid"
            onClick={() => openResetModal("FACTORY_RESET")}
          >
            恢复出厂设置（重置整库）
          </button>
        </div>
      </div>

      {resetScope && (
        <div className="modal-backdrop">
          <div className="modal">
            <h3 style={{ marginTop: 0, color: "#fca5a5" }}>
              {resetScope === "LIVE_LEDGER"
                ? "确认仅重置实盘（LIVE）账本？"
                : resetScope === "ALL_LEDGERS"
                  ? "确认清空全部交易账本（PAPER + LIVE）？"
                  : "确认恢复出厂设置（重置整库）？"}
            </h3>
            <p className="text-dim" style={{ fontSize: 12, lineHeight: 1.6 }}>
              {resetScope === "LIVE_LEDGER" &&
                "将清空 LIVE 模式（含 Demo 与主网共用）的持仓、订单、剧本、复盘、AI 日志、净值曲线与出入金流水；保留登录密码、大模型、币安 Key、代理、风控参数与 PAPER 模拟盘数据。"}
              {resetScope === "ALL_LEDGERS" &&
                "将清空 PAPER 与 LIVE 两个模式的全部交易、持仓、订单、剧本、复盘、AI 日志、净值曲线与出入金流水；保留登录密码、大模型、币安 Key、代理与风控参数。"}
              {resetScope === "FACTORY_RESET" &&
                "将清空全部 10 张数据库表（含管理员密码、大模型配置、币安 Key、代理与全部交易数据），重置后立即退出登录并回到首次部署设置密码界面。"}
            </p>
            <p className="badge badge-amber" style={{ display: "block", marginBottom: 12, padding: "6px 10px", whiteSpace: "normal", lineHeight: 1.5 }}>
              不可逆操作：不保留本地备份文件；提交后会先等待所有在途 AI 与网络任务完成再执行清理。
            </p>

            {resetScope === "LIVE_LEDGER" && (
              <div className="text-dim" style={{ fontSize: 12, marginBottom: 12, lineHeight: 1.5 }}>
                实盘账本重置后无需手动填写本金，下次连接币安时会自动按当前 U 本位合约账户全部 USDT 重新初始化起点。
              </div>
            )}

            {resetScope === "ALL_LEDGERS" && (
              <div className="field" style={{ marginBottom: 12 }}>
                <label>重置后初始本金 (USDT，实盘将自动同步币安余额，留空保持当前值)</label>
                <input
                  type="number"
                  step="any"
                  min="0"
                  value={resetPrincipal}
                  onChange={(e) => setResetPrincipal(e.target.value)}
                  placeholder="例如：1000（留空则保持不变）"
                />
              </div>
            )}

            <label style={{ display: "flex", alignItems: "flex-start", gap: 8, fontSize: 12, color: "var(--text-dim)", marginBottom: 12, cursor: "pointer" }}>
              <input
                type="checkbox"
                checked={allowOpenLive}
                onChange={(e) => setAllowOpenLive(e.target.checked)}
                style={{ marginTop: 2 }}
              />
              <span>若实盘存在本地未平仓记录，仍强制清空（仅在交易所已手动平仓或清理 Demo 测试数据时勾选）</span>
            </label>

            <div className="field" style={{ marginBottom: 14 }}>
              <label>请输入 <strong>RESET</strong> 确认执行</label>
              <input
                value={resetConfirm}
                onChange={(e) => setResetConfirm(e.target.value)}
                placeholder="输入 RESET"
              />
            </div>

            <div className="btn-group" style={{ justifyContent: "flex-end" }}>
              <button
                type="button"
                className="btn"
                disabled={resettingDb}
                onClick={() => {
                  setResetScope(null);
                  setResetConfirm("");
                }}
              >
                取消
              </button>
              <button
                type="button"
                className="btn btn-danger-solid"
                disabled={resetConfirm !== "RESET" || resettingDb}
                onClick={executeDatabaseReset}
              >
                {resettingDb ? "等待在途任务并重置中..." : "确认重置"}
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
