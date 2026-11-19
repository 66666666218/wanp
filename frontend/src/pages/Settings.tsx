import { useState } from "react";
import type { ReactNode } from "react";
import { api, getToken, llmApi, setToken } from "../api";
import { useFetch } from "../hooks/useFetch";
import { useAccount } from "../hooks/useAccount";
import { Card, Loading, Notice, Tag } from "../components/ui";
import type { CheckResult, LlmTestResult, ProbeResponse } from "../types";

function KV({ k, v, tag }: { k: string; v: ReactNode; tag?: ReactNode }) {
  return (
    <tr>
      <td style={{ width: 150, color: "var(--muted)", fontSize: 13 }}>{k}</td>
      <td style={{ fontSize: 13 }}>{v}</td>
      <td style={{ width: 90, textAlign: "right" }}>{tag}</td>
    </tr>
  );
}

/** 多账号管理：增 / 改 / 设默认 / 删 + 每个号的产出统计 */
function AccountCard() {
  const { items, currentId, envConfigured, reload, setCurrentId } = useAccount();
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState("");
  const [err, setErr] = useState("");
  const [form, setForm] = useState({ name: "", appid: "", appsecret: "", author: "", note: "" });
  const [editing, setEditing] = useState<number | null>(null);
  const [probeRes, setProbeRes] = useState<ProbeResponse | null>(null);
  const [probing, setProbing] = useState(false);

  const runProbe = async () => {
    setProbing(true);
    setErr("");
    setMsg("");
    try {
      setProbeRes(await api.probeAccounts(true));
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e));
    } finally {
      setProbing(false);
    }
  };

  const act = async (fn: () => Promise<unknown>, okMsg: string) => {
    setBusy(true);
    setErr("");
    setMsg("");
    try {
      await fn();
      setMsg(okMsg);
      await reload();
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  const submit = async () => {
    if (!form.name.trim()) {
      setErr("先给这个号起个名字（只在本地用，方便区分）");
      return;
    }
    if (editing !== null) {
      await act(
        () => api.updateAccount(editing, { ...form }),
        `已保存「${form.name}」`,
      );
      setEditing(null);
    } else {
      await act(() => api.addAccount({ ...form, enabled: true }), `已添加「${form.name}」`);
    }
    setForm({ name: "", appid: "", appsecret: "", author: "", note: "" });
  };

  return (
    <Card
      title="公众号账号"
      sub="一个号一行；access_token / 封面素材 / 草稿箱 100 条都是按号各算的"
      extra={
        <div className="row tight">
          <button className="btn sm" onClick={runProbe} disabled={probing || items.length === 0}
                  title="逐个号真调一次接口：取 token + 读草稿箱条数">
            {probing ? "体检中…" : "一键体检"}
          </button>
          <button className="btn ghost sm" onClick={() => reload()} disabled={busy}>
            刷新
          </button>
        </div>
      }
    >
      {err && <Notice kind="err">{err}</Notice>}
      {msg && <Notice kind="ok">{msg}</Notice>}

      {!envConfigured && (
        <Notice kind="warn">
          <code>.env</code> 里还没填 <code>WX_APPID</code> / <code>WX_APPSECRET</code>。
          要么在 <code>.env</code> 配（那就是 id=0 的默认账号），要么在下面直接添加一个账号。
        </Notice>
      )}

      {items.length === 0 ? (
        <p style={{ margin: 0, fontSize: 13, color: "var(--muted)" }}>
          还没有任何可用账号。添加后可以先跑「洗稿 / 预览 / 挑版」，只有「投草稿」需要真凭证。
        </p>
      ) : (
        <table>
          <thead>
            <tr>
              <th>名字</th>
              <th style={{ width: 130 }}>AppID</th>
              <th style={{ width: 90 }}>凭证</th>
              <th style={{ width: 150 }}>产出</th>
              <th style={{ width: 210 }}>操作</th>
            </tr>
          </thead>
          <tbody>
            {items.map((a) => (
              <tr key={a.id}>
                <td>
                  <div className="t-title">
                    {a.name}
                    {a.is_default && <Tag kind="info">默认</Tag>}
                    {a.id === currentId && <Tag kind="ok">当前</Tag>}
                  </div>
                  <div className="t-sub">
                    {a.source === "env" ? "来自 .env（改 .env 生效）" : `id=${a.id}`}
                    {a.author ? ` · 署名 ${a.author}` : ""}
                    {a.note ? ` · ${a.note}` : ""}
                  </div>
                </td>
                <td style={{ fontSize: 12.5, color: "var(--muted)" }}>{a.appid || "—"}</td>
                <td>
                  {a.configured ? <Tag kind="ok">已配</Tag> : <Tag kind="warn">未配</Tag>}
                </td>
                <td style={{ fontSize: 12.5, color: "var(--muted)" }}>
                  出稿 {a.stats?.rewritten ?? 0} · 已投 {a.stats?.drafted ?? 0}
                  {a.stats?.nurture ? ` · 养号 ${a.stats.nurture}` : ""}
                </td>
                <td>
                  <div className="row tight">
                    <button className="btn ghost sm" onClick={() => setCurrentId(a.id)} disabled={a.id === currentId}>
                      切到此号
                    </button>
                    <button
                      className="btn ghost sm"
                      disabled={busy || a.is_default || a.source === "env"}
                      title={a.source === "env" ? "设默认请在 .env 配或先添加账号" : "设为默认目标账号"}
                      onClick={() => act(() => api.setDefaultAccount(a.id), `默认账号已改为「${a.name}」`)}
                    >
                      设默认
                    </button>
                    {a.source === "db" && (
                      <>
                        <button
                          className="btn ghost sm"
                          disabled={busy}
                          onClick={() => {
                            setEditing(a.id);
                            setForm({ name: a.name, appid: "", appsecret: "", author: a.author, note: a.note });
                            setMsg("编辑中：AppID 留空 = 不改，AppSecret 留空 = 不改");
                          }}
                        >
                          编辑
                        </button>
                        <button
                          className="btn danger sm"
                          disabled={busy}
                          onClick={() => {
                            if (!confirm(`删除账号「${a.name}」？\n历史成稿记录保留，只是解绑配置。`)) return;
                            act(() => api.deleteAccount(a.id), `已删除「${a.name}」`);
                          }}
                        >
                          删除
                        </button>
                      </>
                    )}
                  </div>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}

      {probeRes && (
        <div style={{ marginTop: 16, paddingTop: 14, borderTop: "1px solid var(--border-soft)" }}>
          <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: 8 }}>
            <div style={{ fontSize: 13, fontWeight: 500 }}>
              体检结果
              <span style={{ marginLeft: 8, fontWeight: 400, color: "var(--muted)" }}>{probeRes.summary}</span>
            </div>
            <Tag kind={probeRes.ok ? "ok" : "warn"}>{probeRes.ok ? "全部可用" : "有问题"}</Tag>
          </div>
          <table>
            <thead>
              <tr>
                <th>账号</th>
                <th style={{ width: 96 }}>状态</th>
                <th style={{ width: 100 }}>草稿箱</th>
                <th>下一步</th>
              </tr>
            </thead>
            <tbody>
              {probeRes.items.map((r) => (
                <tr key={r.account_id}>
                  <td>
                    <div className="t-title">{r.name}</div>
                    <div className="t-sub">
                      id={r.account_id}
                      {r.appid_tail ? ` · AppID …${r.appid_tail}` : ""}
                      {r.material_cached ? ` · 封面缓存 ${r.material_cached}` : ""}
                    </div>
                  </td>
                  <td>
                    <Tag kind={r.verdict === "ok" ? "ok" : r.verdict === "draft_full" ? "warn" : "err"}>
                      {probeRes.labels[r.verdict] ?? r.verdict}
                    </Tag>
                  </td>
                  <td style={{ fontSize: 12.5, color: "var(--muted)" }}>
                    {r.draft_count >= 0 ? `${r.draft_count}/${r.draft_limit}` : "—"}
                  </td>
                  <td style={{ fontSize: 12.5 }}>
                    {r.next_step}
                    {r.notes.map((n) => (
                      <div key={n} style={{ color: "var(--faint)", marginTop: 2 }}>· {n}</div>
                    ))}
                    {r.token_error && r.verdict !== "no_cred" && (
                      <div style={{ color: "var(--faint)", marginTop: 2, fontSize: 12 }}>{r.token_error}</div>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
          <p style={{ fontSize: 12, color: "var(--faint)", margin: "8px 0 0" }}>
            体检 = 每个号真调 2 次接口（取 token + 读草稿箱条数），<b>不会往草稿箱塞任何东西</b>。
            最常见的失败是「IP 白名单」—— 跑上面的「查本机出口 IP」把它填进每个号后台即可。
          </p>
        </div>
      )}

      <div style={{ marginTop: 16, paddingTop: 14, borderTop: "1px solid var(--border-soft)" }}>
        <div style={{ fontSize: 13, fontWeight: 500, marginBottom: 8 }}>
          {editing !== null ? `编辑账号 id=${editing}` : "添加账号"}
        </div>
        <div className="row" style={{ alignItems: "flex-end" }}>
          <div className="field" style={{ width: 170 }}>
            <label>名字（本地标识）</label>
            <input value={form.name} onChange={(e) => setForm({ ...form, name: e.target.value })}
              placeholder="例如：主号 / 资源号" />
          </div>
          <div className="field" style={{ width: 200 }}>
            <label>AppID</label>
            <input value={form.appid} onChange={(e) => setForm({ ...form, appid: e.target.value })}
              placeholder={editing !== null ? "留空 = 不改" : "wx..."} />
          </div>
          <div className="field" style={{ width: 260 }}>
            <label>AppSecret</label>
            <input type="password" value={form.appsecret}
              onChange={(e) => setForm({ ...form, appsecret: e.target.value })}
              placeholder={editing !== null ? "留空 = 不改" : "不填也能先出稿, 只是投不了草稿"} />
          </div>
          <div className="field" style={{ width: 140 }}>
            <label>作者署名</label>
            <input value={form.author} onChange={(e) => setForm({ ...form, author: e.target.value })} />
          </div>
          <button className="btn sm" onClick={submit} disabled={busy}>
            {editing !== null ? "保存" : "添加"}
          </button>
          {editing !== null && (
            <button
              className="btn ghost sm"
              onClick={() => {
                setEditing(null);
                setForm({ name: "", appid: "", appsecret: "", author: "", note: "" });
              }}
            >
              取消
            </button>
          )}
        </div>
        <p style={{ fontSize: 12, color: "var(--faint)", margin: "10px 0 0" }}>
          AppSecret 只存在本机 <code>data/gzhzdfw.db</code>，接口<b>永远不会回显</b>（列表里只显示 AppID 后 4 位）。
          每个号都要把本机出口 IP 加进对应公众号后台的 IP 白名单，否则拿不到 access_token。
        </p>
      </div>
    </Card>
  );
}

/** 出口 IP：配白名单时要抄的地址。顺带把「多账号不需要多 IP」这条结论写在界面上。 */
function IpCard() {
  const [ip, setIp] = useState<import("../types").OutboundIp | null>(null);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState("");
  const [copied, setCopied] = useState("");

  const run = async () => {
    setBusy(true);
    setErr("");
    try {
      setIp(await api.outboundIp());
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  const copy = (v: string) => {
    navigator.clipboard?.writeText(v).then(
      () => {
        setCopied(v);
        setTimeout(() => setCopied(""), 1500);
      },
      () => setErr("浏览器不允许复制，请手动选中"),
    );
  };

  return (
    <Card
      title="网络出口与 IP 白名单"
      sub="多账号不需要多 IP —— 同一个出口 IP 可以同时授权给任意多个公众号"
      extra={
        <button className="btn sm" onClick={run} disabled={busy}>
          {busy ? "查询中…" : "查本机出口 IP"}
        </button>
      }
    >
      {err && <Notice kind="err">{err}</Notice>}
      {!ip && !err && (
        <p style={{ margin: 0, fontSize: 13, color: "var(--muted)" }}>
          配公众号后台「IP白名单」时需要填本机出口 IP。点上面按钮直接查（会联网，问两个源交叉验证）。
          一个 IP 填进<b>每个</b>号的白名单即可，不用一号一个 IP。
        </p>
      )}
      {ip && (
        <>
          <table>
            <tbody>
              <KV k="出口 IPv4" v={
                ip.ips.length === 0
                  ? <span style={{ color: "var(--warn)" }}>未探测到（见下方说明）</span>
                  : (
                    <span style={{ display: "flex", gap: 8, flexWrap: "wrap", alignItems: "center" }}>
                      {ip.ips.map((x) => (
                        <code key={x} style={{ fontSize: 14 }}>{x}</code>
                      ))}
                      {ip.ips.length === 1 && (
                        <button className="btn ghost sm" onClick={() => copy(ip.ips[0])}>
                          {copied === ip.ips[0] ? "已复制" : "复制"}
                        </button>
                      )}
                    </span>
                  )
              } tag={ip.ips.length === 0
                ? <Tag kind="err">要处理</Tag>
                : ip.consistent ? <Tag kind="ok">单一出口</Tag> : <Tag kind="warn">多出口</Tag>} />
              {ip.ipv6.length > 0 && (
                <KV k="出口 IPv6" v={
                  <span style={{ display: "flex", gap: 8, flexWrap: "wrap", alignItems: "center" }}>
                    {ip.ipv6.map((x) => <code key={x} style={{ fontSize: 12.5, color: "var(--faint)" }}>{x}</code>)}
                  </span>
                } tag={<Tag kind="warn">白名单不收</Tag>} />
              )}
              {Object.entries(ip.by_source).map(([k, v]) => (
                <KV key={k} k={`探测源 ${k}`} v={v || "（查询失败）"} />
              ))}
            </tbody>
          </table>
          <p style={{ fontSize: 12.5, color: "var(--muted)", margin: "10px 0 0" }}>{ip.hint}</p>
          <p style={{ fontSize: 12.5, color: "var(--faint)", margin: "6px 0 0" }}>
            {ip.multi_account_note} 反过来说，用代理池轮换 IP 投 API 是主动找麻烦：白名单没同步会直接
            40164，白名单频繁变更也会在后台留记录。真正需要隔离的是内容（网盘链接、封面图、文风、发布时间）。
          </p>
        </>
      )}
    </Card>
  );
}

/** 出稿引擎: 发行版统一云端(locked, 充值卡密后直接用)。
 *  开发模式(locked=false)仍可切自配 DeepSeek Key 方便调试。 */
function LlmEngineCard() {
  const { data: eng, reload } = useFetch(() => llmApi.engine(), []);
  const [mode, setMode] = useState<"cloud" | "self" | null>(null);
  const [apiKey, setApiKey] = useState("");
  const [baseUrl, setBaseUrl] = useState("");
  const [model, setModel] = useState("");
  const [busy, setBusy] = useState(false);
  const [testing, setTesting] = useState(false);
  const [msg, setMsg] = useState("");
  const [err, setErr] = useState("");
  const [testRes, setTestRes] = useState<LlmTestResult | null>(null);

  const locked = !!eng?.locked;
  const effective = mode ?? eng?.mode ?? "cloud";
  const input = {
    background: "var(--bg, #fff)",
    border: "1px solid var(--line, #ddd)",
    borderRadius: 6,
    padding: "6px 10px",
    fontSize: 13,
    width: "100%",
    boxSizing: "border-box",
  } as const;

  const pick = (m: "cloud" | "self") => {
    setMode(m);
    setMsg("");
    setErr("");
    setTestRes(null);
    if (eng) {
      setBaseUrl(m === "self" && eng.mode !== "self" ? "" : baseUrl);
      setModel(m === "self" && eng.mode !== "self" ? "" : model);
    }
  };

  const runTest = async () => {
    setTesting(true);
    setErr("");
    setTestRes(null);
    try {
      setTestRes(await llmApi.test(apiKey, baseUrl, model));
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e));
    } finally {
      setTesting(false);
    }
  };

  const save = async () => {
    setBusy(true);
    setErr("");
    setMsg("");
    try {
      const res = await llmApi.setEngine(effective, apiKey, baseUrl, model);
      if (!res.ok) {
        setErr(res.note || "保存失败");
        return;
      }
      setMsg(res.note);
      setApiKey("");
      setTestRes(null);
      await reload();
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  return (
    <Card
      title="出稿引擎"
      extra={eng ? (
        <Tag kind={eng.mode === "cloud" ? "ok" : "warn"}>
          {eng.mode === "cloud" ? "云端代理" : "自配 Key"}
        </Tag>
      ) : null}
    >
      <table>
        <tbody>
          <KV k="当前引擎" v={eng
            ? (eng.mode === "cloud"
              ? "云端代理（开箱即用，成本已含在卡密里）"
              : `自配 Key · ${eng.model} · ${eng.api_key_masked || "Key 未配"}`)
            : "读取中…"}
            tag={eng?.api_key_set || eng?.mode === "cloud"
              ? <Tag kind="ok">就绪</Tag>
              : <Tag kind="err">Key 未配</Tag>} />
          <KV k="篇均成本" v={eng
            ? `约 ${eng.cost_per_article} / 篇（${locked ? "云端代理口径，已含在卡密里" : "DeepSeek 直连口径"}）`
            : "—"} />
        </tbody>
      </table>
      {!locked && (
        <div style={{ margin: "12px 0 8px", display: "flex", gap: 18, fontSize: 13 }}>
          <label style={{ display: "flex", gap: 6, alignItems: "center", cursor: "pointer" }}>
            <input type="radio" checked={effective === "cloud"} onChange={() => pick("cloud")} />
            云端代理（默认）
          </label>
          <label style={{ display: "flex", gap: 6, alignItems: "center", cursor: "pointer" }}>
            <input type="radio" checked={effective === "self"} onChange={() => pick("self")} />
            自配 DeepSeek Key（仅调试）
          </label>
        </div>
      )}
      {!locked && effective === "self" && (
        <div style={{ display: "grid", gap: 8, maxWidth: 560 }}>
          <input
            type="password"
            placeholder="DeepSeek API Key（sk-…；已配时留空表示不修改）"
            value={apiKey}
            onChange={(e) => setApiKey(e.target.value)}
            style={input}
          />
          <input
            placeholder={`接口地址（留空 = ${eng?.base_url || "https://api.deepseek.com"}）`}
            value={baseUrl}
            onChange={(e) => setBaseUrl(e.target.value)}
            style={input}
          />
          <input
            placeholder={`模型（留空 = ${eng?.model || "deepseek-chat"}）`}
            value={model}
            onChange={(e) => setModel(e.target.value)}
            style={input}
          />
          <div style={{ display: "flex", gap: 10, alignItems: "center", fontSize: 13 }}>
            <button onClick={runTest} disabled={testing} style={{ padding: "6px 14px" }}>
              {testing ? "测试中…" : "测试连接"}
            </button>
            {testRes && (
              <Tag kind={testRes.ok ? "ok" : "err"}>
                {testRes.ok
                  ? `连通 · ${testRes.latency_ms}ms · ${testRes.model}`
                  : (testRes.error || "失败")}
              </Tag>
            )}
          </div>
        </div>
      )}
      {locked ? (
        <p style={{ fontSize: 12, color: "var(--faint)", margin: "10px 0 0" }}>
          出稿统一使用云端 AI，成本已包含在卡密（月/季/年卡）里，无需另配 Key。
          授权、候选池、打分同样走云端。
        </p>
      ) : (
        <>
          <div style={{ marginTop: 12, display: "flex", gap: 10, alignItems: "center", fontSize: 13 }}>
            <button onClick={save} disabled={busy} style={{ padding: "6px 18px" }}>
              {busy ? "保存中…" : "保存"}
            </button>
            {msg && <Tag kind="ok">{msg}</Tag>}
            {err && <Tag kind="err">{err}</Tag>}
          </div>
          <p style={{ fontSize: 12, color: "var(--faint)", margin: "10px 0 0" }}>
            自配 Key 直连 DeepSeek，出稿消耗你自己的账户余额（仅开发调试用）；
            选题候选池、打分与授权仍走云端。Key 保存在本机 .env，不上传。
          </p>
        </>
      )}
    </Card>
  );
}

export default function Settings() {
  const { currentId } = useAccount();
  const { data: cfg, error, loading, reload } = useFetch(
    () => api.config(currentId),
    [currentId],
  );
  const [check, setCheck] = useState<CheckResult | null>(null);
  const [checking, setChecking] = useState(false);
  const [checkErr, setCheckErr] = useState("");
  const [token, setTokenState] = useState(getToken());

  const runCheck = async () => {
    setChecking(true);
    setCheckErr("");
    try {
      setCheck(await api.check());
    } catch (e) {
      setCheckErr(e instanceof Error ? e.message : String(e));
    } finally {
      setChecking(false);
    }
  };

  if (loading && !cfg) {
    return (
      <Card title="设置">
        <Loading rows={5} />
      </Card>
    );
  }
  if (error) return <Notice kind="err">{error}</Notice>;
  if (!cfg) return null;

  return (
    <>
      <Card
        title="连通性检测"
        sub="会真的去取一次 access_token（配了凭证时），所以不自动跑"
        extra={
          <button className="btn sm" onClick={runCheck} disabled={checking}>
            {checking ? "检测中…" : "开始检测"}
          </button>
        }
      >
        {checkErr && <Notice kind="err">{checkErr}</Notice>}
        {!check && !checkErr && (
          <p style={{ margin: 0, fontSize: 13, color: "var(--muted)" }}>
            点「开始检测」逐项验证：redian 库能否读、LLM Key 是否配置、公众号 token 能否拿到。
          </p>
        )}
        {check && (
          <table>
            <tbody>
              <KV k="redian 数据源" v={check.redian.message}
                tag={check.redian.ok ? <Tag kind="ok">可用</Tag> : <Tag kind="err">不可用</Tag>} />
              <KV k="LLM" v={check.llm.message}
                tag={check.llm.ok ? <Tag kind="ok">可用</Tag> : <Tag kind="err">不可用</Tag>} />
              <KV k="公众号草稿箱" v={check.wx.message}
                tag={check.wx.ok ? <Tag kind="ok">可用</Tag> : <Tag kind="warn">不可用</Tag>} />
            </tbody>
          </table>
        )}
        {check?.demand?.length ? (
          <>
            <div style={{ margin: "14px 0 6px", fontSize: 13, fontWeight: 500 }}>需求侧信号源</div>
            <table>
              <tbody>
                {check.demand.map((s) => (
                  <KV key={s.key} k={s.label} v={`${s.rows.toLocaleString()} 条（权重 ${s.weight}）`}
                    tag={s.stale ? <Tag kind="err">停更</Tag> : <Tag kind="ok">在更新</Tag>} />
                ))}
              </tbody>
            </table>
          </>
        ) : null}
      </Card>

      <AccountCard />

      <IpCard />

      <LlmEngineCard />

      <Card title="洗稿与决策">
        <table>
          <tbody>
            <KV k="LLM 提供商" v={`${cfg.llm.provider} / ${cfg.llm.model}`}
              tag={cfg.llm.api_key_set ? <Tag kind="ok">Key 已配</Tag> : <Tag kind="err">Key 未配</Tag>} />
            <KV k="temperature" v={cfg.llm.temperature} />
            <KV k="每日配额" v={`${cfg.agent.daily_quota} 篇 / 天（今日已推进 ${cfg.agent.used_today}）`} />
            <KV k="决策阈值" v={`≥${cfg.agent.pass_line} 建议发 · ≥${cfg.agent.hold_line} 先存着`} />
            <KV k="同资源冷却" v={`${cfg.agent.cooldown_days} 天`} />
            <KV k="需求回看窗口" v={`${cfg.agent.demand_days} 天`} />
            <KV k="候选池大小" v={`${cfg.agent.pool} 条`} />
            <KV k="累计消耗" v={`${cfg.usage.tokens.toLocaleString()} tokens · ${cfg.usage.cost}`} />
          </tbody>
        </table>
      </Card>

      <Card title="多账号策略">
        <table>
          <tbody>
            <KV k="账号数" v={`${cfg.wx.account_count ?? 0} 个（含 .env 默认账号）`}
              tag={cfg.wx.account_count ? <Tag kind="ok">已配</Tag> : <Tag kind="warn">无</Tag>} />
            <KV k="进度与配额"
              v={cfg.multi_account?.per_account_progress
                ? "每个号各自算（A 号发过的资源，B 号还能发；配额各 3 篇/天）"
                : "全局唯一（一篇只发一次，多号只是分流出口）"}
              tag={<Tag kind={cfg.multi_account?.per_account_progress ? "ok" : "warn"}>
                {cfg.multi_account?.per_account_progress ? "按号" : "全局"}</Tag>} />
            <KV k="同资源冷却"
              v={cfg.multi_account?.cross_account_cooldown
                ? `跨账号（同一资源 ${cfg.agent.cooldown_days} 天内只发一次）`
                : "仅本号（允许 A 号发完 B 号再发）"} />
            <KV k="出稿去重"
              v={cfg.multi_account?.cross_account_dedup
                ? "跨账号（自己抄自己，换号也算撞车）"
                : "仅本号"} />
            <KV k="养号稿" v={cfg.nurture
              ? `${cfg.nurture.enabled ? "开" : "关"} · 每 ${cfg.nurture.interval_days} 天一篇 · 约 ${cfg.nurture.words} 字`
              : "—"} />
          </tbody>
        </table>
        <p style={{ fontSize: 12, color: "var(--faint)", margin: "10px 0 0" }}>
          这三项都在 <code>.env</code> 里改：<code>PER_ACCOUNT_PROGRESS</code> /
          <code> CROSS_ACCOUNT_COOLDOWN</code> / <code>CROSS_ACCOUNT_DEDUP</code>。
          进度按号算适合"几个号各养各的"，全局模式适合"一篇稿只发一次、多号只是分流出口"。
        </p>
      </Card>

      <Card title="公众号草稿箱">
        <table>
          <tbody>
            <KV k="AppID" v={cfg.wx.appid_set ? `已配置（尾号 ${cfg.wx.appid_tail}）` : "未配置"}
              tag={cfg.wx.appid_set ? <Tag kind="ok">已配</Tag> : <Tag kind="err">未配</Tag>} />
            <KV k="AppSecret" v={cfg.wx.secret_set ? "已配置" : "未配置"}
              tag={cfg.wx.secret_set ? <Tag kind="ok">已配</Tag> : <Tag kind="err">未配</Tag>} />
            <KV k="作者署名" v={cfg.wx.author} />
            <KV k="群发开关" v={cfg.wx.freepublish ? "开启（危险）" : "关闭（只投草稿）"}
              tag={cfg.wx.freepublish ? <Tag kind="err">危险</Tag> : <Tag kind="ok">安全</Tag>} />
            <KV k="封面素材缓存" v={`${cfg.wx.material_cache} 张（同图复用，不重复占永久素材名额）`} />
            <KV k="草稿箱上限" v={`${cfg.wx.draft_limit} 条（满了 draft/add 会被拒，投递前自动预检）`} />
            <KV k="access_token" v={cfg.wx.token_cached ? "本地已缓存（2 小时有效）" : "未缓存"} />
          </tbody>
        </table>
        {!cfg.wx.appid_set && (
          <Notice kind="warn">
            没配 AppID/AppSecret 时，洗稿、预览、挑版都能用，只有「投草稿」会失败。
            在 <code>.env</code> 里填 <code>WX_APPID</code> / <code>WX_APPSECRET</code>，
            并把本机出口 IP 加进公众号后台的 IP 白名单。
          </Notice>
        )}
      </Card>

      <Card title="路径与安全">
        <table>
          <tbody>
            <KV k="redian 数据库" v={cfg.paths.redian_db}
              tag={cfg.paths.redian_db_exists ? <Tag kind="ok">存在</Tag> : <Tag kind="err">缺失</Tag>} />
            <KV k="本项目数据库" v={cfg.paths.db} />
            <KV k="成稿输出目录" v={cfg.paths.outputs} />
            <KV k="监听地址" v={`${cfg.server.host}:${cfg.server.port}`} />
            <KV k="接口鉴权" v={cfg.server.auth_required ? "已开启（Bearer）" : "关闭（本机自用）"}
              tag={cfg.server.auth_required ? <Tag kind="ok">受保护</Tag> : <Tag kind="warn">免登录</Tag>} />
          </tbody>
        </table>

        <div style={{ marginTop: 16, paddingTop: 14, borderTop: "1px solid var(--border-soft)" }}>
          <div style={{ fontSize: 13, fontWeight: 500, marginBottom: 6 }}>API_TOKEN（上线时才需要）</div>
          <p style={{ fontSize: 12.5, color: "var(--muted)", margin: "0 0 10px" }}>
            本机自用留空即可。部署到公网时在 <code>.env</code> 设 <code>API_TOKEN</code>，
            然后在这里填同一个值 —— 之后所有请求都会带 <code>Authorization: Bearer …</code>。
          </p>
          <div className="row">
            <input
              type="text"
              value={token}
              onChange={(e) => setTokenState(e.target.value)}
              placeholder="留空 = 不带鉴权头"
              style={{ width: 280 }}
            />
            <button
              className="btn ghost sm"
              onClick={() => {
                setToken(token.trim());
                reload();
              }}
            >
              保存
            </button>
            <span style={{ fontSize: 12, color: "var(--faint)" }}>保存在浏览器 localStorage</span>
          </div>
        </div>
      </Card>
    </>
  );
}
