import { useState } from "react";
import { api } from "../api";
import { useFetch } from "../hooks/useFetch";
import { useJob } from "../hooks/useJobs";
import { useAccount } from "../hooks/useAccount";
import { Card, Empty, FactorBars, Loading, Meter, Notice, Stat, Tag } from "../components/ui";
import type { DecisionItem } from "../types";

const ACTION_TAG = {
  publish: { kind: "ok" as const, text: "建议发" },
  hold: { kind: "warn" as const, text: "先存着" },
  skip: { kind: "err" as const, text: "弃" },
};

const GRADE_COLOR: Record<string, string> = {
  A: "#07c160",
  B: "#3b82f6",
  C: "#d4a72c",
  D: "#9aa1a9",
};

function Row({ d }: { d: DecisionItem }) {
  const [open, setOpen] = useState(false);
  const tag = ACTION_TAG[d.action] ?? ACTION_TAG.skip;
  const blocked = d.blocks.length > 0;

  return (
    <div
      style={{
        display: "grid",
        gridTemplateColumns: "84px minmax(0,1fr) 170px 96px",
        gap: 14,
        padding: "14px 0",
        borderBottom: "1px solid var(--border-soft)",
        alignItems: "start",
      }}
    >
      <div>
        <Tag kind={tag.kind}>{tag.text}</Tag>
        <div style={{ marginTop: 6, display: "flex", alignItems: "baseline", gap: 5 }}>
          <span style={{ fontSize: 19, fontWeight: 600, fontVariantNumeric: "tabular-nums" }}>
            {d.score.toFixed(1)}
          </span>
          <span style={{ fontSize: 11, color: GRADE_COLOR[d.grade] || "var(--faint)" }}>{d.grade}</span>
        </div>
      </div>

      <div style={{ minWidth: 0 }}>
        <a
          href={d.url}
          target="_blank"
          rel="noreferrer"
          className="t-title"
          style={{ textDecoration: "none", display: "block" }}
        >
          {d.title}
        </a>
        <div className="t-sub">
          #{d.article_id} · {d.category} · {d.author}
          {d.read_num > 0 ? ` · 阅读 ${d.read_num}` : ""}
          {d.res_repost > 1 ? ` · 同盘链 ${d.res_repost} 篇` : ""}
        </div>

        <div style={{ marginTop: 8 }}>
          {blocked ? (
            <div style={{ fontSize: 12.5, color: "var(--danger)" }}>⛔ {d.blocks.join("；")}</div>
          ) : (
            <div style={{ fontSize: 12.5, color: "var(--muted)" }}>
              {d.chain}
              <button
                className="btn ghost sm"
                style={{ marginLeft: 8, height: 22, padding: "0 8px", fontSize: 11.5 }}
                onClick={() => setOpen((v) => !v)}
              >
                {open ? "收起" : "看理由"}
              </button>
            </div>
          )}

          {/* 提醒 ≠ 拦截：这类条目仍然可能被发（或今天先顺延），所以用黄色而不是红色 */}
          {d.notes.length > 0 && (
            <div style={{ fontSize: 12.5, color: "var(--warn)", marginTop: 6 }}>
              ℹ {d.notes.join("；")}
            </div>
          )}

          {open && (
            <div style={{ marginTop: 10, background: "#fafbfc", borderRadius: 9, padding: "10px 12px" }}>
              {d.pros.map((p, i) => (
                <div key={`p${i}`} style={{ fontSize: 12.5, color: "var(--green-dark)", marginBottom: 3 }}>
                  ▲ {p}
                </div>
              ))}
              {d.cons.map((c, i) => (
                <div key={`c${i}`} style={{ fontSize: 12.5, color: "var(--warn)", marginBottom: 3 }}>
                  ▼ {c}
                </div>
              ))}
              {d.demand && d.demand.evidences.length > 0 && (
                <div style={{ marginTop: 8, paddingTop: 8, borderTop: "1px dashed var(--border)" }}>
                  <div style={{ fontSize: 12, color: "var(--faint)", marginBottom: 4 }}>
                    需求侧命中（语料 {d.demand.corpus.toLocaleString()} 条 / {d.demand.level}）
                  </div>
                  {d.demand.evidences.slice(0, 5).map((e) => (
                    <div key={e.term} style={{ fontSize: 12, color: "var(--muted)" }}>
                      <b style={{ color: "var(--text)" }}>{e.term}</b> × {e.count}
                      {e.samples[0] ? <span style={{ color: "var(--faint)" }}> 例：{e.samples[0]}</span> : null}
                    </div>
                  ))}
                </div>
              )}
            </div>
          )}
        </div>
      </div>

      <div>
        <FactorBars factors={d.factors} />
      </div>

      <div style={{ textAlign: "right", fontSize: 12.5 }}>
        {d.variants > 0 ? (
          <>
            <div style={{ fontWeight: 500 }}>{d.variants} 版</div>
            <div style={{ color: "var(--muted)" }}>{d.style}</div>
            <div style={{ color: "var(--faint)", fontSize: 11.5 }}>{d.theme}</div>
          </>
        ) : (
          <span style={{ color: "var(--faint)" }}>—</span>
        )}
      </div>
    </div>
  );
}

