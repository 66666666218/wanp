"""gzhzdfw 本地控制台 —— 【已废弃, 仅作回退保留】

新版网站已取代本文件:
    后端  server/  (FastAPI)      →  python -m server.main    http://127.0.0.1:8787
    前端  frontend/ (React+Vite)  →  构建产物在 web/dist, 由后端同源托管

保留原因: 万一新版前端坏了, 这个单文件 Flask 版还能选稿/洗稿/投草稿。
不要再往里加功能 —— 所有新改动都去 server/ 和 frontend/。

启动: python -m web.app  →  http://127.0.0.1:8777
功能: 选稿 → 一键洗稿 → 预览 → 一键投公众号草稿箱(不群发)
"""
from __future__ import annotations

import threading

_lock = threading.Lock()   # 洗稿任务串行锁
from pathlib import Path

from jinja2 import DictLoader

from flask import Flask, jsonify, redirect, render_template_string, request, url_for

from config.settings import settings
from core.log import cost_estimate, setup as _log_setup
from core import db
from sources import redian_source

app = Flask(__name__)
_jobs: dict[str, str] = {}   # job_id -> 状态文案


TPL = """
<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>gzhzdfw · 公众号二创控制台</title>
<style>
 *{box-sizing:border-box}
 body{margin:0;background:#f5f6f8;color:#1f2328;font:14px/1.6 -apple-system,BlinkMacSystemFont,'Segoe UI','Microsoft YaHei',sans-serif}
 header{background:#fff;border-bottom:1px solid #e5e7eb;padding:14px 24px;display:flex;align-items:center;gap:16px;position:sticky;top:0;z-index:10}
 header h1{font-size:17px;margin:0;font-weight:600}
 nav a{margin-right:14px;color:#57606a;text-decoration:none;padding:5px 10px;border-radius:6px}
 nav a.on{background:#07c160;color:#fff}
 .wrap{max-width:1180px;margin:0 auto;padding:20px 24px 60px}
 .card{background:#fff;border:1px solid #e5e7eb;border-radius:10px;padding:18px 20px;margin-bottom:18px}
 h2{font-size:15px;margin:0 0 14px;font-weight:600}
 table{width:100%;border-collapse:collapse}
 th,td{padding:9px 10px;text-align:left;border-bottom:1px solid #f0f1f3;vertical-align:top}
 th{color:#57606a;font-weight:600;font-size:13px;background:#fafbfc}
 tr:hover td{background:#fafbfc}
 .btn{background:#07c160;color:#fff;border:0;padding:8px 16px;border-radius:6px;cursor:pointer;font-size:14px}
 .btn:hover{opacity:.88}
 .btn.gray{background:#57606a}
 .btn.line{background:#fff;color:#07c160;border:1px solid #07c160}
 .tag{display:inline-block;padding:1px 7px;border-radius:4px;font-size:12px;background:#eef0f2;color:#57606a}
 .tag.ok{background:#e6f6ec;color:#1a7f37}
 .tag.warn{background:#fff5e6;color:#9a6700}
 .tag.err{background:#ffebe9;color:#cf222e}
 .row{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin-bottom:12px}
 input[type=text],input[type=number],select{padding:7px 10px;border:1px solid #d0d7de;border-radius:6px;font-size:14px}
 .muted{color:#7a8288;font-size:13px}
 .grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(240px,1fr));gap:12px}
 .stat{background:#fff;border:1px solid #e5e7eb;border-radius:10px;padding:14px 16px}
 .stat b{display:block;font-size:24px;margin-bottom:2px}
 .empty{padding:30px;text-align:center;color:#7a8288}
</style></head><body>
<header>
  <h1>公众号二创控制台</h1>
  <nav>
    <a class="{{ 'on' if tab=='pick' }}" href="{{ url_for('index') }}">选稿洗稿</a>
    <a class="{{ 'on' if tab=='done' }}" href="{{ url_for('done') }}">成稿 / 投草稿</a>
    <a class="{{ 'on' if tab=='agent' }}" href="{{ url_for('agent') }}">智能决策</a>
    <a class="{{ 'on' if tab=='cfg' }}" href="{{ url_for('cfg') }}">配置自检</a>
  </nav>
  <span class="muted" style="margin-left:auto">只投草稿 · 永不群发</span>
</header>
<div class="wrap">{% block body %}{% endblock %}</div>
</body></html>
"""

