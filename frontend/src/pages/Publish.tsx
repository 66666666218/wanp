import { useState } from "react";
import { api } from "../api";
import { useFetch } from "../hooks/useFetch";
import { useAccount } from "../hooks/useAccount";
import { Card, Empty, Loading, Notice, Stat, Tag } from "../components/ui";
import type { PublishSchedule } from "../types";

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

function Result({ item }: { item: PublishSchedule }) {
  const st = STATUS_TAG[item.status] || { k: "" as const, t: item.status };
  return (
    <td>
      <Tag kind={st.k}>{st.t}</Tag>
      {item.clicked && <span title="已点过提交按钮，不会再自动重试"><Tag kind="warn">已点提交</Tag></span>}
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
      "执行后不管成功与否都不会自动重发；如果结果未知，需要你去公众号后台人工核对。\n\n确定现在执行？",
    );
    if (!ok) return;
    act(it.id, () => api.runPublishNow(it.id), (r) => {
      const v = (r as { verdict?: string }).verdict || "";
      return `任务 ${it.id} 执行完毕：${
        v === "sent" ? "已发出" : v === "unknown" ? "结果未知（去后台核对，勿重发）" : "未发出"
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
                群发<b>未开启</b>：只能建「发表」任务。群发会推给全部粉丝并消耗订阅号每月 4 次额度，
                确需开启再设 <code>PUBLISH_ALLOW_MASS=1</code>，且每条任务仍要单独勾选确认。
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
                        {it.status !== "sent" && it.status !== "running" && (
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
