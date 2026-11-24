"""5 账号隔离不变量测试(全离线, 不发任何真实请求)。

背景: 2026-10-22 用户上了 5 个 mp 后台号(号A-号E, mp_accounts id 1-5),
明确要求"隔离开分清楚"。这里把隔离钉成不变量, 分两面:

  A 面 —— 不能串: A 的 cookie/指纹/草稿不落去 B
    1. session 按号重建, 两个号的 cookie 零交叉;
    2. 设备指纹按 bizuin 派生 —— 同号稳定、异号不同(多号共用一个指纹
       等于告诉微信"这些号在同一台设备上", 是号矩阵最忌讳的信号);
    3. 建草稿表单里的 token/fingerprint 全部来自同一个 acct 对象;
    4. 显式指定不存在的号(99) → 报错, 绝不退回默认号。

  B 面 —— 不能糊: 每号自己的账要算清
    5. account_id=0(CLI"没指定"的默认值)归一成默认号, 不停留在影子号 0
       —— 不停留就不会出现"出稿记 0、投放报未配置、防重投失效"三连;
    6. 防重复投按**真实投放号**反查: mark_pushed 记 5 就拦 5、不拦 3;
    7. runner 投放成功后把任务 account_id 回写成 res.account_id
       (不回写则 mark_pushed 登记 0, 防重投对真实号永远失效)。
"""
from __future__ import annotations

import pytest

from config.settings import settings
from core import db as _db
from pipeline import benchmark as _benchmark
from pipeline import runner
from pipeline.rewriter import RewriteOutput, Section
from publishers import dispatch, mp_draft, mp_store
from publishers.mp_session import MPAccount, session_from
from publishers.wechat_draft import DraftError, DraftResult, NotConfigured
from sources.mp_fetcher import Article
from sources.redian_source import Candidate


# ---------------------------------------------------------------- 造数据
def _mp(aid: int) -> MPAccount:
    return MPAccount(id=aid, name=f"号{chr(64 + aid)}", token=f"tk{aid}",
                     bizuin=f"bizuin{aid}", cookies={"slave_sid": f"sid{aid}"})


@pytest.fixture
def no_official(monkeypatch):
    """没有任何官方凭证(复刻 accounts 表 0 行 + .env 无 appsecret 的现状)。"""
    monkeypatch.setattr(dispatch._accounts, "default_account", lambda: None)
    monkeypatch.setattr(dispatch._accounts, "get", lambda aid: None)


@pytest.fixture
def matrix(monkeypatch, no_official):
    """5 个 mp 后台号(复刻当前 data/gzhzdfw.db 真实分布: id 1-5)。"""
    accts = {i: _mp(i) for i in range(1, 6)}
    monkeypatch.setattr(mp_store, "list_all", lambda: list(accts.values()))
    monkeypatch.setattr(mp_store, "default", lambda: accts[1])
    monkeypatch.setattr(mp_store, "get", lambda aid: accts.get(int(aid)))
    return accts


@pytest.fixture
def cookie_push(monkeypatch):
    """拦掉真正建草稿, 记录调用参数。"""
    seen: dict = {}

    def fake_create(acct, title, html, digest="", author="", cover_url="", allow_browser=True):
        seen.update(acct=acct, title=title, html=html, digest=digest,
                    author=author, cover_url=cover_url)
        return mp_draft.DraftResult(ok=True, media_id="mid_cookie", via="http")

    monkeypatch.setattr(mp_draft, "create_draft", fake_create)
    return seen


# ------------------------------------------------ A 面: 不能串
def test_session_cookies_never_cross_accounts():
    """两个号的 session 由各自的 cookie 重建, 值域零交叉。"""
    a = MPAccount(id=1, name="号A",
                  cookies={"slave_sid": "sidA", "data_ticket": "tickA"})
    b = MPAccount(id=2, name="号B",
                  cookies={"slave_sid": "sidB", "data_ticket": "tickB"})
    sa, sb = session_from(a), session_from(b)
    va = {c.value for c in sa.cookies}
    vb = {c.value for c in sb.cookies}
    assert va == {"sidA", "tickA"}, "号A 的 session 里只许有号A 的 cookie"
    assert vb == {"sidB", "tickB"}, "号B 的 session 里只许有号B 的 cookie"
    assert not (va & vb), "两个号的 cookie 值不允许有任何交集"