INDEX = """
{% extends "base.html" %}{% block body %}
<div class="grid" style="margin-bottom:16px">
  <div class="stat"><b>{{ stats.cand }}</b><span class="muted">待洗候选</span></div>
  <div class="stat"><b>{{ stats.swapped }}</b><span class="muted">数据源已换链</span></div>
  <div class="stat"><b>{{ stats.pending }}</b><span class="muted">未换链(需转存)</span></div>
  <div class="stat"><b>{{ stats.rewritten }}</b><span class="muted">已出稿</span></div>
  <div class="stat"><b>{{ stats.drafted }}</b><span class="muted">已投草稿</span></div>
  <div class="stat"><b>{{ stats.cost }}</b><span class="muted">累计成本({{ stats.tokens }} tokens)</span></div>
</div>
<div class="card">
  <h2>候选选题（来自 redian，已按价值打分）</h2>
  <form method="get" class="row">
    <input type="number" name="days" value="{{ days }}" style="width:90px" title="天数">
    <span class="muted">天内</span>
    <input type="text" name="keyword" value="{{ keyword }}" placeholder="标题关键词" style="width:180px">
    <select name="only_swapped">
      <option value="1" {% if only_swapped %}selected{% endif %}>只看已换链</option>
      <option value="0" {% if not only_swapped %}selected{% endif %}>全部</option>
    </select>
    <button class="btn gray">筛选</button>
  </form>
  <form method="post" action="{{ url_for('run') }}" id="f">
    <div class="row">
      <select name="variants"><option value="1">每篇 1 版</option><option value="3" selected>每篇 3 版（推荐）</option><option value="5">每篇 5 版</option></select><select name="mode"><option value="auto">风格：按版本轮换</option><option value="practical">只出干货版</option><option value="hype">只出种草版</option><option value="deep">只出深度版</option></select>
      <select name="theme"><option value="auto">排版：按版本轮换</option><option value="green">统一清新绿</option><option value="blue">统一理性蓝</option><option value="warm">统一暖橙</option></select>
      <input type="text" name="instruction" placeholder="附加要求（可空）" style="flex:1;min-width:200px">
      <label class="muted"><input type="checkbox" name="push" value="1"> 洗完直接投草稿箱</label>
      <button class="btn">一键洗稿（选中项）</button>
    </div>
    <table>
      <tr><th style="width:34px"><input type="checkbox" onclick="document.querySelectorAll('.c').forEach(c=>c.checked=this.checked)"></th>
          <th>ID</th><th>标题</th><th>评分</th><th>阅读</th><th>换链</th><th>正文</th></tr>
      {% for c in cands %}
      <tr>
        <td><input type="checkbox" class="c" name="ids" value="{{ c.article_id }}"></td>
        <td class="muted">{{ c.article_id }}</td>
        <td><a href="{{ c.url }}" target="_blank" style="color:#1f2328;text-decoration:none">{{ c.title }}</a>
            <div class="muted">{{ c.author }}</div></td>
        <td>{{ c.score }}</td><td>{{ c.read_num or '-' }}</td>
        <td>{% if c.swapped %}<span class="tag ok">已换</span>{% else %}<span class="tag warn">未转存</span>{% endif %}</td>
        <td class="muted">{{ c.content|length }}字</td>
      </tr>
      {% endfor %}
    </table>
    {% if not cands %}<div class="empty">没有候选，放宽天数或关闭「只看已换链」</div>{% endif %}
  </form>
</div>
{% endblock %}
"""

