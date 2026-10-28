import { useEffect, useState } from "react";
import { api } from "../api";
import { useFetch } from "../hooks/useFetch";
import { useJob } from "../hooks/useJobs";
import { useAccount } from "../hooks/useAccount";
import { Card, Empty, Loading, Notice, Stat, Tag } from "../components/ui";
import type { NurtureItem } from "../types";

const STATUS_TAG: Record<string, { k: "" | "ok" | "warn" | "err" | "info"; t: string }> = {
  rewritten: { k: "info", t: "已出稿" },
  drafted: { k: "ok", t: "已投草稿" },
  failed: { k: "err", t: "投放失败" },
  dup: { k: "warn", t: "撞车作废" },
};

function Row({ it }: { it: NurtureItem }) {
  const st = STATUS_TAG[it.status] || { k: "" as const, t: it.status };
  return (
    <tr>
      <td>
        <div className="t-title truncate">{it.title || "（无标题）"}</div>
        <div className="t-sub">{it.digest || it.direction}</div>
      </td>
      <td style={{ width: 150, fontSize: 12.5, color: "var(--muted)" }}>{it.direction || "—"}</td>
      <td style={{ width: 84 }}>
        <Tag kind="plain">{it.account_name}</Tag>
      </td>
      <td className="num" style={{ width: 62 }}>{it.word_count}</td>
      <td className="num" style={{ width: 56 }}>{it.flavor_score}</td>
      <td style={{ width: 78 }}>
        {it.compliance === "clean" || !it.compliance ? <Tag kind="ok">干净</Tag> : <Tag kind="warn">{it.compliance}</Tag>}
      </td>
      <td style={{ width: 84 }}>
        <Tag kind={st.k}>{st.t}</Tag>
      </td>
      <td style={{ width: 116 }}>
        <div className="row tight">
          <a className="btn ghost sm" href={it.preview_url} target="_blank" rel="noreferrer">预览</a>
        </div>
        {it.error && (
          <div style={{ fontSize: 11.5, color: "var(--danger)", marginTop: 4 }}>{it.error.slice(0, 90)}</div>
        )}
      </td>
    </tr>
  );
}

