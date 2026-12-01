import { useEffect, useState } from "react";
import { api } from "../api";
import { useAuth } from "../auth";
import { Card, Empty, Loading, Notice, Stat, Tag } from "../components/ui";
import { useFetch } from "../hooks/useFetch";
import type { MpAccount, MpHealth, MpJob, MpReport } from "../types";

type Msg = { kind: "" | "ok" | "warn" | "err"; text: string } | null;

const fmt = (ts?: number | null) =>
  ts ? new Date(ts * 1000).toLocaleString("zh-CN", { hour12: false }) : "-";

const fmtAge = (h?: number | null) => (h == null ? "-" : `${h.toFixed(1)}h`);

const reasonKind = (reason?: string): "ok" | "warn" | "err" | "info" | "" => {
  if (!reason) return "";
  if (reason === "ok") return "ok";
  if (reason === "already_renewed_today" || reason === "not_due"
    || reason === "not_permitted" || reason === "backoff") return "info";
  if (reason === "dead" || reason === "suspended" || reason === "no_fingerprint") return "err";
  return "warn";
};

function LoginModal({
  account,
  onClose,
  onDone,
}: {
  account: MpAccount | null;
  onClose: () => void;
  onDone: () => void;
}) {
  const [name, setName] = useState(account?.name || "");
  const [group, setGroup] = useState(account?.proxy_group || "");
  const [proxy, setProxy] = useState("");
  const [job, setJob] = useState<MpJob | null>(null);
  const [err, setErr] = useState("");
  const [starting, setStarting] = useState(false);

  useEffect(() => {
    if (!job || job.state === "done" || job.state === "error") return;
    const t = setInterval(async () => {
      try {
        const j = await api.mpJob(job.id);
        setJob(j);
        if (j.state === "done" || j.state === "error") onDone();
      } catch {
        /* 轮询失败下一轮继续 */
      }
    }, 2000);
    return () => clearInterval(t);
  }, [job?.id, job?.state, onDone]);

  const start = async () => {
    setStarting(true);
    setErr("");
    try {
      const r = await api.mpLogin({
        account_id: account?.id || 0,
        name,
        group,
        proxy,
        timeout: 600,
        require_permit: true,
      });
      setJob(await api.mpJob(r.job_id));
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e));
    } finally {
      setStarting(false);
    }
  };

  return (
    <div className="mask" onClick={onClose}>
      <div className="modal wide" onClick={(e) => e.stopPropagation()}>
        <div className="modal-head">
          <h3>扫码登录 · {account ? account.label : "新号"}</h3>
          <span className="spacer" />
          <button className="x-btn" onClick={onClose}>×</button>
        </div>
        <div className="modal-body" style={{ padding: 16 }}>
          {!job && (
            <>
              <Notice kind="warn">
                用运营这个公众号的微信扫码；手机确认页务必勾选
                「登录后，免扫码切换我的公众号、服务号、小程序」。
                同微信下若有多个号，手机上要手动选目标号。
              </Notice>
              <div className="field" style={{ marginTop: 12 }}>
                <label>账号名（新号必填，已有号可留空）</label>
                <input value={name} onChange={(e) => setName(e.target.value)} placeholder="如 顺心漫笔" />
              </div>
              <div className="row" style={{ marginTop: 10 }}>
                <div className="field" style={{ flex: 1 }}>
                  <label>代理分组（可选）</label>
                  <input value={group} onChange={(e) => setGroup(e.target.value)} placeholder="如 项目A" />
                </div>
                <div className="field" style={{ flex: 2 }}>
                  <label>单独指定代理（可选，优先于池）</label>
                  <input value={proxy} onChange={(e) => setProxy(e.target.value)} placeholder="socks5://u:p@host:port" />
                </div>
              </div>
              {err && <Notice kind="err">{err}</Notice>}
              <div className="row" style={{ marginTop: 14 }}>
                <button className="btn" onClick={start} disabled={starting}>
                  {starting ? "正在打开登录页…" : "开始扫码"}
                </button>
              </div>
            </>
          )}

          {job && (
            <>
              <div className="row">
                <Tag kind={job.state === "done" ? "ok" : job.state === "error" ? "err" : "info"}>
                  {job.state === "waiting_scan" ? "等待扫码" : job.state}
                </Tag>
                <span className="sub">{job.message}</span>
              </div>
              {job.has_qr && (
                <div style={{ textAlign: "center", margin: "14px 0" }}>
                  <img
                    src={api.mpJobQr(job.id)}
                    alt="登录二维码"
                    style={{ width: 260, maxWidth: "100%", border: "1px solid var(--border)", borderRadius: 8 }}
                  />
                  <div className="sub" style={{ marginTop: 6 }}>
                    二维码约 5 分钟过期；扫码后请立刻在手机上确认
                  </div>
                </div>
              )}
              {job.error && <Notice kind="err">{job.error}</Notice>}
              {job.state === "done" && (
                <Notice kind={Boolean(job.result.permit) ? "ok" : "warn"}>
                  {String(job.result.message || "已登录")}
                  {Boolean(job.result.permit) ? " · permit=1" : " · permit=0（不能自动续期）"}
                </Notice>
              )}
              <div className="sub" style={{ marginTop: 10 }}>任务日志</div>
              <pre style={{ maxHeight: 180, overflow: "auto", fontSize: 11, background: "#fafbfc", padding: 10, borderRadius: 8 }}>
                {job.logs.join("\n")}
              </pre>
            </>
          )}
        </div>
        <div className="modal-foot">
          <button className="btn ghost" onClick={onClose}>关闭</button>
        </div>
      </div>
    </div>
  );
}

