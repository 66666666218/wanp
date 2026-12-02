import { useState } from "react";
import { api } from "../api";
import { useFetch } from "../hooks/useFetch";
import { useAccount } from "../hooks/useAccount";
import { useJob } from "../hooks/useJobs";
import { Card, Empty, Loading, Notice, Stat, Tag } from "../components/ui";
import type { MergeBatch, PublishSchedule } from "../types";

const fmt = (ts?: number | null) =>
  ts ? new Date(ts * 1000).toLocaleString("zh-CN", { hour12: false }) : "—";

const STATUS_TAG: Record<string, { k: "" | "ok" | "warn" | "err" | "info" | "plain"; t: string }> = {
  pending: { k: "info", t: "等待执行" },
  running: { k: "warn", t: "执行中" },
  sent: { k: "ok", t: "已发出" },
  failed: { k: "err", t: "未发出" },
  unknown: { k: "err", t: "结果未知" },
  canceled: { k: "plain", t: "已取消" },
};

const MODE_TAG: Record<string, string> = { publish: "发表", mass: "群发" };

const MERGE_TAG: Record<string, { k: "" | "ok" | "warn" | "err" | "info" | "plain"; t: string }> = {
  pending: { k: "info", t: "待合并" },
  merged: { k: "warn", t: "已合并(未排定时)" },
  scheduled: { k: "ok", t: "已排定时" },
  sent: { k: "ok", t: "已发出" },
  failed: { k: "err", t: "失败" },
  unknown: { k: "err", t: "结果未知" },
  skipped: { k: "plain", t: "跳过" },
};

function Result({ item }: { item: PublishSchedule }) {
  const st = STATUS_TAG[item.status] || { k: "" as const, t: item.status };
  return (
    <td>
      <Tag kind={st.k}>{st.t}</Tag>
      {item.clicked && <span title="点击前已写入提交标记，不能重复执行"><Tag kind="warn">已标记提交</Tag></span>}
      {item.status === "unknown" && (
        <div style={{ fontSize: 11.5, color: "var(--danger)", marginTop: 4 }}>
          去公众号后台核对是否已发出，<b>不要直接重发</b>
        </div>
      )}
      {item.last_error && (
        <div style={{ fontSize: 11.5, color: "var(--muted)", marginTop: 4 }}
          title={item.last_error}>
          {item.last_error.slice(0, 120)}
        </div>
      )}
    </td>
  );
}

function MergeRow({ it }: { it: MergeBatch }) {
  const st = MERGE_TAG[it.status] || { k: "plain" as const, t: it.status };
  return (
    <tr>
      <td className="num">{it.id}</td>
      <td>{it.merge_date}</td>
      <td className="num">号 {it.account_id}</td>
      <td className="num">{it.item_count}</td>
      <td>
        <div className="t-sub truncate" title={it.titles.join(" / ")}>
          {it.titles.length ? it.titles.join(" / ") : "（无标题快照）"}
        </div>
        <div className="t-sub">
          多图文 {it.merged_appmsgid || "—"}
          {it.schedule_id ? ` · 定时 ${it.schedule_id}` : ""}
        </div>
      </td>
      <td>
        <Tag kind={st.k}>{st.t}</Tag>
        {it.error && (
          <div style={{ fontSize: 11.5, color: "var(--danger)", marginTop: 4 }} title={it.error}>
            {it.error.slice(0, 120)}
          </div>
        )}
      </td>
    </tr>
  );
}