export default function Nurture() {
  const { currentId, current } = useAccount();
  // 状态跟当前账号走：每个号各有各的 3 天周期，A 号昨天出过不该拖住 B 号
  const { data, error, loading, reload } = useFetch(
    () => api.nurture(20, currentId),
    [currentId],
  );
  const { refresh, job } = useJob();
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState("");
  const [err, setErr] = useState("");
  const [direction, setDirection] = useState("");
  const [variants, setVariants] = useState(1);
  const [push, setPush] = useState(false);
  const [force, setForce] = useState(false);

  const st = data?.status;
  const items = data?.items ?? [];

  // 生成任务一结束就自动刷新列表与倒计时 —— 固定 setTimeout 会在慢的时候刷新太早、
  // 快的时候白等；跟着 job 状态走才准。
  useEffect(() => {
    if (job?.kind === "nurture" && job.state === "done") reload();
  }, [job?.id, job?.state, job?.kind, reload]);

  const run = async () => {
    setBusy(true);
    setErr("");
    setMsg("");
    try {
      const r = await api.nurtureCreate({
        direction: direction.trim(),
        variants,
        push,
        force,
        account_id: currentId ?? 0,
      });
      setMsg(`已提交养号稿生成（${r.total} 版），进度见右下角`);
      refresh();
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  return (
    <>
      {error && <Notice kind="err">{error}</Notice>}
      {err && <Notice kind="err">{err}</Notice>}
      {msg && <Notice kind="ok">{msg}</Notice>}

      <Card
        title="养号稿"
        sub="纯原创 · 正能量 · 不带任何链接 / 联系方式"
        extra={
          <div className="row tight">
            <button className="btn ghost sm" onClick={reload} disabled={loading}>刷新</button>
            <button className="btn sm" onClick={run} disabled={busy || (st ? !st.enabled && !force : false)}>
              {busy ? "提交中…" : st?.due || force ? "生成一篇" : "还没到周期"}
            </button>
          </div>
        }
      >
        {loading && !st ? (
          <Loading rows={3} />
        ) : !st ? null : (
          <>
            <div className="grid-stats">
              <Stat label="节奏" value={`每 ${st.interval_days} 天`} unit="一篇" />
              <Stat label="状态" value={st.due ? "该出了" : `${st.days_left} 天后`} accent={st.due} />
              <Stat label="上次出稿" value={st.last_text || "还没出过"} />
              <Stat label="下次可出" value={st.due ? "现在就可以" : st.next_text} />
              <Stat label="累计" value={st.count} unit="篇" />
              <Stat label="方向池" value={st.directions} unit="个" />
            </div>

            <Notice kind="warn">
              <b>养号稿是"人味"内容，不是资源帖</b> —— 生成后会过三道闸：
              禁项扫描（网址/二维码/微信号/网盘/关键词回复一律作废）、
              跨账号去重（和自己发过的任何一篇比对 12-gram 照搬率）、合规红线。
              任一条不过就<b>换一个立意重写</b>，不会为了凑数硬发。
            </Notice>

            <div className="row" style={{ marginTop: 14, alignItems: "flex-end", gap: 12 }}>
              <div className="field" style={{ flex: 1, minWidth: 240 }}>
                <label>立意（留空 = 从 {st.directions} 个方向里自动挑，节令优先）</label>
                <input
                  value={direction}
                  onChange={(e) => setDirection(e.target.value)}
                  placeholder="例如：把一件很小的事坚持做下去"
                />
              </div>
              <div className="field" style={{ width: 96 }}>
                <label>出几版</label>
                <select value={variants} onChange={(e) => setVariants(Number(e.target.value))}>
                  <option value={1}>1 版</option>
                  <option value={2}>2 版</option>
                  <option value={3}>3 版</option>
                </select>
              </div>
              <label className="row tight" style={{ fontSize: 12.5, color: "var(--muted)", paddingBottom: 9 }}>
                <input type="checkbox" checked={push} onChange={(e) => setPush(e.target.checked)} />
                生成后直接投草稿
              </label>
              <label className="row tight" style={{ fontSize: 12.5, color: "var(--muted)", paddingBottom: 9 }}>
                <input type="checkbox" checked={force} onChange={(e) => setForce(e.target.checked)} />
                忽略 {st.interval_days} 天间隔
              </label>
            </div>

            <div style={{ marginTop: 10, fontSize: 12.5, color: "var(--muted)" }}>
              目标账号：<b>{current ? current.name : "默认账号"}</b>
              {push && !current?.configured && (
                <span style={{ color: "var(--warn)", marginLeft: 8 }}>
                  ⚠ 这个号还没配 AppID/AppSecret，投递会失败（可以先生成不投）
                </span>
              )}
            </div>
          </>
        )}
      </Card>

      <Card title="历史养号稿" sub={data ? `${items.length} 篇` : undefined}>
        {loading && items.length === 0 ? (
          <Loading rows={4} />
        ) : items.length === 0 ? (
          <Empty title="还没有养号稿" hint="点上面的「生成一篇」，或等周期自动触发" />
        ) : (
          <table>
            <thead>
              <tr>
                <th>标题</th>
                <th style={{ width: 150 }}>立意</th>
                <th style={{ width: 84 }}>账号</th>
                <th style={{ width: 62 }}>字数</th>
                <th style={{ width: 56 }}>文风</th>
                <th style={{ width: 78 }}>合规</th>
                <th style={{ width: 84 }}>状态</th>
                <th style={{ width: 116 }}>操作</th>
              </tr>
            </thead>
            <tbody>
              {items.map((it) => (
                <Row key={it.id} it={it} />
              ))}
            </tbody>
          </table>
        )}
      </Card>
    </>
  );
}
