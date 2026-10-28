import { useState } from "react";
import { api } from "../api";
import { Card, Empty, Loading, Notice, Stat, Tag } from "../components/ui";
import { useFetch } from "../hooks/useFetch";
import type { AlertItem } from "../types";

const fmt = (ts?: number | null) =>
  ts ? new Date(ts * 1000).toLocaleString("zh-CN", { hour12: false }) : "-";

const kindTag = (level: string) =>
  level === "err" ? <Tag kind="err">严重</Tag>
    : level === "warn" ? <Tag kind="warn">警告</Tag>
      : <Tag kind="info">提示</Tag>;

export default function Alerts() {
  const [status, setStatus] = useState("active");
  const [level, setLevel] = useState("");
  const { data, error, loading, reload } = useFetch(
    () => api.alerts(status, level), [status, level],
  );
  const [busy, setBusy] = useState("");
  const [msg, setMsg] = useState<{ kind: "" | "ok" | "warn" | "err"; text: string } | null>(null);

  const act = async (key: string, fn: () => Promise<unknown>, ok: string) => {
    setBusy(key);
    setMsg(null);
    try {
      await fn();
      setMsg({ kind: "ok", text: ok });
      reload();
    } catch (e) {
      setMsg({ kind: "err", text: e instanceof Error ? e.message : String(e) });
    } finally {
      setBusy("");
    }
  };

  const sync = () => act("sync", () => api.syncAlerts(), "已根据当前状态重新同步告警");

  const mute = (a: AlertItem) => {
    const raw = prompt("静默多少小时？（0.1 - 720，默认 12）", "12");
    if (raw === null) return;
    const hours = Number(raw);
    if (!hours || hours <= 0) {
      setMsg({ kind: "err", text: "小时数不合法" });
      return;
    }
    act(`mute-${a.id}`, () => api.muteAlert(a.id, hours), `已静默 ${hours} 小时`);
  };

  if (loading && !data) return <Loading rows={5} />;
  if (error) return <Notice kind="err">{error}</Notice>;
  if (!data) return null;

  const now = Date.now() / 1000;

  return (
    <div style={{ display: "grid", gap: 14 }}>
      {msg && <Notice kind={msg.kind}>{msg.text}</Notice>}

      <div className="grid-stats">
        <Stat label="待处理" value={data.summary.active} accent />
        <Stat label="严重" value={data.summary.err} />
        <Stat label="警告" value={data.summary.warn} />
        <Stat label="提示" value={data.summary.info} />
        <Stat label="已确认" value={data.summary.acked} />
      </div>

      <Card
        title="告警中心"
        sub="账号/续期/代理/授权状态派生；条件消失会自动标记已解决"
        extra={
          <div className="row tight">
            <select value={level} onChange={(e) => setLevel(e.target.value)}>
              <option value="">全部级别</option>
              <option value="err">严重</option>
              <option value="warn">警告</option>
              <option value="info">提示</option>
            </select>
            <select value={status} onChange={(e) => setStatus(e.target.value)}>
              <option value="active">待处理 + 已确认</option>
              <option value="open">仅待处理</option>
              <option value="acked">仅已确认</option>
              <option value="resolved">已解决</option>
              <option value="all">全部</option>
            </select>
            <button className="btn ghost sm" disabled={busy === "sync"} onClick={sync}>
              {busy === "sync" ? "同步中…" : "重新同步"}
            </button>
          </div>
        }
      >
        {data.items.length === 0 ? (
          <Empty title="没有告警" hint="账号、续期、代理与授权都正常" />
        ) : (
          <table>
            <thead>
              <tr>
                <th>级别</th><th>告警</th><th>详情</th><th>关联</th>
                <th>更新时间</th><th style={{ width: 190 }}>操作</th>
              </tr>
            </thead>
            <tbody>
              {data.items.map((a) => (
                <tr key={a.id}>
                  <td>
                    {kindTag(a.level)}
                    <div className="sub">{a.kind || "-"}</div>
                  </td>
                  <td>
                    <div className="t-title">{a.title}</div>
                    <div className="row tight" style={{ marginTop: 3 }}>
                      {a.status === "acked" && <Tag kind="info">已确认 {a.acked_by}</Tag>}
                      {a.status === "resolved" && <Tag kind="ok">已解决</Tag>}
                      {a.muted_until > now && <Tag kind="plain">静默至 {fmt(a.muted_until)}</Tag>}
                    </div>
                  </td>
                  <td className="sub" style={{ maxWidth: 360 }}>{a.detail || "-"}</td>
                  <td className="sub">
                    {a.account_id ? `账号 #${a.account_id}` : ""}
                    {a.account_id && a.proxy_id ? " · " : ""}
                    {a.proxy_id ? `代理 #${a.proxy_id}` : ""}
                    {!a.account_id && !a.proxy_id ? "-" : ""}
                  </td>
                  <td className="num sub">{fmt(a.updated_at)}</td>
                  <td>
                    <div className="row tight">
                      {a.status === "open" && (
                        <button className="btn ghost sm" disabled={!!busy}
                          onClick={() => act(`ack-${a.id}`, () => api.ackAlert(a.id), "已确认")}>
                          确认
                        </button>
                      )}
                      {a.status !== "resolved" && (
                        <button className="btn line sm" disabled={!!busy}
                          onClick={() => act(`resolve-${a.id}`, () => api.resolveAlert(a.id), "已标记解决")}>
                          解决
                        </button>
                      )}
                      <button className="btn ghost sm" disabled={!!busy} onClick={() => mute(a)}>
                        静默
                      </button>
                    </div>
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
