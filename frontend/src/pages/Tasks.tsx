import { useState } from "react";
import { api } from "../api";
import { useFetch } from "../hooks/useFetch";
import { useJob } from "../hooks/useJobs";
import { useAccount } from "../hooks/useAccount";
import { Card, Empty, Loading, Notice, Tag } from "../components/ui";
import type { TaskGroup, TaskVariant } from "../types";

const LEVEL_TAG: Record<string, { k: "" | "ok" | "warn" | "err"; t: string }> = {
  safe: { k: "ok", t: "原创度安全" },
  review: { k: "warn", t: "待复核" },
  risk: { k: "err", t: "撞车风险" },
};

function PreviewModal({
  aid,
  variant,
  title,
  onClose,
}: {
  aid: number;
  variant: number;
  title: string;
  onClose: () => void;
}) {
  return (
    <div className="mask" onClick={onClose}>
      <div className="modal" onClick={(e) => e.stopPropagation()}>
        <div className="modal-head">
          <h3>手机预览 · v{variant}</h3>
          <span style={{ fontSize: 12, color: "var(--faint)", maxWidth: 200, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
            {title}
          </span>
          <span className="spacer" />
          <a className="btn ghost sm" href={`/api/preview/${aid}/${variant}`} target="_blank" rel="noreferrer">
            新窗口
          </a>
          <button className="x-btn" onClick={onClose}>×</button>
        </div>
        <div className="modal-body">
          <iframe className="phone-frame" src={`/api/preview/${aid}/${variant}`}
                  sandbox="" referrerPolicy="no-referrer" title="预览" />
        </div>
      </div>
    </div>
  );
}

/** datetime-local 给的是 `YYYY-MM-DDTHH:mm`，后端只认空格分隔 */
const toAt = (v: string) => (v ? v.replace("T", " ") : "");

function PublishModal({
  v,
  title,
  enabled,
  allowMass,
  onClose,
  onDone,
}: {
  v: TaskVariant;
  title: string;
  enabled: boolean;
  allowMass: boolean;
  onClose: () => void;
  onDone: (msg: string) => void;
}) {
  const [mode, setMode] = useState<"publish" | "mass">("publish");
  const [at, setAt] = useState(() => {
    // 默认 10 分钟后
    const d = new Date(Date.now() + 10 * 60 * 1000);
    const p = (n: number) => String(n).padStart(2, "0");
    return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}T${p(d.getHours())}:${p(d.getMinutes())}`;
  });
  const [confirmMass, setConfirmMass] = useState(false);
  const [notify, setNotify] = useState(false);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState("");

  const submit = async () => {
    setBusy(true);
    setErr("");
    try {
      const r = await api.createPublishSchedule({
        account_id: v.account_id,
        appmsgid: v.draft_media_id,
        mode,
        at: toAt(at),
        task_id: v.id,
        confirm_mass: mode === "mass" && confirmMass,
        notify: mode === "publish" && notify,
      });
      onDone(`已建定时：${r.title || title} · ${
        new Date(r.due_at * 1000).toLocaleString("zh-CN", { hour12: false })
      } ${mode === "mass" ? "群发" : "发表"}`);
      onClose();
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  const blocked = !enabled || (mode === "mass" && (!allowMass || !confirmMass));

  return (
    <div className="mask" onClick={onClose}>
      <div className="modal" onClick={(e) => e.stopPropagation()}>
        <div className="modal-head">
          <h3>定时发表 · v{v.variant_no}</h3>
          <span className="spacer" />
          <button className="x-btn" onClick={onClose}>×</button>
        </div>
        <div className="modal-body" style={{ padding: 16, display: "grid", gap: 14 }}>
          <div className="t-sub" style={{ fontSize: 12.5 }}>
            草稿 {v.draft_media_id} · {title}
          </div>

          {!enabled && (
            <Notice kind="warn">
              自动发表未开启（<code>WX_ALLOW_FREEPUBLISH=0</code>），建任务会被后端拒绝。
              确认要开后改 <code>.env</code> 并重启。
            </Notice>
          )}

          <div className="field">
            <label>方式</label>
            <div className="row tight">
              <label className="row tight" style={{ fontSize: 13 }}>
                <input type="radio" checked={mode === "publish"}
                  onChange={() => setMode("publish")} />
                发表（进推荐流，不推粉丝）
              </label>
              <label className="row tight" style={{ fontSize: 13 }}
                title={allowMass ? "推给全部粉丝，每号每天一次（以账号实际权限为准）" : "PUBLISH_ALLOW_MASS=0，未开启"}>
                <input type="radio" checked={mode === "mass"} disabled={!allowMass}
                  onChange={() => setMode("mass")} />
                群发{allowMass ? "" : "（未开启）"}
              </label>
            </div>
          </div>

          <div className="field">
            <label>到点时间</label>
            <input type="datetime-local" value={at} onChange={(e) => setAt(e.target.value)}
              style={{ height: 32, fontSize: 13 }} />
          </div>

          {mode === "publish" && (
            <label className="row tight" style={{ fontSize: 13 }}
              title="发表确认窗里勾上「群发通知」；控件找不到时不会阻断发表">
              <input type="checkbox" checked={notify}
                onChange={(e) => setNotify(e.target.checked)} />
              发表时勾「群发通知」（给粉丝推一条提醒）
            </label>
          )}

          {mode === "mass" && (
            <>
              <Notice kind="warn">
                群发会<b>推送给全部粉丝</b>，每号每天只允许一次（以账号实际权限为准），
                且<b>无法撤回</b>。
              </Notice>
              <label className="row tight" style={{ fontSize: 13 }}>
                <input type="checkbox" checked={confirmMass}
                  onChange={(e) => setConfirmMass(e.target.checked)} />
                我确认这篇文章要群发给全部粉丝
              </label>
            </>
          )}

          {err && <Notice kind="err">{err}</Notice>}
        </div>
        <div className="modal-foot">
          <button className="btn ghost sm" onClick={onClose}>取消</button>
          <button className="btn sm" disabled={busy || blocked} onClick={submit}
            title={!enabled ? "自动发表未开启" : mode === "mass" && !confirmMass ? "先勾选确认" : undefined}>
            {busy ? "创建中…" : "建定时任务"}
          </button>
        </div>
      </div>
    </div>
  );
}

function VariantRow({
  v,
  onPick,
  onPush,
  onPreview,
  onSchedule,
  canSchedule,
  busy,
}: {
  v: TaskVariant;
  onPick: () => void;
  onPush: () => void;
  onPreview: () => void;
  onSchedule: () => void;
  canSchedule: boolean;
  busy: boolean;
}) {
  const lv = LEVEL_TAG[v.orig_level] || { k: "" as const, t: v.orig_level || "未评级" };
  const comp = v.compliance || "clean";
  // 链接归属: 正文里必须是我方网盘链接。有别人的 → 硬拦; 一条都没有 → 提醒但放行
  // (养号稿本来就不带链接, 所以只在资源稿上判)
  const link = v.link;
  const linkBad = !!link && link.foreign > 0;
  const linkEmpty = !!link && v.kind !== "nurture" && link.foreign === 0 && link.mine === 0;

  return (
    <tr>
      <td>
        <div className="row tight">
          <b style={{ fontVariantNumeric: "tabular-nums" }}>v{v.variant_no}</b>
          {v.picked && <Tag kind="ok">已选定</Tag>}
          {v.status === "drafted" && <Tag kind="info">已投草稿</Tag>}
          {v.status === "dup" && <Tag kind="err">撞车作废</Tag>}
          {linkBad && <Tag kind="err">链接非我方</Tag>}
          {linkEmpty && <Tag kind="warn">无我方链接</Tag>}
          {(v.facts?.length > 0 || v.facts_missing?.length > 0) && (
            <span title={[...(v.facts || []), ...(v.facts_missing || [])].join("、")}>
              <Tag kind="warn">事实待核</Tag>
            </span>
          )}
          {v.pushed_accounts?.length > 1 && (
            <Tag kind="warn">已投 {v.pushed_accounts.length} 个号</Tag>
          )}
        </div>
      </td>
      <td style={{ fontSize: 12.5, color: "var(--muted)" }}>{v.style}</td>
      <td style={{ fontSize: 12.5, color: "var(--muted)" }}>{v.theme || "—"}</td>
      <td className="num">{v.word_count}</td>
      <td className="num">{v.image_count}</td>
      <td title={`原文基准 ${v.src_chars || 0} 字 / ${v.src_kind || "未知来源"}`}>
        <div className="row tight">
          <span className="num" style={{ minWidth: 24 }}>{v.orig_score}</span>
          <Tag kind={lv.k}>{lv.t}</Tag>
        </div>
      </td>
      <td>
        {comp === "clean" && <Tag kind="ok">合规</Tag>}
        {comp === "warn" && <Tag kind="warn">极限词</Tag>}
        {comp === "block" && <Tag kind="err">红线</Tag>}
        {v.dup ? (
          <div style={{ fontSize: 11.5, color: "var(--danger)", marginTop: 3 }} title={v.dup}>
            撞车 {v.dup}
          </div>
        ) : null}
      </td>
      <td>
        <div className="row tight">
          <button className="btn ghost sm" onClick={onPreview} disabled={!v.has_html}>预览</button>
          <button className="btn ghost sm" onClick={onPick} disabled={busy || v.picked}>选这版</button>
          <button
            className="btn sm"
            onClick={onPush}
            disabled={busy || !v.has_html || v.status === "drafted" || comp === "block"
              || v.status === "dup" || linkBad}
            title={
              v.status === "dup" ? "这一版和已出过的稿撞车，已作废，不能再投" :
              comp === "block" ? "命中合规红线，不能投" :
              linkBad ? (link?.note || "正文里有不是你的网盘链接，投出去等于给别人引流") :
              linkEmpty ? (link?.note || "正文里没有我方网盘链接") : undefined
            }
          >
            投草稿
          </button>
          <button
            className="btn line sm"
            onClick={onSchedule}
            disabled={!canSchedule || !v.draft_media_id || v.status !== "drafted" || !!v.dup}
            title={
              !v.draft_media_id ? "先「投草稿」，草稿进箱后才能定时发表" :
              v.status !== "drafted" ? "这条还没投进草稿箱" :
              !canSchedule ? "自动发表未开启（WX_ALLOW_FREEPUBLISH=0）" :
              "到点自动点公众号后台的发表/群发按钮"
            }
          >
            定时发表
          </button>
          {v.md_url && (
            <a className="btn ghost sm" href={v.md_url} target="_blank" rel="noreferrer">md</a>
          )}
        </div>
        {link && link.note && (
          <div
            style={{
              fontSize: 11.5,
              marginTop: 4,
              color: linkBad ? "var(--danger)" : linkEmpty ? "var(--muted)" : "var(--ok, #2a7)",
            }}
          >
            {link.note}
          </div>
        )}
        {v.error && <div style={{ fontSize: 11.5, color: "var(--danger)", marginTop: 4 }}>{v.error.slice(0, 120)}</div>}
      </td>
    </tr>
  );
}

export default function Tasks() {
  const [open, setOpen] = useState<Set<number>>(new Set());
  const [preview, setPreview] = useState<{ aid: number; v: number; title: string } | null>(null);
  const [sched, setSched] = useState<{ v: TaskVariant; title: string } | null>(null);
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState("");
  const [err, setErr] = useState("");
  const { refresh } = useJob();
  const { currentId, current } = useAccount();
  // 默认只看当前号的稿子：多账号下"全部混在一起"最容易误投
  const [onlyCurrent, setOnlyCurrent] = useState(true);
  const { data, error, loading, reload } = useFetch(
    () => api.tasks(300, "resource", onlyCurrent ? currentId : null),
    [currentId, onlyCurrent],
  );
  // 定时发表默认关闭：关着就把按钮置灰，不给用户建一条必被拒的任务
  const pub = useFetch(api.publishStatus, []);

  const groups = data?.items ?? [];

  const act = async (fn: () => Promise<unknown>, okMsg?: string) => {
    setBusy(true);
    setErr("");
    setMsg("");
    try {
      await fn();
      if (okMsg) setMsg(okMsg);
      reload();
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  const toggle = (aid: number) => {
    setOpen((prev) => {
      const n = new Set(prev);
      if (n.has(aid)) n.delete(aid);
      else n.add(aid);
      return n;
    });
  };

  const pushAll = async () => {
    setBusy(true);
    setErr("");
    setMsg("");
    try {
      const r = await api.pushAll(true, currentId);
      setMsg(`已提交批量投放 ${r.total} 篇到「${current?.name ?? "默认账号"}」，进度见右下角`);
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
        title="成稿"
        sub={data ? `${data.total_articles} 篇 / ${data.total_versions} 版` : undefined}
        extra={
          <div className="row tight">
            <label className="row tight" style={{ fontSize: 12.5, color: "var(--muted)" }}
              title="默认只看当前账号的稿子；关掉可看全部账号">
              <input type="checkbox" checked={onlyCurrent}
                onChange={(e) => setOnlyCurrent(e.target.checked)} />
              只看「{current?.name ?? "当前账号"}」
            </label>
            <button className="btn ghost sm" onClick={reload} disabled={loading}>
              {loading ? "加载中…" : "刷新"}
            </button>
            <button
              className="btn ghost sm"
              onClick={() =>
                act(async () => {
                  const r = await api.rescan(300);
                  setMsg(`复核 ${r.checked} 条，修正 ${r.fixed} 条，回填我方链接 ${r.filled_links} 条`);
                })
              }
              disabled={busy}
              title="用当前规则重扫合规/文风结论"
            >
              重扫质检
            </button>
            <button className="btn sm" onClick={pushAll} disabled={busy}
              title={`只投「${current?.name ?? "默认账号"}」名下已出稿、原创度安全、未撞车的版本`}>
              批量投草稿（{current?.name ?? "默认账号"}）
            </button>
          </div>
        }
      >
        {loading && groups.length === 0 ? (
          <Loading rows={5} />
        ) : groups.length === 0 ? (
          <Empty title="还没有成稿" hint="先去「智能决策」或「选稿洗稿」出一版" />
        ) : (
          groups.map((g: TaskGroup) => {
            const isOpen = open.has(g.article_id);
            return (
              <div key={g.article_id} style={{ borderBottom: "1px solid var(--border-soft)" }}>
                <div
                  className="row"
                  style={{ padding: "12px 0", cursor: "pointer", alignItems: "flex-start" }}
                  onClick={() => toggle(g.article_id)}
                >
                  <span style={{ width: 14, color: "var(--faint)", fontSize: 12, paddingTop: 2 }}>
                    {isOpen ? "▾" : "▸"}
                  </span>
                  <div style={{ flex: 1, minWidth: 0 }}>
                    <div className="t-title truncate">{g.src_title}</div>
                    <div className="t-sub">
                      #{g.article_id} · {g.count} 版
                      {g.drafted ? " · 已投草稿" : ""}
                      {g.account_name ? ` · ${g.account_name}` : ""}
                    </div>
                  </div>
                  <div className="row tight">
                    {g.dup && <Tag kind="err">有撞车版</Tag>}
                    {g.count > 1 && <Tag kind="info">推荐 v{g.best_variant}</Tag>}
                    {g.drafted ? <Tag kind="ok">已投</Tag> : <Tag kind="warn">未投</Tag>}
                  </div>
                </div>

                {isOpen && (
                  <div style={{ padding: "0 0 14px 22px" }}>
                    <table>
                      <thead>
                        <tr>
                          <th style={{ width: 96 }}>版本</th>
                          <th style={{ width: 82 }}>风格</th>
                          <th style={{ width: 66 }}>排版</th>
                          <th style={{ width: 60 }}>字数</th>
                          <th style={{ width: 44 }}>图</th>
                          <th style={{ width: 130 }}>原创度</th>
                          <th style={{ width: 78 }}>合规</th>
                          <th>操作</th>
                        </tr>
                      </thead>
                      <tbody>
                        {g.variants.map((v) => (
                          <VariantRow
                            key={v.id}
                            v={v}
                            busy={busy}
                            canSchedule={!!pub.data?.enabled}
                            onSchedule={() => setSched({ v, title: g.src_title })}
                            onPreview={() =>
                              setPreview({ aid: g.article_id, v: v.variant_no, title: g.src_title })
                            }
                            onPick={() =>
                              act(() => api.pick(g.article_id, v.variant_no),
                                `已选定 #${g.article_id} v${v.variant_no}`)
                            }
                            onPush={() =>
                              act(async () => {
                                const r = await api.push(g.article_id, v.variant_no, currentId);
                                setMsg(`${r.account_name}：${r.message}${r.verified ? "（已回读核验）" : ""}`);
                              }, "")
                            }
                          />
                        ))}
                      </tbody>
                    </table>
                    <div className="row" style={{ marginTop: 8 }}>
                      <button
                        className="btn danger sm"
                        disabled={busy}
                        onClick={() => {
                          if (!confirm(`删除 #${g.article_id} 的全部 ${g.count} 个版本记录？\n（outputs/ 里的文件会保留）`)) return;
                          act(() => api.remove(g.article_id), `已删除 #${g.article_id} 的记录`);
                        }}
                      >
                        删除记录重跑
                      </button>
                    </div>
                  </div>
                )}
              </div>
            );
          })
        )}
      </Card>

      {preview && (
        <PreviewModal
          aid={preview.aid}
          variant={preview.v}
          title={preview.title}
          onClose={() => setPreview(null)}
        />
      )}

      {sched && (
        <PublishModal
          v={sched.v}
          title={sched.title}
          enabled={!!pub.data?.enabled}
          allowMass={!!pub.data?.allow_mass}
          onClose={() => setSched(null)}
          onDone={(m) => {
            setErr("");
            setMsg(m);
            reload();
          }}
        />
      )}
    </>
  );
}