DONE = """
{% extends "base.html" %}{% block body %}
<div class="card" style="display:flex;align-items:center;gap:12px">
  <h2 style="margin:0">成稿</h2>
  <form method="post" action="{{ url_for('push_all') }}" style="margin-left:auto">
    <button class="btn">把所有"安全"版本投进草稿箱</button></form>
  <span class="muted">只投原创度判定为安全且未投放过的版本</span>
</div>
{% for g in groups %}
<div class="card">
  <h2>#{{ g.aid }} · {{ g.src_title[:44] }}
      <span class="muted" style="font-weight:400">共 {{ g.variants|length }} 版</span></h2>
  <table>
    <tr><th style="width:36px">版</th><th>标题</th><th>风格</th><th>排版</th><th>图</th><th>字数</th><th>原创度</th><th>文风</th><th>撞车</th><th>合规</th><th>状态</th><th style="width:210px">操作</th></tr>
    {% for r in g.variants %}
    <tr style="{% if r['picked'] %}background:#f2fbf6{% endif %}">
      <td>{% if r['picked'] %}<b style="color:#1a7f37">★{{ r['variant_no'] }}</b>{% else %}{{ r['variant_no'] }}{% endif %}</td>
      <td>{{ r['new_title'] or r['src_title'] }}
          {% if r['error'] %}<div class="tag err">{{ r['error'][:70] }}</div>{% endif %}</td>
      <td><span class="tag">{{ style_names.get(r['style'], r['style'] or '-') }}</span></td>
      <td>{{ theme_names.get(r['theme'], r['theme'] or '-') }}</td>
      <td>{{ r['image_count'] }}</td>
      <td>{{ r['word_count'] }}</td>
      <td>{% set ol = r['orig_level'] or '' %}
          {% if ol == 'safe' %}<span class="tag ok">{{ r['orig_score'] }} 安全</span>
          {% elif ol == 'review' %}<span class="tag warn">{{ r['orig_score'] }} 复核</span>
          {% elif ol == 'risk' %}<span class="tag err">{{ r['orig_score'] }} 高风险</span>
          {% else %}<span class="muted">-</span>{% endif %}</td>
      <td>{% set fl = r['flavor_score'] or 0 %}
          {% if fl >= 100 %}<span class="tag ok">自然</span>
          {% elif fl >= 85 %}<span class="tag">{{ fl }}</span>
          {% elif fl > 0 %}<span class="tag warn">{{ fl }} AI味</span>
          {% else %}<span class="muted">-</span>{% endif %}</td>
      <td>{% if r['dup'] %}<span class="tag warn" title="与已出过的稿高度相似">{{ (r['dup']|float*100)|round|int }}%</span>{% else %}<span class="muted">-</span>{% endif %}</td>
      <td>{% set cp = r['compliance'] or 'clean' %}
          {% if cp == 'clean' %}<span class="tag ok">通过</span>
          {% elif cp == 'warn' %}<span class="tag warn">极限词</span>
          {% else %}<span class="tag err">红线</span>{% endif %}</td>
      <td>{% if r['status']=='drafted' %}<span class="tag ok">已投草稿</span>
          {% elif r['status']=='rewritten' %}<span class="tag">已出稿</span>
          {% elif r['status']=='failed' %}<span class="tag err">失败</span>
          {% else %}<span class="tag">{{ r['status'] }}</span>{% endif %}</td>
      <td style="white-space:nowrap">
        {% if r['html_path'] %}
          <a class="btn line" href="{{ url_for('preview', aid=r['article_id'], v=r['variant_no']) }}" target="_blank">预览</a>
          <form method="post" action="{{ url_for('pick', aid=r['article_id'], v=r['variant_no']) }}" style="display:inline">
            <button class="btn {% if not r['picked'] %}gray{% endif %}">选这版</button></form>
          {% if r['status']!='drafted' %}
          <form method="post" action="{{ url_for('push', aid=r['article_id'], v=r['variant_no']) }}" style="display:inline">
            <button class="btn">投草稿</button></form>{% endif %}
        {% else %}<span class="muted">无成稿</span>{% endif %}
        {% if r['draft_media_id'] %}<div class="muted" style="margin-top:4px">{{ r['draft_media_id'][:20] }}…</div>{% endif %}
      </td>
    </tr>
    {% endfor %}
  </table>
</div>
{% endfor %}
{% if not groups %}<div class="empty">还没有成稿，去「选稿洗稿」跑几篇</div>{% endif %}
{% endblock %}
"""

