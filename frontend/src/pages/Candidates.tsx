import { useMemo, useState } from "react";
import { api } from "../api";
import { useFetch } from "../hooks/useFetch";
import { useJob } from "../hooks/useJobs";
import { useAccount } from "../hooks/useAccount";
import { Card, Empty, Loading, Notice, Tag } from "../components/ui";

const STYLES = [
  { v: "auto", t: "按版本轮换" },
  { v: "practical", t: "实用干货" },
  { v: "hype", t: "种草推荐" },
  { v: "deep", t: "深度解读" },
];
const THEMES = [
  { v: "auto", t: "按版本轮换" },
  { v: "green", t: "清新绿" },
  { v: "blue", t: "理性蓝" },
  { v: "warm", t: "暖橙" },
];
const MODES = [
  { v: "auto", t: "按字数自动" },
  { v: "rewrite", t: "强制改写" },
  { v: "expand", t: "强制扩写" },
];

export default function Candidates() {
  const [days, setDays] = useState(7);
  const [keyword, setKeyword] = useState("");
  const [onlySwapped, setOnlySwapped] = useState(true);
  const [limit, setLimit] = useState(40);
  const [query, setQuery] = useState({ days: 7, keyword: "", onlySwapped: true, limit: 40 });

  const [selected, setSelected] = useState<Set<number>>(new Set());
  const [variants, setVariants] = useState(3);
  const [style, setStyle] = useState("auto");
  const [theme, setTheme] = useState("auto");
  const [mode, setMode] = useState("auto");
  const [instruction, setInstruction] = useState("");
  const [push, setPush] = useState(false);
  const [batch, setBatch] = useState(3);
  const [msg, setMsg] = useState("");
  const [err, setErr] = useState("");
  const [busy, setBusy] = useState(false);

  const { refresh } = useJob();
  const { currentId } = useAccount();
  const { data, error, loading, reload } = useFetch(
    () =>
      api.candidates({
        days: query.days,
        keyword: query.keyword,
        only_swapped: query.onlySwapped,
        limit: query.limit,
      }),
    [query],
  );

  const items = data?.items ?? [];
  const allChecked = items.length > 0 && items.every((c) => selected.has(c.article_id));

  const toggleAll = () => {
    setSelected(allChecked ? new Set() : new Set(items.map((c) => c.article_id)));
  };
  const toggle = (id: number) => {
    setSelected((prev) => {
      const n = new Set(prev);
      if (n.has(id)) n.delete(id);
      else n.add(id);
      return n;
    });
  };

  const submit = async () => {
    setBusy(true);
    setMsg("");
    setErr("");
    try {
      const r = await api.rewrite({
        ids: Array.from(selected),
        variants,
        style,
        theme,
        instruction,
        push,
        days: query.days,
        limit: batch,
        mode,
        account_id: currentId ?? 0,
      });
      setMsg(
        selected.size > 0
          ? `已提交 ${selected.size} 篇（${variants} 版/篇），进度见右下角`
          : `已提交，按候选顺序取前 ${batch} 篇（${variants} 版/篇），进度见右下角`,
      );
      refresh();
      void r;
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  const totalContent = useMemo(() => items.reduce((s, c) => s + c.content_len, 0), [items]);

  return (
    <>
      {error && <Notice kind="err">{error}</Notice>}
      {err && <Notice kind="err">{err}</Notice>}
      {msg && <Notice kind="ok">{msg}</Notice>}

      <Card
        title="筛选候选"
        sub={data ? `${data.total} 条可洗 · 已排除处理过的 ${data.excluded} 篇` : undefined}
        extra={
          <div className="row tight">
            <input
              type="text"
              placeholder="标题关键词"
              value={keyword}
              onChange={(e) => setKeyword(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter") setQuery({ days, keyword, onlySwapped, limit });
              }}
              style={{ width: 160 }}
            />
            <select value={days} onChange={(e) => setDays(Number(e.target.value))}>
              <option value={3}>3 天内</option>
              <option value={7}>7 天内</option>
              <option value={14}>14 天内</option>
              <option value={30}>30 天内</option>
            </select>
            <select value={onlySwapped ? "1" : "0"} onChange={(e) => setOnlySwapped(e.target.value === "1")}>
              <option value="1">只看已换链</option>
              <option value="0">全部（含未转存）</option>
            </select>
            <select value={limit} onChange={(e) => setLimit(Number(e.target.value))}>
              <option value={20}>20 条</option>
              <option value={40}>40 条</option>
              <option value={80}>80 条</option>
            </select>
            <button
              className="btn ghost sm"
              onClick={() => setQuery({ days, keyword, onlySwapped, limit })}
            >
              筛选
            </button>
            <button className="btn ghost sm" onClick={reload} disabled={loading}>
              {loading ? "加载中…" : "刷新"}
            </button>
          </div>
        }
      >
        {loading && items.length === 0 ? (
          <Loading rows={5} />
        ) : items.length === 0 ? (
          <Empty title="没有候选" hint="放宽天数，或把筛选切到「全部（含未转存）」" />
        ) : (
          <table>
            <thead>
              <tr>
                <th style={{ width: 34 }}>
                  <input type="checkbox" checked={allChecked} onChange={toggleAll} />
                </th>
                <th style={{ width: 62 }}>ID</th>
                <th>标题 / 作者</th>
                <th style={{ width: 70 }}>redian 分</th>
                <th style={{ width: 70 }}>阅读</th>
                <th style={{ width: 78 }}>换链</th>
                <th style={{ width: 82 }}>同盘链</th>
                <th style={{ width: 74 }}>正文</th>
              </tr>
            </thead>
            <tbody>
              {items.map((c) => (
                <tr key={c.article_id}>
                  <td>
                    <input
                      type="checkbox"
                      checked={selected.has(c.article_id)}
                      onChange={() => toggle(c.article_id)}
                    />
                  </td>
                  <td className="num" style={{ color: "var(--faint)" }}>{c.article_id}</td>
                  <td>
                    <a href={c.url} target="_blank" rel="noreferrer" className="t-title" style={{ textDecoration: "none" }}>
                      {c.title}
                    </a>
                    <div className="t-sub">{c.author}</div>
                  </td>
                  <td className="num">{c.score}</td>
                  <td className="num">{c.read_num || "—"}</td>
                  <td>
                    {c.swapped ? (
                      <Tag kind="ok">已换 {c.my_links}</Tag>
                    ) : (
                      <Tag kind="warn">未转存</Tag>
                    )}
                  </td>
                  <td className="num">{c.res_repost > 1 ? `${c.res_repost} 篇` : "—"}</td>
                  <td className="num" style={{ color: "var(--muted)" }}>{c.content_len}字</td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
        {items.length > 0 && (
          <p style={{ margin: "10px 0 0", fontSize: 12, color: "var(--faint)" }}>
            共 {items.length} 条 · 正文合计 {totalContent.toLocaleString()} 字 ·
            已选 <b style={{ color: "var(--green-dark)" }}>{selected.size}</b> 篇
          </p>
        )}
      </Card>

      <Card title="洗稿参数" sub="勾选了就按勾选的来，没勾选则按候选顺序取前 N 篇">
        <div className="row" style={{ alignItems: "flex-end", gap: 12 }}>
          <div className="field">
            <label>每篇版数</label>
            <select value={variants} onChange={(e) => setVariants(Number(e.target.value))}>
              <option value={1}>1 版</option>
              <option value={2}>2 版</option>
              <option value={3}>3 版（推荐）</option>
              <option value={5}>5 版</option>
            </select>
          </div>
          <div className="field">
            <label>文风</label>
            <select value={style} onChange={(e) => setStyle(e.target.value)}>
              {STYLES.map((s) => (
                <option key={s.v} value={s.v}>{s.t}</option>
              ))}
            </select>
          </div>
          <div className="field">
            <label>排版主题</label>
            <select value={theme} onChange={(e) => setTheme(e.target.value)}>
              {THEMES.map((s) => (
                <option key={s.v} value={s.v}>{s.t}</option>
              ))}
            </select>
          </div>
          <div className="field">
            <label>改写模式</label>
            <select value={mode} onChange={(e) => setMode(e.target.value)}>
              {MODES.map((s) => (
                <option key={s.v} value={s.v}>{s.t}</option>
              ))}
            </select>
          </div>
          <div className="field">
            <label>未勾选时取前几篇</label>
            <input
              type="number"
              min={1}
              max={20}
              value={batch}
              onChange={(e) => setBatch(Number(e.target.value) || 1)}
              style={{ width: 90 }}
            />
          </div>
          <label className="row tight" style={{ fontSize: 13, color: "var(--muted)", paddingBottom: 8 }}>
            <input type="checkbox" checked={push} onChange={(e) => setPush(e.target.checked)} />
            洗完直接投草稿箱
          </label>
        </div>

        <div className="field" style={{ marginTop: 12 }}>
          <label>附加要求（会拼进 prompt，可留空）</label>
          <textarea
            value={instruction}
            onChange={(e) => setInstruction(e.target.value)}
            placeholder="例如：开头加一句痛点；结尾强调限时；不要出现「小编」"
            style={{ minHeight: 64 }}
          />
        </div>

        <div className="row" style={{ marginTop: 14 }}>
          <button className="btn" onClick={submit} disabled={busy}>
            {busy ? "提交中…" : selected.size > 0 ? `开始洗稿（${selected.size} 篇）` : `开始洗稿（自动取 ${batch} 篇）`}
          </button>
          <span style={{ fontSize: 12, color: "var(--faint)" }}>
            洗稿会消耗 LLM token；{variants} 版 = {variants} 次调用/篇
          </span>
        </div>
      </Card>
    </>
  );
}
