import React, { useState } from "react";
import { Lock, ShieldCheck } from "lucide-react";
import { apiFetch } from "../api";

export function LoginPage({ onSuccess }: { onSuccess: () => void }) {
  const [password, setPassword] = useState("");
  const [err, setErr] = useState("");
  const [loading, setLoading] = useState(false);

  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    setErr("");
    setLoading(true);
    try {
      await apiFetch("/api/auth/login", {
        method: "POST",
        body: JSON.stringify({ password }),
      });
      onSuccess();
    } catch (error: any) {
      setErr(error.message || "登录失败");
    } finally {
      setLoading(false);
    }
  };

  return (
    <div className="login-shell">
      <form className="login-card" onSubmit={submit}>
        <h1>
          <ShieldCheck size={22} color="#3b82f6" /> trade-agent
        </h1>
        <p>AI 自主合约交易控制台（Binance USDT-M）</p>
        <div className="field" style={{ marginBottom: 14 }}>
          <label>管理员密码</label>
          <input
            type="password"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            placeholder="请输入后台密码（默认 admin123）"
            autoFocus
            required
          />
        </div>
        {err && (
          <div className="badge badge-red" style={{ marginBottom: 12, padding: "6px 10px" }}>
            {err}
          </div>
        )}
        <button className="btn btn-primary" style={{ width: "100%", justifyContent: "center" }} disabled={loading}>
          <Lock size={14} /> {loading ? "验证中..." : "安全登录"}
        </button>
      </form>
    </div>
  );
}
