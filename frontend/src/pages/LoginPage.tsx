import React, { useEffect, useState } from "react";
import { Lock, ShieldCheck } from "lucide-react";
import { apiFetch } from "../api";

export function LoginPage({
  initialized,
  onSuccess,
}: {
  initialized: boolean;
  onSuccess: () => void;
}) {
  const [password, setPassword] = useState("");
  const [confirmPassword, setConfirmPassword] = useState("");
  const [err, setErr] = useState("");
  const [loading, setLoading] = useState(false);

  useEffect(() => {
    setPassword("");
    setConfirmPassword("");
    setErr("");
  }, [initialized]);

  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    setErr("");
    if (!initialized) {
      if (password.length < 6) {
        setErr("管理员密码长度至少为 6 位");
        return;
      }
      if (password !== confirmPassword) {
        setErr("两次输入的密码不一致");
        return;
      }
    }
    setLoading(true);
    try {
      if (!initialized) {
        await apiFetch("/api/auth/setup", {
          method: "POST",
          body: JSON.stringify({ password, confirm_password: confirmPassword }),
        });
      } else {
        await apiFetch("/api/auth/login", {
          method: "POST",
          body: JSON.stringify({ password }),
        });
      }
      onSuccess();
    } catch (error: any) {
      setErr(error.message || (initialized ? "登录失败" : "初始化失败"));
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
        {!initialized && (
          <div
            className="badge badge-blue"
            style={{
              display: "block",
              marginBottom: 14,
              padding: "8px 10px",
              lineHeight: 1.5,
              whiteSpace: "normal",
            }}
          >
            首次部署初始化：请设置管理员登录密码（Argon2id 加密存储于本地数据库，无需配置 .env）
          </div>
        )}
        <div className="field" style={{ marginBottom: 14 }}>
          <label>{initialized ? "管理员密码" : "设置管理员密码"}</label>
          <input
            type="password"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            placeholder={initialized ? "请输入管理员密码" : "请输入至少 6 位管理员密码"}
            minLength={initialized ? undefined : 6}
            autoFocus
            required
          />
        </div>
        {!initialized && (
          <div className="field" style={{ marginBottom: 14 }}>
            <label>确认管理员密码</label>
            <input
              type="password"
              value={confirmPassword}
              onChange={(e) => setConfirmPassword(e.target.value)}
              placeholder="请再次输入管理员密码"
              minLength={6}
              required
            />
          </div>
        )}
        {err && (
          <div className="badge badge-red" style={{ marginBottom: 12, padding: "6px 10px" }}>
            {err}
          </div>
        )}
        <button className="btn btn-primary" style={{ width: "100%", justifyContent: "center" }} disabled={loading}>
          <Lock size={14} />{" "}
          {initialized
            ? loading
              ? "验证中..."
              : "安全登录"
            : loading
              ? "初始化中..."
              : "完成初始化并进入控制台"}
        </button>
      </form>
    </div>
  );
}
