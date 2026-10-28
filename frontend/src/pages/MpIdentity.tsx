import { useState } from "react";
import { Link } from "react-router-dom";
import { api } from "../api";
import { Card, Empty, Loading, Notice, Stat, Tag } from "../components/ui";
import { useFetch } from "../hooks/useFetch";
import type { MpAccount } from "../types";

export default function MpIdentity() {
  const { data, error, loading, reload } = useFetch(() => api.mpIdentity(), []);
  const iso = useFetch(() => api.mpIsolation(), []);
  const [busy, setBusy] = useState("");
  const [msg, setMsg] = useState<{ kind: "" | "ok" | "warn" | "err"; text: string } | null>(null);

  if (loading && !data) return <Loading rows={4} />;
  if (error) return <Notice kind="err">{error}</Notice>;
  if (!data) return null;

  const isoById = new Map((iso.data?.items || []).map((x) => [x.id, x]));
  const levelTag = (level?: string) =>
    level === "high" ? <Tag kind="err">高关联</Tag>
      : level === "medium" ? <Tag kind="warn">中关联</Tag>
        : level === "low" ? <Tag kind="info">低关联</Tag>
          : <Tag kind="ok">无重合</Tag>;

  const refresh = async (a: MpAccount) => {
    if (!confirm(`刷新「${a.label}」的 UA/屏幕/噪声身份？\n\n旧登录指纹会被清空，必须重新扫码登录才能生效。`)) return;
    setBusy(`p-${a.id}`);
    setMsg(null);
    try {
      const r = await api.mpRefreshProfile({ account_id: a.id });
      setMsg({ kind: "warn", text: r.warning });
      reload();
      iso.reload();
    } catch (e) {
      setMsg({ kind: "err", text: e instanceof Error ? e.message : String(e) });
    } finally {
      setBusy("");
    }
  };

  return (
    <div style={{ display: "grid", gap: 14 }}>
      {msg && <Notice kind={msg.kind}>{msg.text}</Notice>}
      <Notice>
        每号应拥有独立 UA / 屏幕 / 硬件 / Canvas·WebGL·Audio 噪声 / 地理 / 代理；
        新号在 mplogin 时自动生成，老号需要重登才会应用。
      </Notice>

      <div className="grid-stats">
        <Stat label="账号" value={data.count} accent />
        <Stat label="有问题" value={data.bad} />
      </div>

      <Card
        title="身份体检"
        sub="缺指纹/UA/代理、代理 failed/slow 会在这里标出"
        extra={<Link className="btn ghost sm" to="/mp/accounts">去账号页重登</Link>}
      >
        {data.items.length === 0 ? (
          <Empty title="还没有账号" hint="先到「账号续期」扫码或导入" />
        ) : (
          <table>
            <thead>
              <tr>
                <th>号</th><th>身份</th><th>关联</th><th>屏幕 / 硬件</th><th>GPU</th>
                <th>代理 / 组</th><th>问题</th><th>操作</th>
              </tr>
            </thead>
            <tbody>
              {data.items.map((a) => (
                <tr key={a.id}>
                  <td>
                    <b>{a.label}</b>
                    <div className="sub">id={a.id} · bizuin={a.bizuin}</div>
                  </td>
                  <td>
                    <div className="row tight">
                      {a.has_fingerprint ? <Tag kind="ok">指纹</Tag> : <Tag kind="err">无指纹</Tag>}
                      {a.ua ? <Tag kind="info">UA</Tag> : <Tag kind="warn">无 UA</Tag>}
                      {a.identity_ok ? <Tag kind="ok">完整</Tag> : <Tag kind="warn">待补</Tag>}
                    </div>
                    <div className="sub">
                      {a.ua ? a.ua.split("Chrome/").pop()?.split(" ")[0] : "全局 UA"}
                    </div>
                  </td>
                  <td>
                    {levelTag(isoById.get(a.id)?.level)}
                    <div className="num sub">{isoById.get(a.id)?.score ?? 0} 分</div>
                  </td>
                  <td>
                    <div className="num">{a.profile.viewport}</div>
                    <div className="sub">
                      DP {a.profile.device_scale_factor ?? "?"} · CPU {a.profile.hardware_concurrency ?? "?"}
                      {" · "}{a.profile.device_memory ?? "?"}GB
                    </div>
                  </td>
                  <td className="sub" style={{ maxWidth: 220 }}>
                    {a.profile.webgl_renderer || "-"}
                  </td>
                  <td>
                    <div className="sub">{a.proxy || "本机 IP"}</div>
                    <div className="sub">组：{a.proxy_group || "-"}</div>
                  </td>
                  <td>
                    {a.issues && a.issues.length > 0 ? (
                      <div className="row tight">
                        {a.issues.map((x) => <Tag key={x} kind="warn">{x}</Tag>)}
                      </div>
                    ) : <Tag kind="ok">无</Tag>}
                  </td>
                  <td>
                    <button className="btn ghost sm" disabled={busy === `p-${a.id}`}
                      onClick={() => refresh(a)}>
                      {busy === `p-${a.id}` ? "…" : "刷新身份"}
                    </button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </Card>

      <Card
        title="多号防关联评分"
        sub={iso.data?.note || "登录指纹 / UA / 浏览器档案 / 代理 / exit IP / 地理坐标的重合度"}
        extra={<button className="btn ghost sm" onClick={() => iso.reload()}>重新评分</button>}
      >
        {iso.error && <Notice kind="err">{iso.error}</Notice>}
        {iso.loading && !iso.data && <Loading rows={2} />}
        {iso.data && (
          <>
            <div className="row" style={{ marginBottom: 10 }}>
              <Tag kind="err">高风险 {iso.data.summary.high}</Tag>
              <Tag kind="warn">中风险 {iso.data.summary.medium}</Tag>
              <Tag kind="info">低风险 {iso.data.summary.low}</Tag>
              <Tag kind="ok">无重合 {iso.data.summary.clear}</Tag>
              <span className="sub">
                {iso.data.summary.accounts} 个号 · {iso.data.summary.pairs} 对重合
              </span>
            </div>
            {iso.data.pairs.length === 0 ? (
              <Empty title="没有发现关联重合" hint="各号的指纹、UA、代理与出口 IP 都不同" />
            ) : (
              <table>
                <thead>
                  <tr><th>风险</th><th>账号 A</th><th>账号 B</th><th>重合项</th><th>分数</th></tr>
                </thead>
                <tbody>
                  {iso.data.pairs.map((p) => (
                    <tr key={`${p.a_id}-${p.b_id}`}>
                      <td>{levelTag(p.level)}</td>
                      <td>{p.a_label}<div className="sub">id={p.a_id}</div></td>
                      <td>{p.b_label}<div className="sub">id={p.b_id}</div></td>
                      <td>
                        <div className="row tight">
                          {p.issues.map((x) => <Tag key={x} kind="warn">{x}</Tag>)}
                        </div>
                      </td>
                      <td className="num">{p.score}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
            <div className="sub" style={{ marginTop: 8 }}>
              处理顺序：先换代理（代理池页），再刷新身份并重登；同一台电脑不要同时登录关联号。
              ≥60 分建议立即处理。
            </div>
          </>
        )}
      </Card>
    </div>
  );
}
