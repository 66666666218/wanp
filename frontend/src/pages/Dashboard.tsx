import { Link } from "react-router-dom";
import { api } from "../api";
import { useFetch } from "../hooks/useFetch";
import { useAccount } from "../hooks/useAccount";
import { Card, Empty, Loading, Meter, Notice, Stat, Tag } from "../components/ui";

const QUICK = [
  {
    to: "/decide",
    title: "智能决策",
    desc: "让系统判断今天该发哪几篇，附七个因子的理由链",
    cta: "看今天的方案",
  },
  {
    to: "/candidates",
    title: "选稿洗稿",
    desc: "自己指定选题，一篇出多版供挑选",
    cta: "去挑选题",
  },
  {
    to: "/tasks",
    title: "成稿管理",
    desc: "预览手机效果、挑版、投进草稿箱",
    cta: "看已有成稿",
  },
];

/** 数据源：redian 接上了没有、数据新不新。这是"监控 → 本系统"的入口，放在首页最直观。 */
function SourceCard() {
  const { data: h, error } = useFetch(() => api.sourceHealth(7), []);

  if (error) {
    return (
      <Card title="数据源（redian）">
        <Notice kind="err">{error}</Notice>
      </Card>
    );
  }
  if (!h) {
    return (
      <Card title="数据源（redian）">
        <Loading rows={4} />
      </Card>
    );
  }

  return (
    <Card
      title="数据源（redian）"
      sub="只读 SQLite · 不发任何网络请求 · 不与 redian 争写锁"
      extra={
        <Tag kind={h.ok ? "ok" : "err"}>
          {h.ok ? `在更新 · ${h.file_age}` : "需要注意"}
        </Tag>
      }
    >
      <table>
        <tbody>
          <tr>
            <td style={{ width: 130, color: "var(--muted)", fontSize: 13 }}>文章</td>
            <td style={{ fontSize: 13 }}>
              合计 <b>{h.articles.total.toLocaleString()}</b> 篇
              · 近 7 天 <b>{h.articles.in_window}</b> 篇
              · 今天 <b>{h.articles.today}</b> 篇
            </td>
            <td style={{ width: 120, textAlign: "right", fontSize: 12.5, color: "var(--muted)" }}>
              最新 {h.articles.latest_age}
            </td>
          </tr>
          <tr>
            <td style={{ color: "var(--muted)", fontSize: 13 }}>换链</td>
            <td style={{ fontSize: 13 }}>
              近 7 天已换 <b>{h.swapped.in_window}</b> 篇
              · 待转存 {h.swapped.pending} 篇
            </td>
            <td style={{ textAlign: "right" }}>
              <Tag kind={h.swapped.in_window > 0 ? "ok" : "warn"}>
                {h.swapped.in_window > 0 ? "候选可用" : "无候选"}
              </Tag>
            </td>
          </tr>
          <tr>
            <td style={{ color: "var(--muted)", fontSize: 13 }}>供给侧</td>
            <td style={{ fontSize: 13 }}>
              {h.benchmarks} 个对标号 · {h.resources} 个不同网盘资源
            </td>
            <td />
          </tr>
          {h.demand.map((d) => (
            <tr key={d.label}>
              <td style={{ color: "var(--muted)", fontSize: 13 }}>需求信号</td>
              <td style={{ fontSize: 13 }}>
                {d.label} · 近 7 天 {d.rows.toLocaleString()} 条
              </td>
              <td style={{ textAlign: "right" }}>
                <Tag kind={d.stale ? "err" : "ok"}>{d.stale ? "停更" : d.age}</Tag>
              </td>
            </tr>
          ))}
        </tbody>
      </table>
      {h.warnings.length > 0 && (
        <div style={{ marginTop: 10 }}>
          {h.warnings.map((w) => (
            <Notice key={w} kind="warn">{w}</Notice>
          ))}
        </div>
      )}
      <p style={{ fontSize: 12, color: "var(--faint)", margin: "10px 0 0" }}>
        库文件 <code>{h.db}</code>（{h.size_mb} MB，改动于 {h.file_mtime}）。
        候选池只吃「已换链」的文章 —— 没换链的先去 redian 跑转存。
      </p>
    </Card>
  );
}