export default function Decide() {
  const [days, setDays] = useState(7);
  const [filter, setFilter] = useState<"all" | "publish" | "hold" | "skip">("all");
  const [msg, setMsg] = useState("");
  const [busy, setBusy] = useState(false);
  const { refresh } = useJob();
  const { currentId, current } = useAccount();
  const { data, error, loading, reload } = useFetch(
    () => api.decisions(days, 0, currentId),
    [days, currentId],
  );

  const apply = async (push: boolean, force: boolean) => {
    setBusy(true);
    setMsg("");
    try {
      await api.decideApply({ days, push, force, limit: 0, variants: 0, account_id: currentId ?? 0 });
      setMsg(`已提交（目标账号：${current?.name ?? "默认账号"}），进度见右下角任务浮层`);
      refresh();
    } catch (e) {
      setMsg(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  const items = data?.items ?? [];
  const shown = filter === "all" ? items : items.filter((d) => d.action === filter);
  const quotaFull = data?.quota.full ?? false;

  return (
    <>
      <div className="grid-stats">
        <Stat label="候选池" value={data?.summary.total ?? "—"} unit="条" />
        <Stat label="建议发" value={data?.summary.publish ?? "—"} unit="篇" accent />
        <Stat label="先存着" value={data?.summary.hold ?? "—"} unit="篇" />
        <Stat label="不值得发" value={data?.summary.skip ?? "—"} unit="篇" />
        <Stat label="今日已推进" value={`${data?.quota.used ?? 0}/${data?.quota.cap ?? 0}`} unit="篇" />
      </div>

      {error && <Notice kind="err">{error}</Notice>}
      {data?.summary.candidate_error && (
        <Notice kind="err">
          候选获取失败：{data.summary.candidate_error}
          <br />
          云端不可用时不会回退到本地旧数据；请检查授权与网络，或稍后重试。
        </Notice>
      )}
      {msg && <Notice kind="ok">{msg}</Notice>}

      {quotaFull && (
        <Notice kind="warn">
          今日已推进 <b>{data?.quota.used}</b> 篇，达到每日配额 {data?.quota.cap} 篇，
          所以够分的 <b>{data?.summary.qualified}</b> 篇全部顺延到明天（不是它们不值得发）。
          确实要现在发，用「忽略配额」。
        </Notice>
      )}

      <Card
        title="今天的决策"
        sub={
          `阈值 ≥${data?.thresholds.pass ?? 62} 建议发 · ≥${data?.thresholds.hold ?? 45} 先存着` +
          ((data?.thresholds.max_per_cat ?? 0) > 0
            ? ` · 同类目每轮最多 ${data?.thresholds.max_per_cat} 篇`
            : " · 不限同类目")
        }
        extra={
          <div className="row tight">
            <select value={days} onChange={(e) => setDays(Number(e.target.value))}>
              <option value={3}>回看 3 天</option>
              <option value={7}>回看 7 天</option>
              <option value={14}>回看 14 天</option>
              <option value={30}>回看 30 天</option>
            </select>
            <button className="btn ghost sm" onClick={reload} disabled={loading}>
              {loading ? "评估中…" : "重新评估"}
            </button>
            <button className="btn sm" onClick={() => apply(false, false)} disabled={busy || quotaFull}>
              按方案出稿
            </button>
            <button className="btn line sm" onClick={() => apply(true, false)} disabled={busy || quotaFull}>
              出稿并投草稿
            </button>
            <button
              className="btn danger sm"
              onClick={() => apply(false, true)}
              disabled={busy}
              title="忽略每日配额，强制出稿"
            >
              忽略配额
            </button>
          </div>
        }
      >
        <div className="row" style={{ marginBottom: 6 }}>
          {(["all", "publish", "hold", "skip"] as const).map((f) => (
            <button
              key={f}
              className={`btn sm ${filter === f ? "" : "ghost"}`}
              onClick={() => setFilter(f)}
            >
              {{ all: "全部", publish: "建议发", hold: "先存着", skip: "弃" }[f]}
            </button>
          ))}
          <span style={{ flex: 1 }} />
          <span style={{ fontSize: 12, color: "var(--faint)" }}>
            因子条悬停可看该因子的具体依据
          </span>
        </div>

        {loading && items.length === 0 ? (
          <Loading rows={5} />
        ) : shown.length === 0 ? (
          <Empty title="没有符合条件的决策" hint="换个筛选，或放宽回看天数" />
        ) : (
          <>
            {data?.summary.cat_dist ? (
              <div style={{ fontSize: 12.5, color: "var(--muted)", marginBottom: 10 }}>
                建议发的类目分布：<b style={{ color: "var(--text)" }}>{data.summary.cat_dist}</b>
                {(data.summary.noted ?? 0) > 0 && (
                  <span style={{ color: "var(--warn)" }}> · 其中 {data.summary.noted} 条带提醒</span>
                )}
              </div>
            ) : null}
            {shown.map((d) => <Row key={d.article_id} d={d} />)}
          </>
        )}
      </Card>

      <Card title="需求侧信号源" sub={`近 ${data?.thresholds.demand_days ?? 14} 天，权重见右`}>
        <table>
          <thead>
            <tr>
              <th>来源</th>
              <th>条数</th>
              <th>权重</th>
              <th>状态</th>
            </tr>
          </thead>
          <tbody>
            {(data?.sources ?? []).map((s) => (
              <tr key={s.key}>
                <td>{s.label}</td>
                <td className="num">{s.rows.toLocaleString()}</td>
                <td className="num">{s.weight}</td>
                <td>
                  {s.stale ? <Tag kind="err">无近期数据 · 已剔除</Tag> : <Tag kind="ok">在更新</Tag>}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
        <p style={{ margin: "12px 0 0", fontSize: 12.5, color: "var(--muted)" }}>
          需求强度 26% · 供给热度 18% · 对标验证 14% · 变现力 14% · 时效 12% · 账号匹配 8% · 风险 8%。
          硬性拦截（已发过 / 同资源冷却 {data?.thresholds.cooldown_days} 天内 / 未换取我方盘链 /
          标题踩红线）永远优先于分数。
        </p>
        <div className="row" style={{ marginTop: 12 }}>
          <span style={{ fontSize: 12, color: "var(--faint)", minWidth: 40 }}>今日配额</span>
          <div style={{ flex: 1 }}>
            <Meter
              value={data?.quota.used ?? 0}
              max={data?.quota.cap || 1}
              color={quotaFull ? "#d4a72c" : undefined}
            />
          </div>
          <span style={{ fontSize: 12, color: "var(--muted)" }}>
            {data?.quota.used ?? 0}/{data?.quota.cap ?? 0}
          </span>
        </div>
      </Card>
    </>
  );
}