CFG = """
{% extends "base.html" %}{% block body %}
<div class="card"><h2>配置自检</h2>
<table>
{% for k,v,ok in items %}
<tr><td style="width:220px">{{ k }}</td><td>{% if ok %}<span class="tag ok">{{ v }}</span>{% else %}<span class="tag err">{{ v }}</span>{% endif %}</td></tr>
{% endfor %}
</table>
<p class="muted" style="margin-top:14px">
配置写在 <code>D:\\code\\gzhzdfw\\.env</code>（复制 .env.example）。<br>
公众号投放前提：<b>已认证</b>订阅号/服务号，且本机出口 IP 已加入公众号后台 IP 白名单。
</p></div>
<div class="card"><h2>说明</h2>
<p class="muted">
数据源只读 redian 的 SQLite，不会改动 redian 任何数据。<br>
成稿存于 <code>outputs/</code>，投草稿只调 <code>draft/add</code>，<b>不调用群发接口</b>，最终发布由你在公众号后台人工确认。
</p></div>
{% endblock %}
"""

RESULT = """
{% extends "base.html" %}{% block body %}
<div class="card"><h2>任务已提交</h2>
<p class="muted">{{ msg }}</p>
<p><a href="{{ url_for('jobs') }}">查看进度 →</a> · <a href="{{ url_for('done') }}">成稿列表</a></p>
</div>{% endblock %}
"""

JOB = """
{% extends "base.html" %}{% block body %}
<div class="card">
  <h2>洗稿进度</h2>
  <p>{% if done %}<span class="tag {% if ok %}ok{% else %}err{% endif %}">{{ state }}</span>
     {% else %}<span class="tag warn">{{ state }}</span>{% endif %}</p>
  {% if not done %}<p class="muted">页面每 3 秒自动刷新。</p>{% endif %}
  <p><a href="{{ url_for('done') }}">查看成稿 →</a></p>
</div>{% endblock %}
"""




def _stats() -> dict:
    st = db.stats()
    with db.session() as c:
        rows = list(c.execute("SELECT status FROM rewrite_tasks"))
    done = db.processed_ids()
    src = redian_source.counts(days=90)
    cands = redian_source.list_candidates(days=90, limit=2000, only_swapped=True,
                                          exclude_ids=done)
    return {
        "cand": len(cands),
        "swapped": src["swapped"],
        "pending": src["pending"],
        "rewritten": len([r for r in rows if r[0] in ("rewritten", "drafted")]),
        "drafted": len([r for r in rows if r[0] == "drafted"]),
        "tokens": st.get("tokens", 0),
        "cost": cost_estimate(st.get("tokens", 0)),
    }


# 布局模板: 供各页面 {% extends "base.html" %} 继承
app.jinja_loader = DictLoader({"base.html": TPL})


@app.route("/")
def index():
    days = int(request.args.get("days", 7))
    keyword = request.args.get("keyword", "")
    only_swapped = request.args.get("only_swapped", "1") == "1"
    done = db.processed_ids()
    cands = redian_source.list_candidates(
        days=days, only_swapped=only_swapped, keyword=keyword, limit=40, exclude_ids=done
    )
    return render_template_string(INDEX, tab="pick", cands=cands, days=days,
                                  keyword=keyword, only_swapped=only_swapped, stats=_stats())