def test_session_ignores_environment_proxy(monkeypatch):
    """环境变量里的代理**不许**劫持账号级出口。

    2026-11-24 实测事故：某代理客户端留下 `HTTPS_PROXY=http://127.0.0.1:22787`，
    客户端一关端口无人监听 → 13 个号续期同时报 `ProxyError 积极拒绝`，
    而账号自己的 socks 代理根本没被用上（requests 的 merge_setting 会把
    环境代理 update 到 session.proxies 之上）。
    后台上号矩阵要求"每号固定 IP"，所以出口只能由账号配置决定。
    """
    import requests

    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:22787")
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:22787")
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    a = MPAccount(id=1, name="号A", bizuin="bz1",
                  proxy="socks5h://u:p@tx01.example.com:47890",
                  cookies={"slave_sid": "sidA"})
    s = session_from(a)
    assert s.trust_env is False, "MP 会话必须关掉 trust_env"
    prep = requests.Request("GET", "https://mp.weixin.qq.com/").prepare()
    resolved = requests.utils.resolve_proxies(prep, s.proxies, s.trust_env)
    assert "22787" not in str(resolved), f"环境代理劫持了出口: {resolved}"
    assert resolved["https"] == a.proxy

    # 没配代理的号必须真的直连，不能被环境代理偷偷接管
    b = MPAccount(id=2, name="号B", bizuin="bz2", cookies={"slave_sid": "sidB"})
    sb = session_from(b)
    assert requests.utils.resolve_proxies(prep, sb.proxies, sb.trust_env) == {}


def test_fingerprint_per_account(monkeypatch):
    """指纹按 bizuin 派生: 同号稳定(像同一台电脑), 异号不同。"""
    monkeypatch.delenv("MP_FINGERPRINT", raising=False)
    a, a2, b = _mp(1), _mp(1), _mp(2)
    assert mp_draft._fingerprint(a) == mp_draft._fingerprint(a2)
    assert mp_draft._fingerprint(a) != mp_draft._fingerprint(b)
    # 同名不同 bizuin 也必须不同(名字只是展示字段, 不能当种子兜底)
    same_name = MPAccount(id=9, name="号A", token="t", bizuin="other",
                          cookies={"slave_sid": "x"})
    assert mp_draft._fingerprint(same_name) != mp_draft._fingerprint(a)


def test_build_form_uses_own_account_credentials():
    """建草稿表单里 token/fingerprint 全部来自传入的同一个 acct。"""
    a, b = _mp(1), _mp(2)
    form_a = dict(mp_draft.build_form(a, "标题", "<p>正文</p>"))
    form_b = dict(mp_draft.build_form(b, "标题", "<p>正文</p>"))
    assert form_a["token"] == "tk1" and form_b["token"] == "tk2"
    assert form_a["fingerprint"] == mp_draft._fingerprint(a)
    assert form_b["fingerprint"] == mp_draft._fingerprint(b)
    assert form_a["fingerprint"] != form_b["fingerprint"]
    assert "tk2" not in form_a.values() and "tk1" not in form_b.values()


def test_explicit_missing_account_never_falls_back(matrix):
    """指定了没登录态的号(99) ⇒ 报错, 绝不悄悄投到默认号。"""
    assert dispatch.route_of(99) == ""
    with pytest.raises(NotConfigured):
        dispatch.push_draft("标题", "<p>正文</p>", account_id=99)


# ------------------------------------------------ B 面: 不能糊
def test_zero_means_default_account_not_shadow(matrix):
    """account_id=0(CLI 默认值)归一成默认号, 不停留在影子号 0。

    ★ 修前: 0 在两套账号表里都查不到 ⇒ 出稿全记 account_id=0、
      投放报 NotConfigured、mark_pushed 登记 0 而防重投按真实号反查
      ⇒ 同一篇能反复投进同一个号。影子号是 5 号矩阵里最坏的形态:
      不串号, 但每个号都有一本糊账。
    """
    assert dispatch._cookie_account(0) is matrix[1], "0 应落到默认号(号A)"
    assert dispatch.route_of(0) == dispatch.ROUTE_COOKIE
    assert dispatch._target_id(0) == 1
    res = dispatch.push_draft("标题", "<p>正文</p>", account_id=0, dry_run=True)
    assert res.account_id == 1 and res.account_name == "号A"


