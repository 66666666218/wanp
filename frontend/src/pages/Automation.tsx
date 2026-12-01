import { useState } from "react";
import { api } from "../api";
import { useFetch } from "../hooks/useFetch";
import { Card, Loading, Notice, Tag } from "../components/ui";

/** 自动流水线开关 —— 客户端不借助 AI/CLI 也能把整条链路打开。
 *
 *  ★ 打开「总闸 WX_ALLOW_FREEPUBLISH」或「群发 PUBLISH_ALLOW_MASS」之后，
 *    调度器到点会**真的把内容发出去**（群发推全部粉丝、不可撤回），所以这两项
 *    前端必须二次确认，后端也强制要求 confirm=true。
 *  出稿 / 合并 / 养号单发只影响本地与草稿箱，不需要确认。
 */

type Key = "wx_freepublish" | "publish_mass" | "merge" | "nurture_publish" | "generation";

interface Row {
  key: Key;
  label: string;
  desc: string;
  at: string;
  thread?: "generation" | "publish" | "merge" | "nurture_publish";
  danger?: boolean;
}

const ROWS: Row[] = [
  {
    key: "generation", label: "每日出稿", at: "06:00", thread: "generation",
    desc: "到点按决策洗稿并投草稿（每号每日上限 × 版本数）。只烧 LLM token，不发内容。",
  },
  {
    key: "merge", label: "每日合并", at: "07:30 → 08:00", thread: "merge",
    desc: "把各号未合并的成稿合成一条多图文再发表（会删被合并的原单篇草稿，不可逆）。依赖总闸。",
  },
  {
    key: "publish_mass", label: "群发模式", at: "随合并", thread: "publish", danger: true,
    desc: "合并稿改用「群发」推给全部粉丝（每号每天一次，以账号实际权限为准）。依赖总闸。",
  },
  {
    key: "nurture_publish", label: "养号稿单发", at: "09:00", thread: "nurture_publish",
    desc: "养号稿每天每号最多发一篇，把「只发资源帖」的营销号底色补回来。依赖总闸。",
  },
  {
    key: "wx_freepublish", label: "总开关（允许发表）", at: "立即生效", thread: "publish", danger: true,
    desc: "最终能力门：关着时所有发表/群发接口都会被拒绝。打开后到点会自动真正发表。",
  },
];

export default function Automation() {
  const { data, error, loading, reload } = useFetch(() => api.getSwitches(), []);
  const [busy, setBusy] = useState<Key | "">("");
  const [msg, setMsg] = useState("");
  const [err, setErr] = useState("");

  const sw = data?.switches;
  const th = data?.threads;

  const toggle = async (row: Row) => {
    if (!sw) return;
    const next = !sw[row.key];
    if (next && row.danger) {
      const ok = window.confirm(
        `确定要打开「${row.label}」吗？\n\n打开后调度器到点会真的把内容发出去` +
        (row.key === "publish_mass" ? "（群发会推给全部粉丝、不可撤回）" : "") +
        `。\n\n当前时间点：${row.at}`,
      );
      if (!ok) return;
    }
    setBusy(row.key);
    setErr("");
    setMsg("");
    try {
      const res = await api.setSwitches({ [row.key]: next, confirm: true });
      if (!res.ok) {
        setErr("切换失败");
        return;
      }
      const onNow = res.threads[row.thread || "publish"];
      setMsg(
        `${row.label}已${next ? "打开" : "关闭"}`
        + (next && row.thread && !onNow ? "（线程未启动：先看下方提示）" : ""),
      );
      await reload();
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy("");
    }
  };

  if (loading && !data) {
    return (
      <Card title="自动流水线">
        <Loading rows={4} />
      </Card>
    );
  }

  const masterOff = !sw?.wx_freepublish;

  return (
    <Card
      title="自动流水线"
      sub="客户端内自助闭环：出稿 → 投草稿 → 合并 → 发表 → 养号。改动写回 .env，立即生效，无需重启"
      extra={
        <button className="btn ghost sm" onClick={() => reload()} disabled={loading}>
          {loading ? "加载中…" : "刷新"}
        </button>
      }
    >
      {error && <Notice kind="err">{error}</Notice>}
      {err && <Notice kind="err">{err}</Notice>}
      {msg && <Notice kind="ok">{msg}</Notice>}
      {data?.note && <Notice kind="warn">{data.note}</Notice>}
      {masterOff && (
        <Notice kind="warn">
          总开关 WX_ALLOW_FREEPUBLISH 关闭中：出稿与合并草稿仍可跑，
          但真正的发表/群发/养号单发都要先把「总开关（允许发表）」打开。
        </Notice>
      )}
      {sw?.merge && masterOff && (
        <Notice kind="err">
          每日合并已开但总闸没开：合并线程<strong>不会启动</strong>。先打开总开关。
        </Notice>
      )}
      {sw?.publish_mass && masterOff && (
        <Notice kind="err">群发模式已开但总闸没开：不会生效。</Notice>
      )}

      <table>
        <thead>
          <tr>
            <th style={{ width: 190 }}>开关</th>
            <th style={{ width: 120 }}>时间</th>
            <th style={{ width: 150 }}>线程</th>
            <th>说明</th>
            <th style={{ width: 96 }}>操作</th>
          </tr>
        </thead>
        <tbody>
          {ROWS.map((row) => {
            const on = !!sw?.[row.key];
            const alive = row.thread ? !!th?.[row.thread] : false;
            return (
              <tr key={row.key}>
                <td>
                  <div className="t-title">{row.label}</div>
                  {on
                    ? <Tag kind={row.danger ? "err" : "ok"}>已开</Tag>
                    : <Tag kind="plain">关闭</Tag>}
                </td>
                <td className="num">{row.at}</td>
                <td>
                  {row.thread
                    ? (alive
                      ? <Tag kind="ok">运行中</Tag>
                      : <Tag kind={on ? "warn" : "plain"}>{on ? "未启动" : "未启用"}</Tag>)
                    : <span style={{ color: "var(--muted)", fontSize: 12.5 }}>由各接口实时判断</span>}
                </td>
                <td style={{ fontSize: 12.5, color: "var(--muted)" }}>{row.desc}</td>
                <td>
                  <button
                    className={row.danger ? "btn danger sm" : "btn sm"}
                    disabled={busy === row.key}
                    onClick={() => toggle(row)}
                  >
                    {busy === row.key ? "…" : on ? "关闭" : "打开"}
                  </button>
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>

      <div className="row tight" style={{ marginTop: 14 }}>
        <Tag kind="plain">自动标签：{data?.auto_tag || "（不过滤）"}</Tag>
        <button
          className="btn ghost sm"
          disabled={loading}
          onClick={async () => {
            setBusy("generation");
            setErr("");
            setMsg("");
            try {
              const r = await api.runGeneration(true);
              setMsg(`已提交出稿任务 ${r.job_id}（后台执行，可在任务页看进度）`);
            } catch (e) {
              setErr(e instanceof Error ? e.message : String(e));
            } finally {
              setBusy("");
            }
          }}
        >
          手动跑一轮出稿
        </button>
      </div>
    </Card>
  );
}
