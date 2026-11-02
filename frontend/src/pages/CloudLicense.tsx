import { useState } from "react";
import { cloudLicenseApi } from "../api";
import { useAuth } from "../auth";
import { useFetch } from "../hooks/useFetch";
import { Card, Notice, Tag } from "../components/ui";
import type { CloudLicenseResp } from "../types";

export default function CloudLicense() {
  const { status: auth } = useAuth();
  const isAdmin = !auth?.user || auth.user.role === "admin";
  const { data, error, loading, reload } = useFetch<CloudLicenseResp>(
    cloudLicenseApi.status, []);
  const [key, setKey] = useState("");
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState("");
  const [err, setErr] = useState("");

  const activate = async () => {
    setBusy(true);
    setErr("");
    setMsg("");
    try {
      const res = await cloudLicenseApi.activate(key.trim());
      setMsg(res.status.valid ? "激活成功" : `已提交：${res.status.reason}`);
      setKey("");
      await reload();
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  const heartbeat = async () => {
    setBusy(true);
    setErr("");
    setMsg("");
    try {
      const res = await cloudLicenseApi.heartbeat();
      setMsg(res.status.valid ? "心跳成功，授权有效" : res.status.reason);
      await reload();
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  const deactivate = async () => {
    if (!window.confirm("清除本机卡密缓存？下次使用需要重新输入卡密。")) return;
    setBusy(true);
    try {
      await cloudLicenseApi.deactivate();
      setMsg("已清除本机卡密");
      await reload();
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  if (loading) return <Card title="云端卡密"><Notice>读取中…</Notice></Card>;
  if (error) return <Card title="云端卡密"><Notice kind="err">{error}</Notice></Card>;
  if (!data) return null;
  const st = data.status;

  return (
    <div className="stack">
      <Card
        title="云端卡密"
        sub="卡密绑定当前机器；必须联网校验，换机需管理员重置"
        extra={<Tag kind={st.valid ? "ok" : "warn"}>{st.valid ? "有效" : "未激活/失效"}</Tag>}
      >
        <table>
          <tbody>
            <tr>
              <td style={{ width: 120, color: "var(--muted)" }}>状态</td>
              <td>{st.valid ? "授权有效" : (st.reason || "未激活")}</td>
              <td style={{ width: 100, textAlign: "right" }}>
                <Tag kind="plain">{st.product || data.product}</Tag>
              </td>
            </tr>
            <tr>
              <td style={{ color: "var(--muted)" }}>卡密</td>
              <td>{st.card_tail ? `尾号 ${st.card_tail}` : "（未绑定）"}</td>
              <td />
            </tr>
            <tr>
              <td style={{ color: "var(--muted)" }}>机器码</td>
              <td><code>{st.machine_code}</code></td>
              <td />
            </tr>
            <tr>
              <td style={{ color: "var(--muted)" }}>到期</td>
              <td>
                {st.expires_at || "-"}
                {st.days_left != null ? `（剩 ${st.days_left} 天）` : ""}
              </td>
              <td />
            </tr>
            <tr>
              <td style={{ color: "var(--muted)" }}>服务器</td>
              <td><code>{data.server}</code></td>
              <td />
            </tr>
          </tbody>
        </table>

        {msg && <Notice kind="ok">{msg}</Notice>}
        {err && <Notice kind="err">{err}</Notice>}

        <div className="row tight" style={{ marginTop: 12, gap: 8 }}>
          <input
            type="text"
            value={key}
            onChange={(e) => setKey(e.target.value)}
            placeholder="输入 20 位卡密"
            disabled={!isAdmin || busy}
            style={{ flex: 1, minWidth: 220 }}
          />
          <button className="btn" onClick={activate}
            disabled={!isAdmin || busy || key.trim().length < 8}>
            {busy ? "处理中…" : "激活"}
          </button>
          <button className="btn ghost" onClick={heartbeat}
            disabled={!isAdmin || busy || !st.active}>
            立即心跳
          </button>
          <button className="btn ghost" onClick={deactivate}
            disabled={!isAdmin || busy || !st.active}>
            清除本机
          </button>
        </div>
        {!isAdmin && <Notice kind="warn">只有管理员可以激活或清除卡密</Notice>}
      </Card>

      <Card title="怎么用" sub="购买/续费与换机重置在卡密网站">
        <ul style={{ margin: 0, paddingLeft: 20, lineHeight: 1.9 }}>
          <li>卡密在 <code>{data.server}</code> 购买/发放，首次激活绑定本机机器码。</li>
          <li>生成稿件与云端 AI 由服务端校验卡密；卡密被禁用后立即停止。</li>
          <li>换电脑找管理员在卡密后台重置，不要反复尝试激活。</li>
          <li>必须联网：心跳失败且超过宽限期会锁定生成/发布。</li>
        </ul>
      </Card>
    </div>
  );
}