@app.route("/run", methods=["POST"])
def run():
    ids = [int(x) for x in request.form.getlist("ids")]
    variants = int(request.form.get("variants", 1))
    mode = request.form.get("mode", "auto")
    theme = request.form.get("theme", "auto")
    push = request.form.get("push") == "1"
    instruction = request.form.get("instruction", "")
    if not ids:
        return redirect(url_for("index"))

    def work():
        from core.log import log as logf
        from pipeline.runner import process
        from sources.redian_source import list_candidates
        try:
            # 串行锁: 避免两次提交并发算出相同的 variant_no
            with _lock:
                pool = {c.article_id: c for c in list_candidates(days=0, only_swapped=False,
                                                                 limit=5000)}
                for n, i in enumerate(ids, 1):
                    cd = pool.get(i)
                    if not cd:
                        _jobs["last"] = f"跳过 {i}(不在候选池)"
                        continue
                    _jobs["last"] = f"进行中 {n}/{len(ids)}: {cd.title[:24]}"
                    process(cd, variants=variants, style=mode, push=push,
                            extra_instruction=instruction, theme=theme)
            _jobs["last"] = f"done:{len(ids)}"
        except Exception as e:  # noqa: BLE001
            # 后台线程里的异常不会冒泡到页面, 不接住就是"已提交但永远没结果"
            _jobs["last"] = f"error:{e}"
            logf(f"后台洗稿线程异常: {e}")

    threading.Thread(target=work, daemon=True).start()
    return render_template_string(RESULT, tab="pick",
                                  msg=f"已启动后台洗稿：{len(ids)} 篇（{mode} 模式{'，完成后自动投草稿' if push else ''}）。刷新「成稿」页查看进度。")


STYLE_NAMES = {"practical": "实用干货", "hype": "种草推荐", "deep": "深度解读", "auto": "通用"}
THEME_NAMES = {"green": "清新绿", "blue": "理性蓝", "warm": "暖橙"}