function MergeCard() {
  const { currentId } = useAccount();
  const { job, refresh } = useJob();
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState("");
  const [err, setErr] = useState("");

  const st = useFetch(api.publishMergeStatus, []);
  const list = useFetch(() => api.publishMergeBatches("", "", 30), []);
  const status = st.data;
  const items = list.data?.items ?? [];

  const running = job?.kind === "merge_today" && (job.state === "running" || job.state === "queued");
  const finished = job?.kind === "merge_today" && job.state === "done";

  const tagUntagged = async () => {
    const ids = (status?.untagged_accounts || []).map((a) => a.id);
    if (!ids.length) return;
    setBusy(true);
    setErr("");
    setMsg("");
    try {
      await api.mpBulkAccounts(ids, { add_tags: "全自动发表" });
      setMsg(`已给 ${ids.length} 个号加上「全自动发表」标签`);
      st.reload();
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  const run = async (dryRun: boolean) => {
    if (!dryRun) {
      const ok = window.confirm(
        "立即合并会做三件**不可逆**的事：\n\n" +
        "① 把该号前 N 篇草稿合成一条多图文草稿\n" +
        "② 删掉被合并的原单篇草稿\n" +
        `③ 排一条到点自动${
          status?.mode === "mass" ? "群发（推全部粉丝，消耗每月额度）" : "发表"
        }的定时任务\n\n` +
        `范围：${currentId ? `号 ${currentId}` : "全部启用号"}\n\n确定现在合并？`,
      );
      if (!ok) return;
    }
    setBusy(true);
    setErr("");
    setMsg("");
    try {
      const r = await api.runPublishMerge({
        account_id: currentId ?? 0,
        dry_run: dryRun,
      });
      setMsg(`${dryRun ? "预演" : "合并"}任务已提交（${r.job_id}），进度看右下角浮层`);
      refresh();
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  return (
    <Card
      title="每日自动合并（多图文）"
      sub={`把各号当天产出的多篇草稿合成一条多图文，到点自动${
        status?.mode === "mass" ? "群发" : "发表"
      } —— 默认关闭`}
      extra={
        <button className="btn ghost sm" disabled={st.loading}
          onClick={() => { st.reload(); list.reload(); }}>
          {st.loading ? "加载中…" : "刷新"}
        </button>
      }
    >
      {err && <Notice kind="err">{err}</Notice>}
      {msg && <Notice kind="ok">{msg}</Notice>}
      {st.loading && !status && <Loading rows={3} />}
      {st.error && <Notice kind="err">{st.error}</Notice>}
      {status && (
        <>
          <div className="row" style={{ marginBottom: 12 }}>
            <Tag kind={status.enabled ? "ok" : "plain"}>
              自动合并 {status.enabled ? "已开启" : "关闭"}
            </Tag>
            <Tag kind={status.mode === "mass" ? "err" : "info"}>
              {status.mode === "mass" ? "群发" : "发表"}
            </Tag>
            <Tag kind="plain">每天 {status.merge_at} 合并 → {status.send_at} 发出</Tag>
            <Tag kind="plain">每号最多 {status.merge_max} 篇 · 只取最近 {status.merge_window_days} 天</Tag>
            <Tag kind={status.notify_first ? "warn" : "plain"}>
              首条{status.notify_first ? "带" : "不带"}「群发通知」
            </Tag>
            <Tag kind={status.thread_alive ? "ok" : "plain"}>
              线程 {status.thread_alive ? "运行中" : "未运行"}
            </Tag>
          </div>

          <div className="row" style={{ marginBottom: 12 }}>
            <Stat label="今日批次" value={status.stats.accounts ?? 0} />
            <Stat label="已排定时" value={status.stats.scheduled ?? 0} />
            <Stat label="已发出" value={status.stats.sent ?? 0} />
            <Stat label="仅合并" value={status.stats.merged ?? 0} />
            <Stat label="失败" value={status.stats.failed ?? 0} accent={(status.stats.failed ?? 0) > 0} />
            <Stat label="今日合并篇数" value={status.stats.items ?? 0} unit="篇" />
          </div>

          {!status.enabled && (
            <Notice kind="warn">
              每日自动合并<b>未开启</b>：合并线程不存在。需要同时满足
              <code>PUBLISH_AUTO_MERGE=1</code> 与 <code>WX_ALLOW_FREEPUBLISH=1</code>。
              {" "}到「自动流水线」页可一键打开这两项（立即生效、无需重启）。
            </Notice>
          )}

          {status.untagged_accounts?.length > 0 && (
            <Notice kind="warn">
              有 <b>{status.untagged_accounts.length}</b> 个启用号没打
              「<b>全自动发表</b>」标签，<b>不会进自动合并</b>：
              {status.untagged_accounts.map((a) => ` ${a.name}（id=${a.id}）`).join("，")}。
              <div className="row tight" style={{ marginTop: 8 }}>
                <button className="btn sm" disabled={busy} onClick={tagUntagged}>
                  一键给这 {status.untagged_accounts.length} 个号加标
                </button>
              </div>
            </Notice>
          )}

          <Notice kind="err">
            合并会把当天该号的前 <b>{status.merge_max}</b> 篇合成一条多图文草稿，
            <b>并删除被合并的原单篇草稿</b>（不可逆）。超出 {status.merge_max} 篇的留到次日。
            每号每天只合并一次。
          </Notice>

          {status.mode === "mass" && (
            <Notice kind="err">
              自动合并已配置为<b>群发</b>：到点会把合并稿推给全部粉丝；
              每号每天只允许一次群发，频率以账号实际权限为准。
            </Notice>
          )}

          {status.last_error && <Notice kind="err">上一轮合并异常：{status.last_error}</Notice>}

          <div className="row tight" style={{ margin: "10px 0 14px" }}>
            <button className="btn ghost sm" disabled={!status.enabled || busy || running}
              title={status.enabled ? "只列出将合并哪些篇，不建草稿、不删稿" : "自动合并未开启"}
              onClick={() => run(true)}>
              预演（只看不合并）
            </button>
            <button className="btn danger sm" disabled={!status.enabled || busy || running}
              title={status.enabled ? "真的合并并排定时" : "自动合并未开启"}
              onClick={() => run(false)}>
              {running ? "合并中…" : "立即合并今天的"}
            </button>
            {running && <Tag kind="warn">{job?.message || "执行中"}</Tag>}
            {finished && !running && <Tag kind="ok">上一次合并已完成</Tag>}
          </div>

          {status.last_results.length > 0 && (
            <div style={{ marginBottom: 12 }}>
              {status.last_results.map((r) => (
                <div key={`${r.account_id}-${r.date || ""}`} className="t-sub" style={{ lineHeight: 1.8 }}>
                  号 {r.account_id}{r.account_name ? `（${r.account_name}）` : ""}：
                  {r.status} · {r.message || "—"}
                  {r.errors.length > 0 && (
                    <span style={{ color: "var(--danger)" }}> · {r.errors.join("；").slice(0, 160)}</span>
                  )}
                </div>
              ))}
            </div>
          )}
        </>
      )}

      {list.error && <Notice kind="err">{list.error}</Notice>}
      {list.loading && items.length === 0 && <Loading rows={3} />}
      {!list.loading && items.length === 0 && (
        <Empty title="还没有合并批次"
          hint="开启后每天到点自动合并；也可以点上面的「预演」看看今天会合并哪些篇" />
      )}
      {items.length > 0 && (
        <table>
          <thead>
            <tr>
              <th style={{ width: 52 }}>#</th>
              <th style={{ width: 100 }}>日期</th>
              <th style={{ width: 70 }}>号</th>
              <th style={{ width: 60 }}>篇数</th>
              <th>合并内容</th>
              <th style={{ width: 180 }}>状态</th>
            </tr>
          </thead>
          <tbody>
            {items.map((it) => <MergeRow key={it.id} it={it} />)}
          </tbody>
        </table>
      )}
    </Card>
  );
}

export default function Publish() {
  const { currentId } = useAccount();
  const [statusFilter, setStatusFilter] = useState("");
  const [busy, setBusy] = useState(0);
  const [msg, setMsg] = useState("");
  const [err, setErr] = useState("");

  const st = useFetch(api.publishStatus, []);
  const list = useFetch(
    () => api.publishSchedules(statusFilter, currentId),
    [statusFilter, currentId],
  );

  const status = st.data;
  const items = list.data?.items ?? [];

  const act = async (id: number, fn: () => Promise<unknown>, okMsg: (r: unknown) => string) => {
    setBusy(id);
    setErr("");
    setMsg("");
    try {
      const r = await fn();
      setMsg(okMsg(r));
      await Promise.all([st.reload(), list.reload()]);
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(0);
    }
  };

  const runNow = (it: PublishSchedule) => {
    const ok = window.confirm(
      `立即执行会**真的把文章发出去**（${MODE_TAG[it.mode] || it.mode}）。\n\n` +
      `标题：${it.title || it.appmsgid}\n` +
      "只有确定未点击且可重试的失败才会自动重试；结果未知请到公众号后台核对，勿直接重发。\n\n确定现在执行？",
    );
    if (!ok) return;
    act(it.id, () => api.runPublishNow(it.id), (r) => {
      const v = (r as { verdict?: string }).verdict || "";
      return `任务 ${it.id} 执行完毕：${
        v === "sent" ? "已发出" : v === "unknown" ? "结果未知（去后台核对，勿重发）" :
          v === "blocked" ? "被拦截（查看任务状态）" : "未完成"
      }`;
    });
  };

  const cancel = (it: PublishSchedule) => {
    if (!window.confirm(`取消定时任务 ${it.id}？`)) return;
    act(it.id, () => api.cancelPublishSchedule(it.id), () => `已取消任务 ${it.id}`);
  };

  return (
    <>
      {err && <Notice kind="err">{err}</Notice>}
      {msg && <Notice kind="ok">{msg}</Notice>}

      <Card
        title="定时发表"
        sub="到点自动点公众号后台的「发表」或「群发」—— 默认关闭"
        extra={
          <div className="row tight">
            <select value={statusFilter} onChange={(e) => setStatusFilter(e.target.value)}
              style={{ height: 28, fontSize: 12.5 }} title="按状态过滤">
              <option value="">全部状态</option>
              <option value="pending">等待执行</option>
              <option value="running">执行中</option>
              <option value="sent">已发出</option>
              <option value="failed">未发出</option>
              <option value="unknown">结果未知</option>
              <option value="canceled">已取消</option>
            </select>
            <button className="btn ghost sm" disabled={st.loading}
              onClick={() => { st.reload(); list.reload(); }}>
              {st.loading ? "加载中…" : "刷新"}
            </button>
          </div>
        }
      >
        {st.loading && !status && <Loading rows={3} />}
        {st.error && <Notice kind="err">{st.error}</Notice>}
        {status && (
          <>
            <div className="row" style={{ marginBottom: 12 }}>
              <Tag kind={status.allow_freepublish ? "ok" : "warn"}>
                总开关 WX_ALLOW_FREEPUBLISH {status.allow_freepublish ? "已开" : "关闭"}
              </Tag>
              <Tag kind={status.allow_mass ? "err" : "plain"}>
                群发开关 PUBLISH_ALLOW_MASS {status.allow_mass ? "已开" : "关闭"}
              </Tag>
              <Tag kind={status.thread_alive ? "ok" : "plain"}>
                调度线程 {status.thread_alive ? "运行中" : "未运行"}
              </Tag>
              <Tag kind="plain">每 {status.scan_sec}s 扫一次 · 最多重试 {status.max_attempts} 次</Tag>
            </div>

            <div className="row" style={{ marginBottom: 12 }}>
              <Stat label="等待执行" value={status.stats.pending ?? 0} />
              <Stat label="已发出" value={status.stats.sent ?? 0} />
              <Stat label="未发出" value={status.stats.failed ?? 0} />
              <Stat label="结果未知" value={status.stats.unknown ?? 0} accent={(status.stats.unknown ?? 0) > 0} />
              <Stat label="累计已群发" value={status.stats.mass_sent ?? 0} unit="篇（非本月额度）" />
            </div>

            {!status.enabled && (
              <Notice kind="warn">
                自动发表<b>未开启</b>：调度线程不存在，所有建任务接口都会拒绝。
                确认要让本机自动发文后，把 <code>.env</code> 里的
                <code>WX_ALLOW_FREEPUBLISH</code> 设为 <code>1</code> 并重启服务。
                {" "}{status.note}
              </Notice>
            )}
            {status.enabled && !status.allow_mass && (
              <Notice>
                群发<b>未开启</b>：只能建「发表」任务。群发会推给全部粉丝，
                每号每天一次（以账号实际权限为准）；确需开启再设 <code>PUBLISH_ALLOW_MASS=1</code>，
                且每条任务仍要单独勾选确认。
              </Notice>
            )}
            {status.last_error && <Notice kind="err">上一轮调度异常：{status.last_error}</Notice>}
          </>
        )}

        {list.error && <Notice kind="err">{list.error}</Notice>}
        {list.loading && items.length === 0 && <Loading rows={4} />}
        {!list.loading && items.length === 0 && (
          <Empty title="还没有定时任务"
            hint="到「成稿管理」找到已投草稿的版本，点「定时发表」建一条" />
        )}

        {items.length > 0 && (
          <table>
            <thead>
              <tr>
                <th style={{ width: 52 }}>#</th>
                <th style={{ width: 82 }}>模式</th>
                <th>标题</th>
                <th style={{ width: 152 }}>到点</th>
                <th style={{ width: 210 }}>状态</th>
                <th style={{ width: 150 }}>操作</th>
              </tr>
            </thead>
            <tbody>
              {items.map((it) => {
                const pending = it.status === "pending";
                return (
                  <tr key={it.id}>
                    <td className="num">{it.id}</td>
                    <td>
                      <Tag kind={it.mode === "mass" ? "err" : "info"}>
                        {MODE_TAG[it.mode] || it.mode}
                      </Tag>
                    </td>
                    <td>
                      <div className="t-title truncate">{it.title || "（无标题快照）"}</div>
                      <div className="t-sub">
                        草稿 {it.appmsgid}
                        {it.account_id ? ` · 号 ${it.account_id}` : ""}
                        {it.attempts > 0 ? ` · 试过 ${it.attempts} 次` : ""}
                        {it.sent_at > 0 ? ` · 发出于 ${fmt(it.sent_at)}` : ""}
                      </div>
                    </td>
                    <td className="num">{fmt(it.due_at)}</td>
                    <Result item={it} />
                    <td>
                      <div className="row tight">
                        {!it.clicked && (pending || it.status === "failed") && (
                          <button className="btn danger sm" disabled={busy === it.id || !status?.enabled}
                            title={status?.enabled ? "立刻真的发出去" : "总开关关闭，不能执行"}
                            onClick={() => runNow(it)}>
                            立即执行
                          </button>
                        )}
                        {pending && (
                          <button className="btn ghost sm" disabled={busy === it.id}
                            onClick={() => cancel(it)}>
                            取消
                          </button>
                        )}
                      </div>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        )}
      </Card>

      <MergeCard />

      <Card title="这条链路怎么保证不重复发文" sub="比准时更重要的是幂等">
        <ul style={{ margin: 0, paddingLeft: 18, lineHeight: 1.9, fontSize: 13 }}>
          <li>点提交<b>之前</b>先落库「已点过」；此后无论结果如何都<b>永不自动重试</b>。</li>
          <li>进程崩溃遗留的「执行中」任务一律标为「结果未知」转人工，宁可少发一篇也不重发。</li>
          <li>只有「还没点提交就失败」的任务才会按 5 分钟 × 次数退避重试，上限 {status?.max_attempts ?? 3} 次。</li>
          <li>建任务时会核对草稿仍在草稿箱、标题没被人工改过；不一致直接拒绝。</li>
          <li>每条结果都会写告警中心与审计日志，配了 webhook 还会推飞书/ServerChan。</li>
        </ul>
      </Card>
    </>
  );
}
