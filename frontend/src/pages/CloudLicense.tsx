import { useState } from "react";
import { cloudLicenseApi } from "../api";
import { useAuth } from "../auth";
import { useFetch } from "../hooks/useFetch";
import { Card, Notice, Tag } from "../components/ui";
import type { CloudLicenseResp, PayPlan } from "../types";

// ★ 支付通道未配置时的兜底联系方式(面向最终用户展示)。换联系方式改这一行。
const CONTACT = "QQ 2391957313";

/** 自助购买卡: 支付通道可用时三档在线下单(拉起浏览器支付→轮询→自动激活),
 *  未配置时回落到「联系作者」文案。 */
function BuyCard({ reload, isAdmin }: { reload: () => void; isAdmin: boolean }) {
  const { data: plans } = useFetch(() => cloudLicenseApi.payPlans(), []);
  const [payType, setPayType] = useState<"alipay" | "wxpay">("alipay");
  const [busyPlan, setBusyPlan] = useState<string | null>(null);
  const [msg, setMsg] = useState("");
  const [err, setErr] = useState("");

  const buy = async (p: PayPlan) => {
    setBusyPlan(p.plan);
    setErr("");
    setMsg("");
    try {
      const o = await cloudLicenseApi.payOrder(p.plan, payType);
      // Electron 拦截 window.open 转系统浏览器(main.js openExternalSafe)
      window.open(o.pay_url, "_blank");
      setMsg(`订单 ${o.order_no} 已创建，等待支付…（最长等 5 分钟）`);
      for (let i = 0; i < 100; i++) {
        await new Promise((r) => setTimeout(r, 3000));
        const s = await cloudLicenseApi.payStatus(o.order_no);
        if (s.status === "paid" && s.card_key) {
          const res = await cloudLicenseApi.activate(s.card_key);
          setMsg(res.status.valid
            ? `支付成功，已自动激活！到期 ${res.status.expires_at}`
            : `支付成功，激活返回：${res.status.reason}`);
          reload();
          return;
        }
        if (s.status === "expired") {
          setErr("订单已过期，请重新下单");
          return;
        }
      }
      setErr("等待支付超时。如已付款请联系作者人工核对后补卡。");
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e));
    } finally {
      setBusyPlan(null);
    }
  };

  return (
    <Card
      title="购买 / 续费"
      sub={plans?.enabled
        ? "在线支付，付款后自动发卡激活；续费到期时间自动顺延"
        : `月卡 ¥19.9 · 季卡 ¥49.9 · 年卡 ¥169 · 联系作者 ${CONTACT}`}
      extra={<Tag kind="plain">续费顺延不浪费剩余天数</Tag>}
    >
      {plans?.enabled ? (
        <>
          <div style={{ display: "flex", gap: 10, flexWrap: "wrap" }}>
            {plans.plans.map((p) => (
              <button
                key={p.plan}
                onClick={() => buy(p)}
                disabled={!isAdmin || busyPlan !== null}
                style={{ padding: "10px 18px", minWidth: 150 }}
              >
                <div style={{ fontWeight: 600, fontSize: 14 }}>{p.name}</div>
                <div style={{ fontSize: 13, color: "var(--muted)" }}>
                  ¥{p.money} · {p.days} 天
                </div>
                <div style={{ fontSize: 11, marginTop: 2 }}>
                  {busyPlan === p.plan ? "等待支付…" : "在线购买"}
                </div>
              </button>
            ))}
          </div>
          <div style={{ margin: "10px 0", display: "flex", gap: 16, fontSize: 13 }}>
            <label style={{ display: "flex", gap: 5, cursor: "pointer" }}>
              <input type="radio" checked={payType === "alipay"}
                onChange={() => setPayType("alipay")} /> 支付宝
            </label>
            <label style={{ display: "flex", gap: 5, cursor: "pointer" }}>
              <input type="radio" checked={payType === "wxpay"}
                onChange={() => setPayType("wxpay")} /> 微信
            </label>
          </div>
          {msg && <Notice kind="ok">{msg}</Notice>}
          {err && <Notice kind="err">{err}</Notice>}
          <p style={{ fontSize: 12, color: "var(--faint)", margin: "8px 0 0" }}>
            点击档位会拉起浏览器收银台，付款完成后本页自动激活，无需手动填卡密。
            续费购买新卡后到期时间自动顺延，剩余天数不浪费。
          </p>
        </>
      ) : (
        <ul style={{ margin: 0, paddingLeft: 20, lineHeight: 1.9 }}>
          <li>购买方式：联系作者（<b>{CONTACT}</b>）转账，收到 <b>20 位卡密</b>后在上方输入激活。</li>
          <li>续费：到期前联系作者购买新卡，激活后到期时间<b>自动顺延</b>，剩余天数不浪费。</li>
          <li>卡密与机器码绑定，首次激活即锁定本机；生成稿件与云端 AI 由服务端实时校验，卡密被禁用立即停止。</li>
          <li>换电脑找管理员重置绑定，不要反复尝试激活。</li>
          <li>必须联网：心跳失败且超过宽限期会锁定生成/发布。</li>
        </ul>
      )}
    </Card>
  );
}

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

      <BuyCard reload={reload} isAdmin={isAdmin} />
    </div>
  );
}