export default function Dashboard() {
  // 概览跟当前账号走：第二个号打开时应该看到"它自己"还剩多少候选，
  // 而不是"全部账号加起来已经发完了"
  const { currentId, current } = useAccount();
  const { data, error, loading, reload } = useFetch(() => api.stats(currentId), [currentId]);
  const { data: quota, reload: reloadQuota } = useFetch(() => api.quota(currentId), [currentId]);

  if (loading && !data) {
    return (
      <Card title="概览">
        <Loading rows={4} />
      </Card>
    );
  }
  if (error) {
    return <Notice kind="err">{error}</Notice>;
  }
  if (!data) return <Empty title="没有数据" />;

  const full = data.quota_used >= data.quota_cap;
  const pct = data.quota_cap ? Math.min(100, (data.quota_used / data.quota_cap) * 100) : 0;

  return (
    <>
      <div className="grid-stats">
        <Stat label="待洗候选" value={data.candidates} unit="篇" accent />
        <Stat label="数据源已换链" value={data.swapped} unit="篇" />
        <Stat label="未换链（待转存）" value={data.pending} unit="篇" />
        <Stat label="已出稿" value={data.rewritten} unit="篇" />
        <Stat label="已投草稿" value={data.drafted} unit="篇" />
        <Stat label="累计成本" value={data.cost} unit={`${data.tokens} tokens`} />
      </div>

      {full && (
        <Notice kind="warn">
          今日已推进 <b>{data.quota_used}</b> 篇，达到每日配额 {data.quota_cap} 篇。
          决策页会把够分的选题标成「顺延到明天」——不是它们不值得发。
        </Notice>
      )}

      <Card
        title="今日推进"
        sub={
          current
            ? `${current.name} · 配额 ${data.quota_cap} 篇 / 天`
            : `配额 ${data.quota_cap} 篇 / 天`
        }
        extra={
          <button className="btn ghost sm" onClick={reload}>
            刷新
          </button>
        }
      >
        <div className="row" style={{ marginBottom: 10 }}>
          <span style={{ fontSize: 26, fontWeight: 600, fontVariantNumeric: "tabular-nums" }}>
            {data.quota_used}
          </span>
          <span style={{ color: "var(--muted)", fontSize: 13 }}>/ {data.quota_cap} 篇已推进</span>
          <span style={{ flex: 1 }} />
          <Tag kind={full ? "warn" : "ok"}>
            {full ? "配额已满，今天不再自动推进" : `还能推进 ${data.quota_cap - data.quota_used} 篇`}
          </Tag>
        </div>
        <Meter value={pct} color={full ? "#d4a72c" : undefined} />
        <p style={{ margin: "10px 0 0", fontSize: 12.5, color: "var(--muted)" }}>
          口径：今天洗出稿或投进草稿箱的<b>不同文章</b>数。洗完不投也算推进 ——
          否则在「不自动投草稿」模式下配额永远不消耗，一小时一轮会一天产出几十篇。
          今天已投草稿 {data.drafted_today} 篇。
        </p>
      </Card>

      <div className="grid-stats" style={{ gridTemplateColumns: "repeat(auto-fit,minmax(240px,1fr))" }}>
        {QUICK.map((q) => (
          <Link key={q.to} to={q.to} style={{ textDecoration: "none" }}>
            <div className="card" style={{ marginBottom: 0, height: "100%" }}>
              <div style={{ fontWeight: 600, fontSize: 14, marginBottom: 6 }}>{q.title}</div>
              <div style={{ fontSize: 12.5, color: "var(--muted)", lineHeight: 1.6, minHeight: 40 }}>
                {q.desc}
              </div>
              <div style={{ marginTop: 10, color: "var(--green-dark)", fontSize: 13, fontWeight: 500 }}>
                {q.cta} →
              </div>
            </div>
          </Link>
        ))}
      </div>

      <Card
        title="外部请求与额度"
        sub={quota ? `统计日期 ${quota.date} · 只算本机真实发出的请求` : "统计今天真实发出的外部请求"}
        extra={
          <button className="btn ghost sm" onClick={reloadQuota}>
            刷新
          </button>
        }
      >
        {!quota ? (
          <Loading rows={3} />
        ) : (
          <>
            <table>
              <thead>
                <tr>
                  <th style={{ width: 130 }}>类别</th>
                  <th style={{ width: 70 }}>今日</th>
                  <th style={{ width: 80 }}>缓存挡住</th>
                  <th>说明</th>
                </tr>
              </thead>
              <tbody>
                {quota.items.map((it) => (
                  <tr key={it.key}>
                    <td>
                      {it.label}
                      {it.fail > 0 && <Tag kind="err">失败 {it.fail}</Tag>}
                    </td>
                    <td style={{ fontVariantNumeric: "tabular-nums", fontWeight: 600 }}>{it.call}</td>
                    <td style={{ color: "var(--muted)", fontVariantNumeric: "tabular-nums" }}>
                      {it.cache > 0 ? `省下 ${it.cache} 次` : "—"}
                    </td>
                    <td style={{ color: "var(--muted)", fontSize: 12.5 }}>{it.note}</td>
                  </tr>
                ))}
              </tbody>
            </table>

            <div className="row" style={{ marginTop: 12, flexWrap: "wrap", gap: 8 }}>
              <Tag kind={quota.wx.configured ? "ok" : "plain"}>
                公众号凭证{quota.wx.configured ? "已配置" : "未配置"}
              </Tag>
              <Tag kind="info">草稿箱上限 {quota.wx.draft_limit} 条</Tag>
              <Tag kind="plain">
                封面素材缓存 {quota.wx.material_cached} / {quota.wx.material_limit}
              </Tag>
              <Tag kind="plain">微信读书调用 0 次</Tag>
            </div>

            <ul style={{ margin: "12px 0 0", paddingLeft: 18, fontSize: 12.5, lineHeight: 1.9, color: "var(--muted)" }}>
              {quota.facts.map((f) => (
                <li key={f}>{f}</li>
              ))}
            </ul>
          </>
        )}
      </Card>

      <SourceCard />

      <Card title="链路说明">
        <div style={{ fontSize: 13, lineHeight: 2, color: "var(--muted)" }}>
          <div>
            <Tag>1</Tag> <b>决策</b> 七因子打分（需求 / 供给 / 对标 / 变现 / 时效 / 匹配 / 风险）→
            publish · hold · skip，<span style={{ color: "var(--green-dark)" }}>零外部请求</span>
          </div>
          <div>
            <Tag>2</Tag> <b>抓原文</b> 只抓被判 publish 的那几篇，带 7 天缓存 ——
            普通网页 GET，<span style={{ color: "var(--green-dark)" }}>不吃接口额度</span>
          </div>
          <div>
            <Tag>3</Tag> <b>洗稿</b> 网盘链接先换占位符，出稿前回填你的链接
          </div>
          <div>
            <Tag>4</Tag> <b>质检</b> 原创度 / 合规极限词 / 与历史稿撞车，三道闸
          </div>
          <div>
            <Tag>5</Tag> <b>投草稿箱</b> draft/add 到这儿就停，<b style={{ color: "var(--danger)" }}>没有群发接口</b>
          </div>
        </div>
      </Card>
    </>
  );
}
