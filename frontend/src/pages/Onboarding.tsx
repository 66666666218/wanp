import { useState, type ReactNode } from "react";
import { Link } from "react-router-dom";
import { api } from "../api";
import { Card, Loading, Notice, Stat, Tag } from "../components/ui";
import { useFetch } from "../hooks/useFetch";
import type { MpAccount } from "../types";

function Step({
  n, title, ok, children,
}: {
  n: number; title: string; ok: boolean; children: ReactNode;
}) {
  return (
    <div className="card" style={{ borderLeft: `3px solid ${ok ? "var(--green)" : "var(--border)"}` }}>
      <div className="card-head">
        <h2>{n}. {title}</h2>
        <span className="spacer" />
        {ok ? <Tag kind="ok">完成</Tag> : <Tag kind="warn">待完成</Tag>}
      </div>
      {children}
    </div>
  );
}

export default function Onboarding() {
  const { data, error, loading, reload } = useFetch(
    async () => {
      const [health, accounts, proxies, identity, report] = await Promise.all([
        api.mpHealth(), api.mpAccounts(), api.mpProxies(), api.mpIdentity(), api.mpReport(7),
      ]);
      return { health, accounts, proxies, identity, report };
    },
    [],
  );
  const [aid, setAid] = useState(0);
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState<{ kind: "" | "ok" | "warn" | "err"; text: string } | null>(null);

  if (loading && !data) return <Loading rows={5} />;
  if (error) return <Notice kind="err">{error}</Notice>;
  if (!data) return null;

  const { health, accounts, proxies, identity, report } = data;
  const permitOk = report.accounts.filter((x) => x.last?.permit === 1).length;
  const chosen = aid || accounts.items[0]?.id || 0;

  const testSwitch = async () => {
    if (!chosen) {
      setMsg({ kind: "warn", text: "先在下面选一个账号" });
      return;
    }
    setBusy(true);
    setMsg(null);
    try {
      const r = await api.mpSwitch(chosen, true);
      setMsg({
        kind: r.ok ? "ok" : "err",
        text: `${r.reason} · permit=${r.permit ? 1 : 0} · 写${r.write_ok ? "可用" : "不可用"} · ${r.text}`,
      });
      reload();
    } catch (e) {
      setMsg({ kind: "err", text: e instanceof Error ? e.message : String(e) });
    } finally {
      setBusy(false);
    }
  };

  return (
    <div style={{ display: "grid", gap: 14 }}>
      {msg && <Notice kind={msg.kind}>{msg.text}</Notice>}
      <Notice>
        首次接入顺序：代理 → 账号（扫码/导入）→ 身份（每号独立指纹）→ 验证 permit=1 + switch。
        自动续期的硬前提是扫码时勾选「免扫码切换」。
      </Notice>

      <div className="grid-stats">
        <Stat label="代理" value={proxies.count} accent />
        <Stat label="账号" value={accounts.count} />
        <Stat label="身份完整" value={identity.count - identity.bad} />
        <Stat label="permit=1" value={permitOk} />
      </div>

      <Step n={1} title="代理池" ok={proxies.count > 0}>
        <p className="sub">
          当前 {proxies.count} 个（healthy {proxies.counts.healthy || 0} / slow{" "}
          {proxies.counts.slow || 0} / failed {proxies.counts.failed || 0}）。
          不填代理时各号共用本机 IP，指纹独立但 IP 未隔离。
        </p>
        <Link className="btn ghost sm" to="/mp/proxies">去添加/体检代理</Link>
      </Step>

      <Step n={2} title="账号接入" ok={accounts.count > 0}>
        <p className="sub">
          当前 {accounts.count} 个，启用 {health.accounts.enabled} 个，
          有指纹 {health.accounts.with_fingerprint} 个。
          推荐扫码时手机确认页勾选「登录后，免扫码切换…」。
        </p>
        <Link className="btn ghost sm" to="/mp/accounts">去扫码/导入</Link>
      </Step>

      <Step n={3} title="身份与指纹" ok={identity.bad === 0}>
        <p className="sub">
          {identity.bad === 0
            ? "所有账号身份完整（指纹/UA/代理/屏幕）。"
            : `${identity.bad} 个号身份不完整：缺少指纹/UA/代理，或代理 failed/slow。`}
        </p>
        <Link className="btn ghost sm" to="/mp/identity">去身份体检</Link>
      </Step>

      <Step n={4} title="验证续期" ok={permitOk > 0}>
        <p className="sub">
          最近 7 天有 {permitOk} 个号拿到过 permit=1。
          选一个号做一次真实 switch；成功且写可用即完成接入。
        </p>
        <div className="row">
          <select value={chosen} onChange={(e) => setAid(Number(e.target.value))}>
            {accounts.items.map((a: MpAccount) => (
              <option key={a.id} value={a.id}>{a.label}（id={a.id}）</option>
            ))}
          </select>
          <button className="btn" disabled={busy || !chosen} onClick={testSwitch}>
            {busy ? "switch 中…" : "测试 switch"}
          </button>
        </div>
      </Step>

      <Card title="完成后的日常" sub="默认只投草稿；自动发表到此页以外的「自动流水线」开">
        <ul className="sub" style={{ lineHeight: 1.9, paddingLeft: 18 }}>
          <li><b>新号接入后要给号打「全自动发表」标签</b>，才会进每日合并/养号单发
            （到「账号续期」页勾选添加，或点下方一键加标）。</li>
          <li>`mpkeepalive` 每 4h 检查，20h 自动 switch；失败自动退避。</li>
          <li>`mpidentity` / 本页可随时体检身份和代理。</li>
          <li>代理失败会标记 failed，不再分配给任何号；换组/重登自动重选。</li>
          <li>换身份（`mprefresh-profile`）后必须重新扫码捕获新指纹。</li>
          <li>每日节奏：出稿 06:00 → 合并 07:30 → 群发 08:00 → 养号 09:00。</li>
        </ul>
      </Card>
    </div>
  );
}