function ImportModal({
  onClose,
  onDone,
}: {
  onClose: () => void;
  onDone: () => void;
}) {
  const [cookie, setCookie] = useState("");
  const [name, setName] = useState("");
  const [group, setGroup] = useState("");
  const [proxy, setProxy] = useState("");
  const [dry, setDry] = useState(true);
  const [msg, setMsg] = useState<Msg>(null);
  const [busy, setBusy] = useState(false);

  const submit = async () => {
    setBusy(true);
    setMsg(null);
    try {
      const r = await api.mpImport({
        cookie, name, group, proxy,
        dry_run: dry, require_permit: true,
      });
      setMsg({
        kind: r.permit ? "ok" : "warn",
        text: `${r.message}${r.write_ok ? " · 写可用" : ""}`,
      });
      if (!dry) onDone();
    } catch (e) {
      setMsg({ kind: "err", text: e instanceof Error ? e.message : String(e) });
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="mask" onClick={onClose}>
      <div className="modal wide" onClick={(e) => e.stopPropagation()}>
        <div className="modal-head">
          <h3>导入 Cookie</h3>
          <span className="spacer" />
          <button className="x-btn" onClick={onClose}>×</button>
        </div>
        <div className="modal-body" style={{ padding: 16 }}>
          <Notice kind="warn">
            Cookie 等同账号控制权：只在本机粘贴，不要发群/提交 git。
            需要包含 bizuin/slave_sid/slave_user/ua_id/uuid 等完整字段。
          </Notice>
          <div className="field" style={{ marginTop: 10 }}>
            <label>Cookie</label>
            <textarea
              value={cookie}
              onChange={(e) => setCookie(e.target.value)}
              rows={6}
              placeholder="bizuin=...; slave_sid=...; ..."
              style={{ width: "100%", fontFamily: "monospace", fontSize: 12 }}
            />
          </div>
          <div className="row" style={{ marginTop: 10 }}>
            <div className="field" style={{ flex: 1 }}>
              <label>账号名（可选）</label>
              <input value={name} onChange={(e) => setName(e.target.value)} />
            </div>
            <div className="field" style={{ flex: 1 }}>
              <label>代理分组（可选）</label>
              <input value={group} onChange={(e) => setGroup(e.target.value)} />
            </div>
          </div>
          <div className="row" style={{ marginTop: 10 }}>
            <div className="field" style={{ flex: 2 }}>
              <label>单独指定代理（可选）</label>
              <input value={proxy} onChange={(e) => setProxy(e.target.value)} placeholder="socks5://u:p@host:port" />
            </div>
            <label className="row tight" style={{ alignItems: "center", marginTop: 18 }}>
              <input type="checkbox" checked={dry} onChange={(e) => setDry(e.target.checked)} />
              只验证不写库
            </label>
          </div>
          {msg && <Notice kind={msg.kind}>{msg.text}</Notice>}
          <div className="row" style={{ marginTop: 14 }}>
            <button className="btn" onClick={submit} disabled={busy || !cookie.trim()}>
              {busy ? "处理中…" : dry ? "验证 Cookie" : "导入并验证"}
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}

export default function MpAccounts() {
  const { status: auth } = useAuth();
  const isAdmin = !auth?.user || auth.user.role === "admin";
  const { data, error, loading, reload } = useFetch(
    async () => {
      const [health, accounts, report, scheduler] = await Promise.all([
        api.mpHealth(), api.mpAccounts(14), api.mpReport(14), api.mpScheduler(),
      ]);
      return { health, accounts, report, scheduler };
    },
    [],
  );
  const [msg, setMsg] = useState<Msg>(null);
  const [busy, setBusy] = useState("");
  const [loginFor, setLoginFor] = useState<MpAccount | null | undefined>(undefined);
  const [importOpen, setImportOpen] = useState(false);
  const [tagFilter, setTagFilter] = useState("");
  const [selected, setSelected] = useState<number[]>([]);

  if (loading && !data) return <Loading rows={5} />;
  if (error) return <Notice kind="err">{error}</Notice>;
  if (!data) return <Empty title="还没有 mp 登录态" hint="点右上角「扫码登录」或「导入 Cookie」" />;

  const { health, accounts, report, scheduler } = data;
  const healthData: MpHealth = health;
  const reportData: MpReport = report;

  const act = async (key: string, fn: () => Promise<void>) => {
    setBusy(key);
    setMsg(null);
    try {
      await fn();
      reload();
    } catch (e) {
      setMsg({ kind: "err", text: e instanceof Error ? e.message : String(e) });
    } finally {
      setBusy("");
    }
  };

  const switchOne = (a: MpAccount) => act(`switch-${a.id}`, async () => {
    const r = await api.mpSwitch(a.id, true);
    setMsg({ kind: r.ok ? "ok" : "err", text: `${r.reason}: ${r.text}` });
  });

  const refreshProfile = (a: MpAccount) => {
    if (!confirm(`刷新「${a.label}」的 UA/屏幕/噪声身份？\n\n旧登录指纹会被清空，必须重新扫码登录才能生效。`)) return;
    act(`profile-${a.id}`, async () => {
      const r = await api.mpRefreshProfile({ account_id: a.id });
      setMsg({ kind: "warn", text: r.warning });
    });
  };

  const allTags = Array.from(new Set(
    accounts.items.flatMap((a) => a.tags_list || []),
  )).sort();
  const shown = tagFilter
    ? accounts.items.filter((a) => (a.tags_list || []).includes(tagFilter))
    : accounts.items;

  const toggle = (id: number) => setSelected((prev) =>
    prev.includes(id) ? prev.filter((x) => x !== id) : [...prev, id]);

  const bulk = (body: { enabled?: boolean | null; add_tags?: string; remove_tags?: string }) => {
    if (selected.length === 0) return;
    setBusy("bulk");
    setMsg(null);
    api.mpBulkAccounts(selected, body)
      .then((r) => {
        setMsg({ kind: "ok", text: `已更新 ${r.changed} 个账号` });
        setSelected([]);
        reload();
      })
      .catch((e) => setMsg({ kind: "err", text: e instanceof Error ? e.message : String(e) }))
      .finally(() => setBusy(""));
  };

  const editTags = (a: MpAccount) => {
    const next = prompt(`给「${a.label}」设置标签（逗号分隔）`, a.tags || "");
    if (next === null) return;
    act(`tags-${a.id}`, async () => {
      await api.mpSetTags(a.id, next);
      setMsg({ kind: "ok", text: "标签已保存" });
    });
  };

  // 桌面端：用该号登录态打开公众号后台，手动写稿/发帖
  const openEditor = async (a: MpAccount) => {
    const d = window.desktop;
    if (!d?.openMpEditor) {
      setMsg({ kind: "warn", text: "「进后台发帖」需要在桌面客户端中使用" });
      return;
    }
    setMsg(null);
    try {
      const r = await d.openMpEditor(a.id);
      if (!r.ok) setMsg({ kind: "err", text: r.error || "打开公众号后台失败" });
    } catch (e) {
      setMsg({ kind: "err", text: e instanceof Error ? e.message : String(e) });
    }
  };

  const runScheduler = async () => {    setBusy("scheduler");
    setMsg(null);
    try {
      const r = await api.mpSchedulerRun();
      setMsg({ kind: "ok", text: r.started ? "已开始检查，稍后刷新看结果" : "已有一轮在跑" });
      setTimeout(() => reload(), 2500);
    } catch (e) {
      setMsg({ kind: "err", text: e instanceof Error ? e.message : String(e) });
    } finally {
      setBusy("");
    }
  };

  return (
    <div style={{ display: "grid", gap: 14 }}>
      {msg && <Notice kind={msg.kind}>{msg.text}</Notice>}
      {reportData.accounts.some((x) => x.last?.reason === "no_fingerprint") && (
        <Notice kind="err">
          有账号缺少登录指纹：请重扫或导入后重新登录，不能硬 switch。
        </Notice>
      )}

      <div className="grid-stats">
        <Stat label="mp 账号" value={healthData.accounts.total} accent />
        <Stat label="在用" value={healthData.accounts.enabled} />
        <Stat label="有指纹" value={healthData.accounts.with_fingerprint} />
        <Stat label="有代理" value={healthData.accounts.with_proxy} />
        <Stat label="代理池" value={healthData.proxies.total} />
        <Stat label="失败代理" value={healthData.proxies.counts.failed || 0} />
      </div>

      <Card
        title="自动续期"
        sub={scheduler.note}
        extra={
          <button className="btn ghost sm" disabled={busy === "scheduler"} onClick={runScheduler}>
            {busy === "scheduler" ? "启动中…" : "立即检查"}
          </button>
        }
      >
        <div className="row">
          {scheduler.enabled
            ? <Tag kind="ok">已开启</Tag>
            : <Tag kind="warn">未开启</Tag>}
          {scheduler.running && <Tag kind="info">正在检查</Tag>}
          <span className="sub">每 {scheduler.interval_min} 分钟检查一次</span>
          <span className="sub">上次：{fmt(scheduler.last_finished)}</span>
          <span className="sub">下次：{fmt(scheduler.next_run)}</span>
        </div>
        {scheduler.last_error && <Notice kind="err">{scheduler.last_error}</Notice>}
        {scheduler.last_results.length > 0 && (
          <table style={{ marginTop: 10 }}>
            <thead>
              <tr><th>账号</th><th>结果</th><th>原因</th><th>剩余</th></tr>
            </thead>
            <tbody>
              {scheduler.last_results.map((r) => (
                <tr key={r.account_id}>
                  <td>{r.label}</td>
                  <td>{r.ok ? <Tag kind="ok">成功</Tag> : <Tag kind="warn">跳过/失败</Tag>}</td>
                  <td className="sub">{r.reason} · {r.text}</td>
                  <td className="num">{r.days_left == null ? "-" : `${r.days_left.toFixed(1)} 天`}</td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </Card>

      <div className="row" style={{ justifyContent: "space-between" }}>
        <div className="row tight">
          <span className="sub">标签筛选</span>
          <select value={tagFilter} onChange={(e) => setTagFilter(e.target.value)}>
            <option value="">全部（{accounts.items.length}）</option>
            {allTags.map((t) => (
              <option key={t} value={t}>
                {t}（{accounts.items.filter((a) => (a.tags_list || []).includes(t)).length}）
              </option>
            ))}
          </select>
        </div>
        {selected.length > 0 && (
          <div className="row tight">
            <span className="sub">已选 {selected.length}</span>
            <button className="btn ghost sm" disabled={busy === "bulk"}
              onClick={() => bulk({ enabled: true })}>启用</button>
            <button className="btn ghost sm" disabled={busy === "bulk"}
              onClick={() => bulk({ enabled: false })}>停用</button>
            <button className="btn ghost sm" disabled={busy === "bulk"}
              onClick={() => {
                const t = prompt("给选中账号添加标签（逗号分隔）");
                if (t) bulk({ add_tags: t });
              }}>加标签</button>
            <button className="btn ghost sm" disabled={busy === "bulk"}
              onClick={() => {
                const t = prompt("从选中账号移除标签（逗号分隔）");
                if (t) bulk({ remove_tags: t });
              }}>去标签</button>
            <button className="btn ghost sm" onClick={() => setSelected([])}>取消选择</button>
          </div>
        )}
      </div>

      <Card
        title="账号与续期"
        sub="默认只建草稿 · 自动发表到「自动流水线」开"
        extra={
          <div className="row tight">
            <button className="btn ghost sm" onClick={() => setImportOpen(true)}>导入 Cookie</button>
            <button className="btn sm" onClick={() => setLoginFor(null)}>扫码登录</button>
          </div>
        }
      >
        {accounts.items.length === 0 ? (
          <Empty title="还没有 mp 登录态" hint="扫码登录或导入 Cookie 开始" />
        ) : (
          <table>
            <thead>
              <tr>
                <th style={{ width: 34 }}>
                  <input type="checkbox"
                    checked={shown.length > 0 && shown.every((a) => selected.includes(a.id))}
                    onChange={(e) => setSelected(e.target.checked ? shown.map((a) => a.id) : [])} />
                </th>
                <th>号</th><th>状态</th><th>续期</th><th>指纹 / UA</th>
                <th>代理 / 组</th><th>最近</th><th>下一步</th><th>操作</th>
              </tr>
            </thead>
            <tbody>
              {shown.map((a) => {
                const last = a.last;
                // ★ 探测结果读 last_probe：last 可能是退避行（没发过请求，
                //   permit/write_ok 是默认 False），拿它渲染就会在退避期
                //   显示成"permit=0 / 写不可用"的假故障（2026-11-24 实测）。
                const probe = a.last_probe ?? last;
                const permit = probe?.permit === 1;
                const write = probe?.write_ok === 1;
                const backingOff = last?.reason === "backoff";
                return (
                  <tr key={a.id}>
                    <td>
                      <input type="checkbox" checked={selected.includes(a.id)}
                        onChange={() => toggle(a.id)} />
                    </td>
                    <td>
                      <b>{a.label}</b>
                      <div className="sub">id={a.id} · bizuin={a.bizuin}</div>
                      {!a.nickname && <div className="sub">别名：{a.name}</div>}
                      <div className="row tight" style={{ marginTop: 4 }}>
                        {(a.tags_list || []).map((t) => <Tag key={t} kind="plain">{t}</Tag>)}
                        <button className="btn ghost sm" style={{ height: 22, padding: "0 6px" }}
                          onClick={() => editTags(a)}>标签</button>
                      </div>
                    </td>
                    <td>
                      <div className="row tight">
                        {a.enabled ? <Tag kind="ok">在用</Tag> : <Tag kind="err">停用</Tag>}
                        {a.renew_owner === "haoxu" && <Tag kind="info">号续归属</Tag>}
                      </div>
                    </td>
                    <td>
                      <div className="row tight">
                        {permit ? <Tag kind="ok">permit=1</Tag> : <Tag kind="warn">permit=0</Tag>}
                        {write ? <Tag kind="ok">写可用</Tag> : <Tag kind="warn">写不可用</Tag>}
                        {backingOff && <Tag kind="info">退避中</Tag>}
                      </div>
                      {probe && (
                        <div className="sub">
                          {probe.switched ? "本次已 switch" : "本次未 switch"}
                          {" · "}{fmtAge(probe.age_h)}
                          {backingOff && "（上次探测）"}
                        </div>
                      )}
                    </td>
                    <td>
                      <div className="row tight">
                        {a.has_fingerprint ? <Tag kind="ok">指纹</Tag> : <Tag kind="err">无指纹</Tag>}
                        <span className="sub">
                          {a.ua ? a.ua.split("Chrome/").pop()?.split(" ")[0] : "全局 UA"}
                        </span>
                      </div>
                      <div className="sub">
                        {a.profile.viewport} · CPU {a.profile.hardware_concurrency ?? "?"}
                        {" · "}{a.profile.device_memory ?? "?"}GB
                      </div>
                    </td>
                    <td>
                      <div className="sub">{a.proxy || "本机 IP"}</div>
                      <div className="sub">组：{a.proxy_group || "-"}</div>
                    </td>
                    <td>
                      {last ? (
                        <>
                          <Tag kind={reasonKind(last.reason)}>{last.reason || "ok"}</Tag>
                          <div className="sub">{fmt(last.created_at)}</div>
                        </>
                      ) : <span className="sub">无流水</span>}
                    </td>
                    <td className="sub" style={{ maxWidth: 220 }}>{a.next_action || "-"}</td>
                    <td>
                      <div className="row tight">
                        <button className="btn ghost sm" onClick={() => openEditor(a)}>
                          进后台发帖
                        </button>
                        <button className="btn ghost sm" disabled={busy === `switch-${a.id}`}
                          onClick={() => switchOne(a)}>
                          {busy === `switch-${a.id}` ? "…" : "续期"}
                        </button>
                        <button className="btn ghost sm" onClick={() => setLoginFor(a)}>重登</button>
                        <button className="btn ghost sm" disabled={busy === `profile-${a.id}`}
                          onClick={() => refreshProfile(a)}>
                          刷新身份
                        </button>
                        <button className="btn ghost sm"
                          onClick={() => act(`enable-${a.id}`, async () => {
                            await api.mpEnable(a.id, !a.enabled);
                          })}>
                          {a.enabled ? "停用" : "启用"}
                        </button>
                        {isAdmin && (
                          <button className="btn danger sm"
                            onClick={() => {
                              if (!confirm(`删除「${a.label}」的登录态？历史成稿保留。`)) return;
                              act(`del-${a.id}`, async () => { await api.mpDelete(a.id); });
                            }}>
                            删除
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

      {loginFor !== undefined && (
        <LoginModal
          account={loginFor}
          onClose={() => setLoginFor(undefined)}
          onDone={reload}
        />
      )}
      {importOpen && (
        <ImportModal onClose={() => setImportOpen(false)} onDone={reload} />
      )}
    </div>
  );
}
