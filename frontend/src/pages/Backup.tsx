import { useState } from "react";
import { api } from "../api";
import { useAuth } from "../auth";
import { useFetch } from "../hooks/useFetch";
import { Card, Empty, Loading, Notice, Tag } from "../components/ui";
import type { BackupItem } from "../types";

const fmt = (ts?: number | null) =>
  ts ? new Date(ts * 1000).toLocaleString("zh-CN", { hour12: false }) : "-";

function size(n: number): string {
  if (n > 1024 * 1024) return `${(n / 1024 / 1024).toFixed(1)} MB`;
  if (n > 1024) return `${(n / 1024).toFixed(0)} KB`;
  return `${n} B`;
}

const COUNT_NAMES: Record<string, string> = {
  accounts: "公众号",
  mp_accounts: "登录态",
  rewrite_tasks: "成稿",
  mp_proxies: "代理",
  team_users: "成员",
  audit_log: "审计",
};

function Summary({ item }: { item: BackupItem }) {
  const parts = Object.entries(item.counts)
    .filter(([, v]) => v > 0)
    .map(([k, v]) => `${COUNT_NAMES[k] || k} ${v}`);
  return <span className="sub">{parts.join(" · ") || "空库"}</span>;
}

export default function Backup() {
  const { status: auth } = useAuth();
  const isAdmin = !auth?.user || auth.user.role === "admin";
  const { data, error, loading, reload } = useFetch(api.backups, []);
  const [busy, setBusy] = useState("");
  const [msg, setMsg] = useState("");
  const [err, setErr] = useState("");

  const run = async (name: string, fn: () => Promise<unknown>, ok: string) => {
    setBusy(name);
    setErr("");
    setMsg("");
    try {
      await fn();
      setMsg(ok);
      await reload();
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy("");
    }
  };

  const create = () => run("__new__", () => api.createBackup("manual"), "备份已创建");

  const restore = (item: BackupItem) => {
    const ok = window.confirm(
      `恢复「${item.name}」会覆盖当前数据库。\n\n` +
      "系统会先自动备份当前状态（pre-restore），仍可回退。确定继续？",
    );
    if (!ok) return;
    run(item.name, () => api.restoreBackup(item.name), `已恢复：${item.name}`);
  };

  const remove = (item: BackupItem) => {
    if (!window.confirm(`删除备份 ${item.name}？此操作不可撤销。`)) return;
    run(item.name, () => api.deleteBackup(item.name), "已删除");
  };

  return (
    <>
      <Card
        title="数据库备份"
        sub={data ? `目录：${data.dir} · 自动保留最近 ${data.keep} 份` : "备份包含账号、登录态、成稿、代理、团队与审计"}
        extra={<button className="btn" disabled={busy === "__new__"} onClick={create}>
          {busy === "__new__" ? "备份中…" : "立即备份"}
        </button>}
      >
        <Notice>
          备份包内只有 SQLite 数据库，<b>不包含 .env 与 Cookie 加密密钥</b>。
          换机器恢复后，mp 登录态与代理 URL 都是密文，需要重新扫码/填写代理。
        </Notice>
        {msg && <Notice kind="ok">{msg}</Notice>}
        {err && <Notice kind="err">{err}</Notice>}
        {loading && <Loading rows={4} />}
        {error && <Notice kind="err">{error}</Notice>}
        {data && data.items.length === 0 && (
          <Empty title="还没有备份" hint="点右上角「立即备份」创建第一份" />
        )}
        {data && data.items.length > 0 && (
          <table>
            <thead>
              <tr>
                <th>备份</th><th>内容</th><th>大小</th><th>时间</th><th style={{ width: 240 }}>操作</th>
              </tr>
            </thead>
            <tbody>
              {data.items.map((it) => (
                <tr key={it.name}>
                  <td>
                    <div className="t-title" style={{ fontFamily: "ui-monospace, Consolas, monospace", fontSize: 12.5 }}>
                      {it.name}
                    </div>
                    <div className="t-sub">
                      <Tag kind={it.reason === "pre-restore" ? "warn" : "plain"}>
                        {it.reason === "pre-restore" ? "恢复前自动备份" : it.reason === "auto" ? "自动" : "手动"}
                      </Tag>
                    </div>
                  </td>
                  <td><Summary item={it} /></td>
                  <td className="num">{size(it.size)}</td>
                  <td className="num">{fmt(it.created_at)}</td>
                  <td>
                    <div className="row tight">
                      {isAdmin && (
                        <button className="btn ghost sm" disabled={!!busy}
                          onClick={() => run(it.name, () => api.downloadBackup(it.name), "已开始下载")}>
                          下载
                        </button>
                      )}
                      {isAdmin ? (
                        <>
                          <button className="btn line sm" disabled={!!busy} onClick={() => restore(it)}>
                            恢复
                          </button>
                          <button className="btn danger sm" disabled={!!busy} onClick={() => remove(it)}>
                            删除
                          </button>
                        </>
                      ) : <span className="sub">仅管理员可恢复/删除</span>}
                    </div>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </Card>

      <Card title="什么时候该备份" sub="建议在换机器、升级版本、批量改账号/代理之前各做一次">
        <ul style={{ margin: 0, paddingLeft: 18, lineHeight: 1.9, fontSize: 13 }}>
          <li>恢复只覆盖数据库，不会动 .env、outputs 里的成稿文件与图片。</li>
          <li>恢复后无需重启服务，刷新页面即可；正在跑的洗稿/续期任务建议先等它结束。</li>
          <li>把备份 zip 复制到另一台电脑，可在新机的同一页面直接恢复。</li>
        </ul>
      </Card>
    </>
  );
}
