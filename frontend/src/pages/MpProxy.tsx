import { useState } from "react";
import { api } from "../api";
import { useAuth } from "../auth";
import { Card, Empty, Loading, Notice, Stat, Tag } from "../components/ui";
import { useFetch } from "../hooks/useFetch";
import type { MpAccount } from "../types";

const fmt = (ts?: number) =>
  ts ? new Date(ts * 1000).toLocaleString("zh-CN", { hour12: false }) : "-";

const kindOf = (s: string): "ok" | "warn" | "err" | "info" | "" =>
  s === "healthy" ? "ok" : s === "slow" ? "warn" : s === "failed" ? "err" : "info";

export default function MpProxy() {
  const { status: auth } = useAuth();
  const isAdmin = !auth?.user || auth.user.role === "admin";
  const { data, error, loading, reload } = useFetch(
    async () => {
      const [proxies, accounts] = await Promise.all([api.mpProxies(), api.mpAccounts()]);
      return { proxies, accounts };
    },
    [],
  );
  const [label, setLabel] = useState("");
  const [url, setUrl] = useState("");
  const [group, setGroup] = useState("");
  const [note, setNote] = useState("");
  const [bind, setBind] = useState<Record<number, string>>({});
  const [busy, setBusy] = useState("");
  const [msg, setMsg] = useState<{ kind: "" | "ok" | "warn" | "err"; text: string } | null>(null);
  const [importText, setImportText] = useState("");
  const [importGroup, setImportGroup] = useState("");

  if (loading && !data) return <Loading rows={4} />;
  if (error) return <Notice kind="err">{error}</Notice>;
  if (!data) return null;

  const { proxies, accounts } = data;

  const add = async () => {
    setBusy("add");
    setMsg(null);
    try {
      await api.mpAddProxy({ label, url, group, note });
      setLabel(""); setUrl(""); setNote("");
      setMsg({ kind: "ok", text: "代理已保存" });
      reload();
    } catch (e) {
      setMsg({ kind: "err", text: e instanceof Error ? e.message : String(e) });
    } finally {
      setBusy("");
    }
  };

  const check = async () => {
    setBusy("check");
    setMsg(null);
    try {
      const r = await api.mpCheckProxies([]);
      setMsg({
        kind: r.failed ? "warn" : "ok",
        text: `体检完成：${r.count} 个，失败 ${r.failed} 个（>500ms 记为 slow）`,
      });
      reload();
    } catch (e) {
      setMsg({ kind: "err", text: e instanceof Error ? e.message : String(e) });
    } finally {
      setBusy("");
    }
  };

  const del = async (id: number) => {
    if (!confirm(`删除代理 id=${id}？`)) return;
    setBusy(`del-${id}`);
    try {
      await api.mpDeleteProxy(id);
      reload();
    } catch (e) {
      setMsg({ kind: "err", text: e instanceof Error ? e.message : String(e) });
    } finally {
      setBusy("");
    }
  };

  const importMany = async () => {
    setBusy("import");
    setMsg(null);
    try {
      const r = await api.mpImportProxies(importText, importGroup);
      setMsg({
        kind: r.errors.length ? "warn" : "ok",
        text: `新增 ${r.created} 个，更新 ${r.updated} 个，跳过 ${r.skipped} 个` +
          (r.errors.length ? `；${r.errors.slice(0, 3).join("；")}` : ""),
      });
      if (r.count) setImportText("");
      reload();
    } catch (e) {
      setMsg({ kind: "err", text: e instanceof Error ? e.message : String(e) });
    } finally {
      setBusy("");
    }
  };

  const setMeta = async (p: { id: number; expires_on: string; has_extract_url: boolean }) => {
    const expires = prompt("到期日 YYYY-MM-DD（留空 = 不过期）", p.expires_on || "");
    if (expires === null) return;
    const extract = prompt(
      "提取/续期链接（留空 = 不变；输入 - 清空）\n注意：链接通常含服务商 token，只存本机。",
      "",
    );
    if (extract === null) return;
    setBusy(`meta-${p.id}`);
    try {
      await api.mpUpdateProxy(p.id, {
        expires_on: expires.trim(),
        ...(extract.trim() === "-" ? { extract_url: "" }
          : extract.trim() ? { extract_url: extract.trim() } : {}),
      });
      setMsg({ kind: "ok", text: "代理信息已保存" });
      reload();
    } catch (e) {
      setMsg({ kind: "err", text: e instanceof Error ? e.message : String(e) });
    } finally {
      setBusy("");
    }
  };

  const assign = async (pid: number) => {
    const aid = Number(bind[pid] || 0);
    if (!aid) {
      setMsg({ kind: "warn", text: "先在下拉框里选一个账号" });
      return;
    }
    setBusy(`assign-${pid}`);
    try {
      const r = await api.mpAssignProxy(aid, pid);
      setMsg({ kind: "warn", text: r.warning });
      reload();
    } catch (e) {
      setMsg({ kind: "err", text: e instanceof Error ? e.message : String(e) });
    } finally {
      setBusy("");
    }
  };

  return (
    <div style={{ display: "grid", gap: 14 }}>
      {msg && <Notice kind={msg.kind}>{msg.text}</Notice>}

      <div className="grid-stats">
        <Stat label="代理总数" value={proxies.count} accent />
        <Stat label="healthy" value={proxies.counts.healthy || 0} />
        <Stat label="slow" value={proxies.counts.slow || 0} />
        <Stat label="failed" value={proxies.counts.failed || 0} />
      </div>

      <Card title="添加代理" sub="手动填写 SOCKS5/HTTP；每号固定一个出口">
        <div className="row">
          <div className="field" style={{ flex: 1 }}>
            <label>标签</label>
            <input value={label} onChange={(e) => setLabel(e.target.value)} placeholder="上海·电信" />
          </div>
          <div className="field" style={{ flex: 3 }}>
            <label>代理 URL</label>
            <input value={url} onChange={(e) => setUrl(e.target.value)} placeholder="socks5://user:pass@host:port" />
          </div>
        </div>
        <div className="row" style={{ marginTop: 10 }}>
          <div className="field" style={{ flex: 1 }}>
            <label>分组</label>
            <input value={group} onChange={(e) => setGroup(e.target.value)} placeholder="项目A" />
          </div>
          <div className="field" style={{ flex: 2 }}>
            <label>备注</label>
            <input value={note} onChange={(e) => setNote(e.target.value)} />
          </div>
          <button className="btn" style={{ marginTop: 18 }} disabled={busy === "add" || !url.trim()} onClick={add}>
            {busy === "add" ? "保存中…" : "添加"}
          </button>
        </div>
      </Card>

      <Card title="批量导入" sub="每行一条：url 或 标签,url,分组,到期日；也支持 JSON 数组">
        <div className="row">
          <div className="field" style={{ flex: 3 }}>
            <label>代理列表</label>
            <textarea rows={5} value={importText} onChange={(e) => setImportText(e.target.value)}
              placeholder={"socks5://user:pass@1.2.3.4:1080\n上海电信,socks5://user:pass@5.6.7.8:1080,项目A,2026-12-31"}
              style={{ fontFamily: "ui-monospace, Consolas, monospace", fontSize: 12 }} />
          </div>
          <div className="field" style={{ flex: 1 }}>
            <label>默认分组</label>
            <input value={importGroup} onChange={(e) => setImportGroup(e.target.value)} placeholder="项目A" />
            <button className="btn" disabled={busy === "import" || !importText.trim()} onClick={importMany}>
              {busy === "import" ? "导入中…" : "批量导入"}
            </button>
          </div>
        </div>
      </Card>

      <Card
        title="代理池"
        sub=">500ms=slow；failed 永不分配，不跨组回退"
        extra={<button className="btn ghost sm" disabled={busy === "check"} onClick={check}>
          {busy === "check" ? "体检中…" : "全部体检"}
        </button>}
      >
        {proxies.items.length === 0 ? (
          <Empty title="代理池为空" hint="先手动添加一个 SOCKS5/HTTP 代理" />
        ) : (
          <table>
            <thead>
              <tr>
                <th>id</th><th>标签</th><th>URL</th><th>分组</th><th>到期</th><th>状态</th>
                <th>延迟 / exit IP</th><th>最近体检</th><th>绑定账号</th><th>操作</th>
              </tr>
            </thead>
            <tbody>
              {proxies.items.map((p) => (
                <tr key={p.id}>
                  <td className="num">{p.id}</td>
                  <td>{p.label || "-"}</td>
                  <td className="sub" style={{ maxWidth: 260, wordBreak: "break-all" }}>{p.url}</td>
                  <td>{p.group || "-"}</td>
                  <td>
                    {p.expires_on ? (
                      <>
                        <Tag kind={(p.days_left ?? 99) <= 3 ? "err" : (p.days_left ?? 99) <= 7 ? "warn" : "plain"}>
                          {p.expires_on}
                        </Tag>
                        <div className="sub">
                          {p.days_left == null ? "" : p.days_left < 0 ? `已过期 ${-p.days_left} 天` : `剩 ${p.days_left} 天`}
                        </div>
                      </>
                    ) : <span className="sub">不过期</span>}
                    <div className="row tight" style={{ marginTop: 4 }}>
                      <button className="btn ghost sm" style={{ height: 24 }}
                        disabled={busy === `meta-${p.id}`} onClick={() => setMeta(p)}>
                        设置
                      </button>
                      {p.has_extract_url && <Tag kind="info">提取链接</Tag>}
                    </div>
                  </td>
                  <td><Tag kind={kindOf(p.status)}>{p.status}</Tag></td>
                  <td>
                    <div className="num">{p.latency_ms}ms</div>
                    <div className="sub">{p.exit_ip || "-"}</div>
                  </td>
                  <td className="sub">{fmt(p.last_check)}</td>
                  <td>
                    <select
                      value={bind[p.id] || ""}
                      onChange={(e) => setBind({ ...bind, [p.id]: e.target.value })}
                    >
                      <option value="">选账号…</option>
                      {accounts.items.map((a: MpAccount) => (
                        <option key={a.id} value={a.id}>{a.label}</option>
                      ))}
                    </select>
                    <button className="btn ghost sm" style={{ marginLeft: 6 }}
                      disabled={busy === `assign-${p.id}`}
                      onClick={() => assign(p.id)}>
                      绑定
                    </button>
                  </td>
                  <td>
                    {isAdmin && (
                      <button className="btn danger sm" disabled={busy === `del-${p.id}`}
                        onClick={() => del(p.id)}>
                        删除
                      </button>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </Card>
    </div>
  );
}