# ---------------------------------------------------------------- 智能决策页
AGENT = """
{% extends "base.html" %}{% block body %}
<div class="grid" style="margin-bottom:16px">
  <div class="stat"><b>{{ quota.used }}/{{ quota.cap }}</b><span class="muted">今日已推进 / 每日配额</span></div>
  <div class="stat"><b>{{ quota.pub }}</b><span class="muted">建议今天发</span></div>
  <div class="stat"><b>{{ quota.hold }}</b><span class="muted">先存着</span></div>
  <div class="stat"><b>{{ quota.skip }}</b><span class="muted">不值得发</span></div>
  <div class="stat"><b>{{ quota.drafted }}</b><span class="muted">今天已投草稿</span></div>
</div>

<div class="card">
  <h2>决策依据 · 需求侧信号源</h2>
  <table>
    <tr><th>来源</th><th>近 {{ days }} 天条数</th><th>权重</th><th>状态</th></tr>
    {% for s in srcs %}
    <tr><td>{{ s.label }}</td><td>{{ s.rows }}</td><td>{{ s.weight }}</td>
        <td>{% if s.stale %}<span class="tag err">无近期数据 · 已剔除</span>{% else %}<span class="tag ok">在更新</span>{% endif %}</td></tr>
    {% endfor %}
  </table>
  <p class="muted" style="margin:10px 0 0">
    七个因子加权：需求强度 26% · 供给热度 18% · 对标验证 14% · 变现力 14% · 时效 12% · 账号匹配 8% · 风险 8%。
    分数 ≥ {{ pass_line }} 才建议发，≥ {{ hold_line }} 先存着，其余弃。
  </p>
</div>

<div class="card">
  <h2>今天的决策</h2>
  <div class="row">
    <form method="get" class="row" style="margin:0">
      <span class="muted">回看</span>
      <input type="number" name="days" value="{{ days }}" style="width:80px">
      <span class="muted">天</span>
      <button class="btn gray">重新评估</button>
    </form>
    <form method="post" action="{{ url_for('agent_apply') }}" style="margin:0">
      <input type="hidden" name="days" value="{{ days }}">
      <button class="btn" {% if not quota.pub %}disabled style="opacity:.45"{% endif %}>按这个方案出稿</button>
      <button class="btn line" name="push" value="1" {% if not quota.pub %}disabled style="opacity:.45"{% endif %}>出稿并投草稿箱</button>
      {% if quota.full %}<button class="btn gray" name="force" value="1"
        onclick="return confirm('今日配额已用完（{{ quota.used }}/{{ quota.cap }}），确定再出 {{ quota.would }} 篇？')">仍要出（忽略配额）</button>{% endif %}
    </form>
  </div>
  {% if quota.full %}
  <p style="margin:0 0 12px;padding:10px 12px;background:#fff5e6;border-left:3px solid #d4a72c;border-radius:4px">
    今日已推进 <b>{{ quota.used }}</b> 篇，达到每日配额 {{ quota.cap }} 篇，所以分数够的 {{ quota.would }} 篇全部顺延到明天（不是它们不值得发）。
    想现在就发，点「仍要出」。
  </p>
  {% endif %}
  <table>
    <tr><th>结论</th><th>分数</th><th>选题</th><th>因子</th><th>理由链</th><th>落地</th></tr>
    {% for d in rows %}
    <tr>
      <td>
        {% if d.action == 'publish' %}<span class="tag ok">建议发</span>
        {% elif d.action == 'hold' %}<span class="tag warn">先存着</span>
        {% else %}<span class="tag err">弃</span>{% endif %}
        <div class="muted">{{ d.grade }} 级</div>
      </td>
      <td><b>{{ d.score }}</b></td>
      <td>
        <a href="{{ d.cd.url }}" target="_blank" style="color:#1f2328;text-decoration:none">{{ d.cd.title[:60] }}</a>
        <div class="muted">#{{ d.cd.article_id }} · {{ d.cat }} · {{ d.cd.author }}</div>
      </td>
      <td style="width:190px">
        {% for f in d.factors %}
        <div style="display:flex;align-items:center;gap:6px;font-size:12px;line-height:1.5">
          <span class="muted" style="width:52px">{{ f.label }}</span>
          <span style="flex:1;height:5px;background:#eef0f2;border-radius:3px;overflow:hidden">
            <span style="display:block;height:100%;width:{{ f.score }}%;background:{% if f.score >= 70 %}#07c160{% elif f.score >= 40 %}#d4a72c{% else %}#cf222e{% endif %}"></span>
          </span>
          <span style="width:22px;text-align:right">{{ f.score|round|int }}</span>
        </div>
        {% endfor %}
      </td>
      <td class="muted" style="max-width:250px">
        {% if d.blocks %}<span style="color:#cf222e">{{ d.blocks|join('；') }}</span><br>{% endif %}
        {% for p in d.pros()[:2] %}<div>＋ {{ p }}</div>{% endfor %}
        {% for c in d.cons()[:2] %}<div style="color:#9a6700">－ {{ c }}</div>{% endfor %}
      </td>
      <td class="muted">
        {% if d.variants %}{{ d.variants }} 版<br>{{ style_names.get(d.style, d.style) }}{% else %}—{% endif %}
      </td>
    </tr>
    {% endfor %}
  </table>
  {% if not rows %}<div class="empty">没有候选：redian 里还没有「已换取我方盘链」的文章，或时间窗口太短</div>{% endif %}
</div>
{% endblock %}
"""