def _seed_task(tmp_path, monkeypatch, html_path="/out/iso.html") -> int:
    """建一条带 html_path 的任务, 返回 id。"""
    monkeypatch.setattr(settings, "db_path", str(tmp_path / "iso.db"))
    t = _db.Task(article_id=888001, variant_no=1, style="practical",
                 theme="green", mode="expand", account_id=0, kind="resource",
                 src_title="原文", new_title="成稿", src_url="")
    t.html_path = html_path
    return _db.upsert_task(t)


def test_duplicate_guard_matches_real_pushed_account(tmp_path, monkeypatch,
                                                     matrix, cookie_push):
    """mark_pushed 记 5 就拦 5、不拦 3 —— 防重投的键必须是真实投放号。"""
    tid = _seed_task(tmp_path, monkeypatch)
    _db.mark_pushed(tid, 5, "m5")
    with pytest.raises(DraftError) as ei:
        dispatch.push_draft("标题", "<p>正文</p>", account_id=5,
                            source="/out/iso.html")
    assert "账号 id=5" in str(ei.value)
    # 同一个资源投另一个号是矩阵打法(各自配额), 不该被拦
    res = dispatch.push_draft("标题", "<p>正文</p>", account_id=3,
                              source="/out/iso.html")
    assert res.media_id == "mid_cookie" and res.account_id == 3


def test_zero_guard_blocks_after_default_account_marked(tmp_path, monkeypatch,
                                                        matrix, cookie_push):
    """默认号(号A=1)标记已投后, account_id=0 的投放必须被拦。

    修前 _target_id(0)=0, 而 pushed_accounts 里是 {1} ⇒ 0 not in {1}
    ⇒ 不拦 ⇒ 同一篇反复投进号A。这条钉住归一化的实际收益。
    """
    tid = _seed_task(tmp_path, monkeypatch)
    _db.mark_pushed(tid, 1, "m1")
    with pytest.raises(DraftError):
        dispatch.push_draft("标题", "<p>正文</p>", account_id=0,
                            source="/out/iso.html")


# ------------------------------------------------ scheduler 轮转目标
def test_rotation_targets_fall_back_to_mp_accounts(monkeypatch, matrix):
    """`cron --all-accounts` 在纯 mp 矩阵下必须轮到 5 个后台号。

    ★ 修前只认 accounts 表(官方, 当前空) ⇒ 直接返回 1「没有可用的账号」,
      5 号轮转不存在。修后回退 mp_store, targets=[1..5]。
    """
    from pipeline import scheduler

    monkeypatch.setattr("core.accounts.list_accounts", lambda: [])
    assert scheduler.rotation_targets(True) == [1, 2, 3, 4, 5]
    # 单号路径: 0 → 默认号真实 id; 显式 id 原样
    assert scheduler.rotation_targets(False, 0) == [1]
    assert scheduler.rotation_targets(False, 3) == [3]


# ------------------------------------------------ nurture 入口归一
def test_nurture_generate_normalizes_zero(monkeypatch, matrix):
    """nurture.generate(account_id=0) 的养号节奏/任务归属必须落默认号。"""
    from pipeline import nurture

    seen: dict = {}
    monkeypatch.setattr(nurture, "status",
                        lambda aid: seen.update(aid=aid) or {
                            "enabled": False, "due": False, "last_text": "",
                            "next_text": "", "days_left": 0, "count": 0,
                            "interval_days": 3, "directions": 0})
    assert nurture.generate(account_id=0) == []
    assert seen["aid"] == 1, "0 必须归一成默认号(号A)的真实 id"


# ------------------------------------------------ decider 入口归一
def test_decider_apply_normalizes_zero_to_default_account(monkeypatch, matrix):
    """decider.apply(account_id=0) 的评估口径必须是默认号的真实 id。

    ★ 不停留影子号 0 的理由: evaluate 里按号算配额/进度/own_titles,
      记在 0 上 = 号A-号E 各各一本糊账, 配额永远用不完、历史标题永远看不见。
    """
    from pipeline import decider

    seen: dict = {}
    monkeypatch.setattr(decider, "evaluate",
                        lambda **kw: seen.update(kw) or [])
    decider.apply(limit=1, days=7, push=False, account_id=0)
    assert seen.get("account_id") == 1, "0 必须归一成默认号(号A)的真实 id"
    # 显式指定别的号时不动
    seen.clear()
    decider.apply(limit=1, days=7, push=False, account_id=3)
    assert seen.get("account_id") == 3


