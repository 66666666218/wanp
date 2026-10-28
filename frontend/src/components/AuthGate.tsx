import { useCallback, useEffect, useState } from "react";
import type { ReactNode } from "react";
import { ApiError, api, getToken, setToken } from "../api";
import { AuthContext } from "../auth";
import type { AuthStatus } from "../types";

const LOGIN_HINT = "团队账号只能由管理员在「团队与授权」里添加。";

function LoginScreen({
  status,
  onLoggedIn,
}: {
  status: AuthStatus;
  onLoggedIn: () => Promise<void>;
}) {
  const [mode, setMode] = useState<"password" | "token">(
    status.api_token_required && !status.has_users ? "token" : "password",
  );
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [token, setTokenValue] = useState(getToken());
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState("");

  const submit = async () => {
    setBusy(true);
    setErr("");
    try {
      if (mode === "token") {
        if (!token.trim()) throw new Error("请填写 API_TOKEN");
        setToken(token.trim());
        const next = await api.authStatus();
        if (!next.token_ok && next.login_required && !next.user) {
          throw new Error("这个 Token 后端不认，请核对 .env 里的 API_TOKEN");
        }
      } else {
        const res = await api.login(username.trim(), password);
        setToken(res.token);
      }
      await onLoggedIn();
    } catch (e) {
      setToken("");
      setErr(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="login-wrap">
      <div className="login-card">
        <div className="login-brand">
          <div className="brand-dot">支</div>
          <div>
            <div className="brand-name">二创工作台</div>
            <div className="brand-sub">gzhzdfw · 只投草稿，永不群发</div>
          </div>
        </div>

        <h2>登录</h2>
        <p className="sub">
          {status.api_token_required
            ? "这台服务器启用了 API_TOKEN；有团队账号时也可以直接用账号登录。"
            : "团队账号已启用登录保护。"}
        </p>

        <div className="login-tabs">
          <button className={`btn sm ${mode === "password" ? "" : "ghost"}`}
            onClick={() => setMode("password")} disabled={!status.has_users}>
            团队账号
          </button>
          <button className={`btn sm ${mode === "token" ? "" : "ghost"}`}
            onClick={() => setMode("token")}>
            API_TOKEN
          </button>
        </div>

        {mode === "password" ? (
          <>
            <div className="field">
              <label>用户名</label>
              <input value={username} autoFocus
                onChange={(e) => setUsername(e.target.value)}
                onKeyDown={(e) => { if (e.key === "Enter") submit(); }}
                placeholder="admin" />
            </div>
            <div className="field">
              <label>密码</label>
              <input type="password" value={password}
                onChange={(e) => setPassword(e.target.value)}
                onKeyDown={(e) => { if (e.key === "Enter") submit(); }}
                placeholder="至少 8 位" />
            </div>
          </>
        ) : (
          <div className="field">
            <label>API_TOKEN</label>
            <input type="password" value={token}
              onChange={(e) => setTokenValue(e.target.value)}
              onKeyDown={(e) => { if (e.key === "Enter") submit(); }}
              placeholder=".env 里的 API_TOKEN" />
          </div>
        )}

        {err && <div className="login-err">{err}</div>}
        <button className="btn login-submit" onClick={submit} disabled={busy}>
          {busy ? "登录中…" : "登录"}
        </button>
        <p className="login-hint">{LOGIN_HINT}</p>
      </div>
    </div>
  );
}

/** 包住整个应用：需要登录时先显示登录页，否则直接放行。 */
export default function AuthGate({ children }: { children: ReactNode }) {
  const [status, setStatus] = useState<AuthStatus | null>(null);
  const [error, setError] = useState("");
  const [booting, setBooting] = useState(true);

  const refresh = useCallback(async () => {
    setError("");
    try {
      setStatus(await api.authStatus());
    } catch (e) {
      if (e instanceof ApiError && e.status === 401 && getToken()) {
        setToken("");
        try {
          setStatus(await api.authStatus());
          return;
        } catch (e2) {
          setError(e2 instanceof Error ? e2.message : String(e2));
          return;
        }
      }
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBooting(false);
    }
  }, []);

  useEffect(() => {
    refresh();
  }, [refresh]);

  const logout = useCallback(async () => {
    try {
      await api.logout();
    } catch {
      /* 令牌过期也要清本地 */
    }
    setToken("");
    await refresh();
  }, [refresh]);

  if (booting) {
    return (
      <div className="login-wrap">
        <div className="login-card"><p className="sub">正在连接本地服务…</p></div>
      </div>
    );
  }
  if (error) {
    return (
      <div className="login-wrap">
        <div className="login-card">
          <h2>连不上后端</h2>
          <p className="sub">{error}</p>
          <button className="btn" onClick={() => refresh()}>重试</button>
        </div>
      </div>
    );
  }
  if (!status) return null;
  if (status.login_required && !status.user && !status.token_ok) {
    return <LoginScreen status={status} onLoggedIn={refresh} />;
  }

  return (
    <AuthContext.Provider value={{ status, refresh, logout }}>
      {children}
    </AuthContext.Provider>
  );
}