@app.route("/agent")
def agent():
    """智能决策看板: 今天该发什么、为什么、发几版。"""
    from pipeline import decider
    from sources import demand

    days = int(request.args.get("days", 7))
    ds = decider.evaluate(days=days)
    rows = ds[:60]
    # 配额已满时 publish 全被降级成 hold, 页面必须解释清楚, 否则看起来像"今天没有值得发的"
    qualified = sum(1 for d in ds if not d.blocks and d.score >= settings.decide_pass)
    used, cap = db.advanced_today(), settings.quota_for(None)
    quota = {
        "used": used, "cap": cap, "full": used >= cap, "would": qualified,
        "drafted": db.drafted_today(),
        "pub": sum(1 for d in ds if d.action == "publish"),
        "hold": sum(1 for d in ds if d.action == "hold"),
        "skip": sum(1 for d in ds if d.action == "skip"),
    }
    return render_template_string(AGENT, tab="agent", rows=rows, quota=quota,
                                  srcs=demand.sources_report(settings.demand_days),
                                  days=days, pass_line=settings.decide_pass,
                                  hold_line=settings.decide_hold, style_names=STYLE_NAMES)


@app.route("/agent/apply", methods=["POST"])
def agent_apply():
    """按决策方案出稿(后台跑, 进度看 /jobs)。"""
    days = int(request.form.get("days", 7))
    push = request.form.get("push") == "1"
    force = request.form.get("force") == "1"

    def work():
        from core.log import log as logf
        from pipeline import decider
        try:
            with _lock:      # 与手动洗稿共用锁, 避免并发算出相同 variant_no
                res = decider.apply(days=days, push=push, force=force)
            _jobs["last"] = f"done:{res.get('tasks', 0)}"
        except Exception as e:  # noqa: BLE001
            _jobs["last"] = f"error:{e}"
            logf(f"决策出稿线程异常: {e}")

    threading.Thread(target=work, daemon=True).start()
    return render_template_string(
        RESULT, tab="agent",
        msg=f"已按智能决策启动出稿{'（忽略每日配额）' if force else ''}"
            f"{'，完成后自动投草稿箱' if push else ''}。进度见「成稿」页，或直接刷新本页。")


def _groups():
    """按 article_id 聚合成稿, 每篇下挂多个版本"""
    rows = db.list_tasks(300)
    out: dict[int, dict] = {}
    for r in rows:
        g = out.setdefault(r["article_id"], {"aid": r["article_id"],
                                             "src_title": r["src_title"], "variants": []})
        g["variants"].append(r)
    for g in out.values():
        g["variants"].sort(key=lambda x: x["variant_no"])
    return sorted(out.values(), key=lambda g: -g["aid"])


@app.route("/done")
def done():
    return render_template_string(DONE, tab="done", groups=_groups(),
                                  style_names=STYLE_NAMES, theme_names=THEME_NAMES)


@app.route("/jobs")
def jobs():
    """后台洗稿进度。后台线程没有界面反馈, 出错时用户只会看到"已提交"却等不到结果。"""
    st = _jobs.get("last", "")
    if st.startswith("done"):
        state, done, ok = "已完成", True, True
    elif st.startswith("error"):
        state, done, ok = "失败: " + st[6:][:200], True, False
    elif st:
        state, done, ok = st, False, True
    else:
        state, done, ok = "暂无任务", True, True
    refresh = "" if done else '<meta http-equiv="refresh" content="3">'
    html = render_template_string(JOB, tab="pick", state=state, done=done, ok=ok)
    return html.replace("</head>", f"{refresh}</head>") if refresh else html


@app.route("/preview/<int:aid>")
@app.route("/preview/<int:aid>/<int:v>")
def preview(aid: int, v: int | None = None):
    row = db.get_task(aid, v) if v else None
    if row is None:
        rows = db.list_tasks(50, article_id=aid)
        row = rows[-1] if rows else None
    if not row or not row["html_path"]:
        return "无成稿", 404
    p = Path(row["html_path"])
    pv = p.parent / f"{p.stem}_preview.html"
    return pv.read_text(encoding="utf-8") if pv.exists() else p.read_text(encoding="utf-8")


@app.route("/pick/<int:aid>/<int:v>", methods=["POST"])
def pick(aid: int, v: int):
    db.pick(aid, v)
    return redirect(url_for("done"))


