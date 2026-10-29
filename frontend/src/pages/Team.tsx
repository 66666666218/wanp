import { useState } from "react";
import { api, setToken } from "../api";
import { useAuth } from "../auth";
import { useFetch } from "../hooks/useFetch";
import { Card, Empty, Loading, Notice, Tag } from "../components/ui";
import type { AuditEntry, AuthUser, LicenseStatus } from "../types";

const fmt = (ts?: number | null) =>
  ts ? new Date(ts * 1000).toLocaleString("zh-CN", { hour12: false }) : "-";

function LicenseCard() {
  const { status: auth } = useAuth();
  const isAdmin = !auth?.user || auth.user.role === "admin";
  const { data, error, loading, reload } = useFetch<LicenseStatus>(api.license, []);
  const [key, setKey] = useState("");
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState("");
  const [err, setErr] = useState("");

  const activate = async () => {
    setBusy(true);
    setErr("");
    setMsg("");
    try {
      const res = await api.activateLicense(key.trim());
      setMsg(`已激活：${res.summary}`);
      setKey("");
      await reload();
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  const deactivate = async () => {
    if (!window.confirm("注销后回到试用额度，确定？")) return;
    setBusy(true);
    try {
      await api.deactivateLicense();
      setMsg("已注销授权");
      await reload();
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  if (loading) return <Card title="授权"><Loading rows={2} /></Card>;
  if (error) return <Card title="授权"><Notice kind="err">{error}</Notice></Card>;
  if (!data) return null;

  return (
    <Card
      title="授权"
      sub="离线校验，不联网；授权只限制账号数与团队席位"
      extra={<Tag kind={data.valid ? "ok" : "warn"}>{data.summary}</Tag>}
    >
      <table>
        <tbody>
          <tr>
            <td style={{ width: 120, color: "var(--muted)" }}>版本</td>
            <td>{data.edition_name}{data.valid ? "" : "（未激活/已失效）"}</td>
            <td style={{ width: 80, textAlign: "right" }}>
              {data.enforced ? <Tag kind="warn">强制额度</Tag> : <Tag kind="plain">不强制</Tag>}
            </td>
          </tr>
          <tr>
            <td style={{ color: "var(--muted)" }}>额度</td>
            <td>
              公众号 {data.limits.max_accounts} 个 · 团队账号 {data.limits.max_users} 个
              {data.limits.team ? " · 团队版" : ""}
            </td>
            <td />
          </tr>
          <tr>
            <td style={{ color: "var(--muted)" }}>有效期</td>
            <td>{data.expires || "永久"}{data.days_left != null ? `（剩 ${data.days_left} 天）` : ""}</td>
            <td />
          </tr>
          <tr>
            <td style={{ color: "var(--muted)" }}>授权给</td>
            <td>{data.issued_to || "-"}</td>
            <td />
          </tr>
          <tr>
            <td style={{ color: "var(--muted)" }}>机器码</td>
            <td>
              <code>{data.machine}</code>{" "}
              <button className="btn ghost sm"
                onClick={() => navigator.clipboard?.writeText(data.machine)}>
                复制
              </button>
            </td>
            <td style={{ textAlign: "right" }}>
              {data.machine_ok ? <Tag kind="ok">本机</Tag> : <Tag kind="err">不匹配</Tag>}
            </td>
          </tr>
        </tbody>
      </table>

      {data.error && <Notice kind={data.valid ? "" : "warn"}>{data.error}</Notice>}
      {msg && <Notice kind="ok">{msg}</Notice>}
      {err && <Notice kind="err">{err}</Notice>}

      {isAdmin ? (
      <div style={{ marginTop: 12 }}>
        <div className="field">
          <label>粘贴授权码（发给发行方机器码后可获得）</label>
          <textarea rows={3} value={key} onChange={(e) => setKey(e.target.value)}
            placeholder="payload.signature" style={{ fontFamily: "ui-monospace, Consolas, monospace" }} />
        </div>
        <div className="row" style={{ marginTop: 8 }}>
          <button className="btn" disabled={busy || !key.trim()} onClick={activate}>
            {busy ? "激活中…" : "激活"}
          </button>
          {data.activated && (
            <button className="btn ghost" disabled={busy} onClick={deactivate}>注销授权</button>
          )}
        </div>
      </div>
      ) : <Notice kind="warn">只有管理员可以激活/注销授权。</Notice>}
    </Card>
  );
}

function BootstrapCard({ onDone }: { onDone: () => Promise<void> }) {
  const [form, setForm] = useState({ username: "admin", password: "", display_name: "管理员" });
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState("");

  const submit = async () => {
    setBusy(true);
    setErr("");
    try {
      const res = await api.teamBootstrap({
        username: form.username.trim(),
        password: form.password,
        display_name: form.display_name.trim(),
      });
      setToken(res.token);
      await onDone();
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  return (
    <Card
      title="初始化团队"
      sub="首个管理员只能在这台运行软件的电脑上创建；创建后所有接口都需要登录"
    >
      <div className="grid-2">
        <div className="field">
          <label>用户名</label>
          <input value={form.username} onChange={(e) => setForm({ ...form, username: e.target.value })} />
        </div>
        <div className="field">
          <label>显示名</label>
          <input value={form.display_name}
            onChange={(e) => setForm({ ...form, display_name: e.target.value })} />
        </div>
        <div className="field">
          <label>密码（至少 8 位）</label>
          <input type="password" value={form.password}
            onChange={(e) => setForm({ ...form, password: e.target.value })} />
        </div>
      </div>
      {err && <Notice kind="err">{err}</Notice>}
      <div className="row" style={{ marginTop: 10 }}>
        <button className="btn" disabled={busy || form.password.length < 8} onClick={submit}>
          {busy ? "创建中…" : "创建管理员"}
        </button>
        <span className="sub">不创建也能继续单机使用，只是没有团队协作与审计。</span>
      </div>
    </Card>
  );
}

function AddUserCard({ roles, onDone }: {
  roles: { role: string; name: string }[];
  onDone: () => Promise<void>;
}) {
  const [form, setForm] = useState({ username: "", password: "", role: "operator", display_name: "" });
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState("");
  const [err, setErr] = useState("");

  const submit = async () => {
    setBusy(true);
    setErr("");
    setMsg("");
    try {
      await api.teamAddUser({
        username: form.username.trim(),
        password: form.password,
        role: form.role,
        display_name: form.display_name.trim(),
      });
      setMsg(`已添加 ${form.username}`);
      setForm({ username: "", password: "", role: "operator", display_name: "" });
      await onDone();
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  return (
    <Card title="添加成员" sub="运营可写业务数据；只读只能看">
      <div className="grid-2">
        <div className="field">
          <label>用户名</label>
          <input value={form.username} onChange={(e) => setForm({ ...form, username: e.target.value })} />
        </div>
        <div className="field">
          <label>显示名</label>
          <input value={form.display_name}
            onChange={(e) => setForm({ ...form, display_name: e.target.value })} />
        </div>
        <div className="field">
          <label>密码（至少 8 位）</label>
          <input type="password" value={form.password}
            onChange={(e) => setForm({ ...form, password: e.target.value })} />
        </div>
        <div className="field">
          <label>角色</label>
          <select value={form.role} onChange={(e) => setForm({ ...form, role: e.target.value })}>
            {roles.map((r) => <option key={r.role} value={r.role}>{r.name}</option>)}
          </select>
        </div>
      </div>
      {msg && <Notice kind="ok">{msg}</Notice>}
      {err && <Notice kind="err">{err}</Notice>}
      <button className="btn" style={{ marginTop: 10 }}
        disabled={busy || form.username.trim().length < 2 || form.password.length < 8}
        onClick={submit}>
        {busy ? "添加中…" : "添加成员"}
      </button>
    </Card>
  );
}

function MemberTable({ items, me, roles, onChanged }: {
  items: AuthUser[];
  me: AuthUser | null;
  roles: { role: string; name: string }[];
  onChanged: () => Promise<void>;
}) {
  const [err, setErr] = useState("");
  const [busy, setBusy] = useState(0);

  const run = async (uid: number, fn: () => Promise<unknown>, ok: string) => {
    setBusy(uid);
    setErr("");
    try {
      await fn();
      await onChanged();
      if (ok) window.alert(ok);
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(0);
    }
  };

  const resetPassword = (u: AuthUser) => {
    const pwd = window.prompt(`给 ${u.username} 设置新密码（至少 8 位）`);
    if (!pwd) return;
    if (pwd.length < 8) {
      setErr("密码至少 8 位");
      return;
    }
    run(u.id, () => api.teamPatchUser(u.id, { password: pwd }), "密码已重置，该用户需要重新登录");
  };

  return (
    <Card title="团队成员" sub={`${items.length} 人`}>
      {err && <Notice kind="err">{err}</Notice>}
      <table>
        <thead>
          <tr>
            <th>成员</th><th>角色</th><th>状态</th><th>最近登录</th><th style={{ width: 210 }}>操作</th>
          </tr>
        </thead>
        <tbody>
          {items.map((u) => (
            <tr key={u.id}>
              <td>
                <div className="t-title">{u.display_name || u.username}</div>
                <div className="t-sub">@{u.username}{u.id === me?.id ? " · 当前登录" : ""}</div>
              </td>
              <td>
                <select value={u.role} disabled={busy === u.id || u.id === me?.id}
                  onChange={(e) => run(u.id, () => api.teamPatchUser(u.id, { role: e.target.value }), "")}>
                  {roles.map((r) => <option key={r.role} value={r.role}>{r.name}</option>)}
                </select>
              </td>
              <td>{u.enabled ? <Tag kind="ok">启用</Tag> : <Tag kind="plain">停用</Tag>}</td>
              <td className="num">{fmt(u.last_login)}</td>
              <td>
                <div className="row tight">
                  <button className="btn ghost sm" disabled={busy === u.id || u.id === me?.id}
                    onClick={() => run(u.id, () => api.teamPatchUser(u.id, { enabled: !u.enabled }), "")}>
                    {u.enabled ? "停用" : "启用"}
                  </button>
                  <button className="btn ghost sm" disabled={busy === u.id}
                    onClick={() => resetPassword(u)}>改密</button>
                  <button className="btn danger sm" disabled={busy === u.id || u.id === me?.id}
                    onClick={() => {
                      if (window.confirm(`删除成员 ${u.username}？会话会立即失效。`)) {
                        run(u.id, () => api.teamDeleteUser(u.id), "");
                      }
                    }}>删除</button>
                </div>
              </td>
            </tr>
          ))}
        </tbody>
      </table>
      {items.length === 0 && <Empty title="还没有成员" hint="添加后可多人共用同一套公众号与素材库" />}
    </Card>
  );
}

function AuditCard() {
  const { data, error, loading, reload } = useFetch<{ items: AuditEntry[] }>(
    () => api.teamAudit(200), [],
  );
  return (
    <Card title="审计日志" sub="最近 200 条"
      extra={<button className="btn ghost sm" onClick={() => reload()}>刷新</button>}>
      {loading && <Loading rows={3} />}
      {error && <Notice kind="err">{error}</Notice>}
      {data && data.items.length === 0 && <Empty title="暂无记录" />}
      {data && data.items.length > 0 && (
        <table>
          <thead>
            <tr><th style={{ width: 150 }}>时间</th><th>操作人</th><th>动作</th><th>对象</th><th>详情</th></tr>
          </thead>
          <tbody>
            {data.items.map((a) => (
              <tr key={a.id}>
                <td className="num">{fmt(a.created_at)}</td>
                <td>{a.actor || "-"}</td>
                <td><code>{a.action}</code></td>
                <td>{a.target || "-"}</td>
                <td className="sub">{a.detail || a.ip || "-"}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </Card>
  );
}

export default function Team() {
  const { status, refresh } = useAuth();
  const admin = !status?.user || status.user.role === "admin";
  const [kick, setKick] = useState(0);

  const users = useFetch(
    admin && status?.has_users
      ? api.teamUsers
      : async () => ({ items: [] as AuthUser[], roles: [] as { role: string; name: string }[] }),
    [admin, status?.has_users, kick],
  );

  const afterBootstrap = async () => {
    await refresh();
    setKick((n) => n + 1);
    await users.reload();
  };

  if (!admin) {
    return (
      <>
        <Notice kind="warn">
          当前是「{status?.user?.role_name}」账号，只有管理员能管理成员与查看审计。
        </Notice>
        <LicenseCard />
      </>
    );
  }

  if (!status?.has_users) {
    return (
      <>
        <BootstrapCard onDone={afterBootstrap} />
        <LicenseCard />
      </>
    );
  }

  return (
    <>
      <LicenseCard />
      <MemberTable
        items={users.data?.items || []}
        me={status.user}
        roles={users.data?.roles || [
          { role: "admin", name: "管理员" },
          { role: "operator", name: "运营" },
          { role: "viewer", name: "只读" },
        ]}
        onChanged={async () => { await users.reload(); await refresh(); }}
      />
      <AddUserCard roles={users.data?.roles || []} onDone={users.reload} />
      <AuditCard />
    </>
  );
}