# ------------------------------------------------ runner 回写真实投放号
def test_runner_writes_back_real_account_after_push(tmp_path, monkeypatch, matrix):
    """account_id=0 出稿 + 投放成功后, 任务与 pushed_accounts 都记真实号。

    两层归一 + 一层回写:
    1. runner.process 入口把 0 归一成默认号(号A=1) —— 任务归属不停留影子号;
    2. push_draft 收到的已是真实号 1;
    3. 投放返回 res.account_id=5 时(如排障强制投了别的号), t.account_id 回写成 5,
       mark_pushed 登记 5 —— 不回写则防重投按真实号反查永远查不到。
    """
    monkeypatch.setattr(settings, "db_path", str(tmp_path / "run.db"))
    monkeypatch.setattr(runner, "_outputs", lambda: tmp_path)
    monkeypatch.setattr(runner, "benchmark", _benchmark)  # 占位, 下面细粒度打桩
    monkeypatch.setattr(_benchmark, "profile", lambda cd, **kw: _benchmark.Profile())
    monkeypatch.setattr(
        runner, "fetch_article",
        lambda url: Article(url=url, title="整理网盘文件的几个习惯", author="号X",
                            text="原文内容。" * 120, source="test", word_count=480,
                            images=["https://mmbiz.qpic.cn/mmbiz/a.jpg"]))
    out = RewriteOutput(
        title="网盘文件整理习惯", digest="按项目建文件夹, 定期清理重复",
        tokens=1,
        sections=[
            Section(type="heading", text="一、先建文件夹结构", level=2),
            Section(type="paragraph",
                    text="网盘用久了会乱, 文件和照片堆在一起, 找的时候只能凭记忆翻。 "
                         "按项目建文件夹, 命名带上日期, 局面就会好很多。 "
                         "再给常用的资料单独放一层, 找起来就不用一层层点进去。"),
            Section(type="paragraph",
                    text="完整的整理清单可以看这里: [[LINK:0]]"),
            Section(type="paragraph",
                    text="清理重复文件也是要紧事。同一个文件存了好几份, 既占空间又容易搞混。 "
                         "每周五花十分钟过一遍, 把明显重复的删掉, 只留最新的那一份。 "
                         "重要的东西多端备份一次, 就不怕单点失效。"),
            Section(type="list", items=["按项目建文件夹, 命名带日期",
                                        "每周五花十分钟清理重复文件",
                                        "重要的多端备份, 防止单点失效"]),
        ])
    monkeypatch.setattr(runner, "rewrite", lambda **kw: out)

    seen: dict = {}

    def fake_push(**kw):
        seen.update(kw)
        # ★ DraftResult 没有 ok 字段(只有 media_id/title/img_replaced/verified/
        #   message/account_id/account_name) —— 成败看 media_id 非空。
        return DraftResult(media_id="m5", account_id=5,
                           account_name="号E", verified=True, message="ok")

    monkeypatch.setattr(runner.draft_sink, "push_draft", fake_push)

    cd = Candidate(article_id=888002, title="整理网盘文件的几个习惯",
                   url="https://mp.weixin.qq.com/s/iso", author="号X",
                   content="x" * 500, publish_at="",
                   pan_urls=["https://pan.quark.cn/s/A"],
                   my_pan_urls=["https://pan.quark.cn/s/B"],
                   res_key="k888", score=90.0, origin="redian")
    tasks = runner.process(cd, variants=1, push=True, account_id=0)

    assert len(tasks) == 1, tasks
    t = tasks[0]
    assert t.status == "drafted", f"{t.status}: {t.error}"
    # 入口归一: CLI 默认值 0 → 默认号(号A=1)的真实 id
    assert seen["account_id"] == 1, "push_draft 收到的必须是归一后的真实号"
    # 投放返回的号与传入不一致时(排障/路由变化), 任务与登记都回写成真实投放号
    assert t.account_id == 5, "投放成功后任务 account_id 必须回写成真实号"
    assert t.draft_media_id == "m5"
    with _db.session() as c:
        row = c.execute("SELECT pushed_accounts FROM rewrite_tasks WHERE id=?",
                        (t.id,)).fetchone()
    assert _db.pushed_ids(str(row[0] or "")) == {5}, \
        f"pushed_accounts 登记的不是真实投放号: {row[0]!r}"