@app.route("/push/<int:aid>/<int:v>", methods=["POST"])
def push(aid: int, v: int):
    from pipeline import cover_pick
    from publishers import dispatch, wechat_draft

    row = db.get_task(aid, v)
    if not row or not row["html_path"]:
        return redirect(url_for("done"))
    try:
        res = dispatch.push_draft(
            title=row["new_title"] or row["src_title"],
            html=Path(row["html_path"]).read_text(encoding="utf-8"),
            digest=row["digest"] or "",
            cover=cover_pick.cover_for_task(row).url,
            my_links=db.my_links_of(row),
            source=row["html_path"],
        )
        with db.session() as c:
            c.execute("UPDATE rewrite_tasks SET draft_media_id=?, status='drafted' WHERE id=?",
                      (res.media_id, row["id"]))
        # ★ 登记已投(dispatch 只读不写, 漏了就会重复投同一个号)
        db.mark_pushed(row["id"], res.account_id, res.media_id, row["html_path"])
    except Exception as e:  # noqa: BLE001
        with db.session() as c:
            c.execute("UPDATE rewrite_tasks SET error=? WHERE id=?", (str(e)[:400], row["id"]))
    return redirect(url_for("done"))


@app.route("/push-all", methods=["POST"])
def push_all():
    """批量投放: 每篇取其原创度 safe 且分数最高的版本"""
    from pipeline import cover_pick
    from publishers import dispatch, wechat_draft

    groups = _groups()
    n = 0
    for g in groups:
        # 三道闸: 已出稿 > 原创度 safe > 未命中合规红线(诱导/夸大)
        rows = [r for r in g["variants"]
                if r["status"] == "rewritten" and r["html_path"]
                and (r["orig_level"] or "") == "safe"
                and (r["compliance"] or "clean") != "block"]
        if not rows:
            continue
        # 同篇多版时优先"合规通过"的那版, 其次原创度/配图数
        best = max(rows, key=lambda r: (1 if (r["compliance"] or "clean") == "clean" else 0,
                                        r["orig_score"] or 0, r["image_count"] or 0))
        try:
            res = dispatch.push_draft(
                title=best["new_title"] or best["src_title"],
                html=Path(best["html_path"]).read_text(encoding="utf-8"),
                digest=best["digest"] or "",
                cover=cover_pick.cover_for_task(best).url,
                my_links=db.my_links_of(best),
                source=best["html_path"],
            )
            db.pick(best["article_id"], best["variant_no"])
            with db.session() as c:
                c.execute("UPDATE rewrite_tasks SET draft_media_id=?, status='drafted' WHERE id=?",
                          (res.media_id, best["id"]))
            db.mark_pushed(best["id"], res.account_id, res.media_id, best["html_path"])
            n += 1
        except Exception as e:  # noqa: BLE001
            with db.session() as c:
                c.execute("UPDATE rewrite_tasks SET error=? WHERE id=?", (str(e)[:300], best["id"]))
    return redirect(url_for("done"))


@app.route("/cfg")
def cfg():
    items = [
        ("redian 数据源", str(Path(settings.redian_db).exists()), Path(settings.redian_db).exists()),
        ("LLM API Key", "已配置" if settings.llm_api_key else "未配置", bool(settings.llm_api_key)),
        ("LLM 模型", settings.llm_model, True),
        ("公众号 AppID", settings.wx_appid or "未配置", bool(settings.wx_appid)),
        ("公众号 AppSecret", "已配置" if settings.wx_appsecret else "未配置", bool(settings.wx_appsecret)),
        ("群发开关", "关闭（只投草稿）" if not settings.wx_allow_freepublish else "开启",
         not settings.wx_allow_freepublish),
    ]
    return render_template_string(CFG, tab="cfg", items=items)


@app.route("/api/check")
def api_check():
    return jsonify({"db": Path(settings.redian_db).exists(), "llm": bool(settings.llm_api_key),
                    "wx": bool(settings.wx_appid and settings.wx_appsecret)})


if __name__ == "__main__":
    _log_setup()
    app.run("127.0.0.1", 8777, debug=False)
