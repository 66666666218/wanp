# -*- coding: utf-8 -*-
"""发布侧风控守卫(2026-11-10)。

这一天做的是"发布风控"专项,发现的问题都不是代码写错,而是**形态露馅**:

1. **零宽密度 0.3** —— 每字符三成概率塞零宽,实测存量素材占比 23%。
   哈希对抗只需要一个字节不同,密度再高收益为零;而"两成字符是隐形字符"
   这件事本身就是机器指纹。降到 0.04,并且发布前把存量脏文本重洗一遍。
2. **顶帖没间隔** —— Auto-Bump 每 20 分钟一轮、每帖上限 5 次,等于 100 分钟
   内自己连顶 5 次。平台看到的不是"作者回来看一眼",是"这个号在刷量"。
3. **顶帖候选无序** —— 旧帖(连已停用号的帖)永久占住 limit(5) 名额,
   新帖排不进来;而且拿 banned/need_verify 的号去试,等于给平台送"这个 IP
   还在动这个号"的信号。
"""
from __future__ import annotations

import inspect

from app.services import obfuscator as ob
from app.services.publisher import auto_bump
from app.services.scheduler import _run_bump


def test_restyle_reduces_zero_width() -> None:
    # 模拟旧密度造出来的脏文本:每 4 个字塞一个零宽 ≈ 20%
    dirty = "考研资料我整理了一批" * 40
    dirty = "".join(c + ("\u200b" if i % 4 == 0 else "") for i, c in enumerate(dirty))
    assert ob.zw_ratio(dirty) > 0.15
    clean = ob.restyle(dirty, 0.04)
    assert ob.zw_ratio(clean) < 0.06, f"重洗后仍超: {ob.zw_ratio(clean):.3f}"
    # 正文内容一个都不能丢
    assert ob.strip_zw(clean) == ob.strip_zw(dirty)


def test_restyle_keeps_urls_intact() -> None:
    dirty = "资料在这 https://pan.quark.cn/s/abc123 提取码 8888\u200b"
    out = ob.restyle(dirty, 0.3)      # 用高密度逼它,链接仍不许被插
    assert "https://pan.quark.cn/s/abc123" in out


def test_restyle_is_idempotent_in_ratio() -> None:
    """反复洗不会越洗越多(幂等)。

    ★ 样本要够大:注入是逐字符伯努利,样本小的时候两次随机结果的占比差
      能到 3 个百分点,测试会偶发假红(第一次跑就撞上过)。
    """
    text = "择校三个误区" * 300          # 2100 字,σ 足够小
    a = ob.restyle(text, 0.04)
    b = ob.restyle(a, 0.04)
    assert abs(ob.zw_ratio(a) - ob.zw_ratio(b)) < 0.02
    assert ob.strip_zw(a) == ob.strip_zw(b) == text


def test_needs_restyle_threshold() -> None:
    assert ob.needs_restyle("正常文本没有零宽" * 20) is False
    assert ob.needs_restyle("a\u200bb\u200bc\u200bd" * 20) is True


def test_bump_has_min_interval() -> None:
    """顶帖必须有最小间隔,否则 100 分钟内连顶 5 次 = 刷量。"""
    src = inspect.getsource(auto_bump)
    assert "bump_interval_min" in src
    assert "last_bump_at" in src


def test_bump_candidates_sorted_and_healthy_only() -> None:
    """候选要新帖优先、且只看可用号 —— 否则坏号旧帖会饿死新帖。"""
    src = inspect.getsource(_run_bump)
    assert "published_at.desc()" in src
    assert 'Account.state == "healthy"' in src


#: 引流闸的判据必须精确:拦"动作",不拦"名词"。
#: 库里真的有两条正常叙述提到公众号(讲转码 / 吐槽同行),按词拦就是误杀。
_GUARD_CASES = (
    ("资料都在主页简介,需要的自取", True),
    ("C组为了发公众号,又压了个500M版本", True),
    ("点开跳到某个公众号让你关注回复关键词", True),
    ("加微信 abc12345 发你全套", False),
    ("公众号回复 考研 领取", False),
    ("扫码进群,群里有全套", False),
    ("QQ群：123456789 自取", False),
    ("私信发你网盘链接", False),
)


def test_tieba_open_editor_reports_reason_code() -> None:
    """贴吧打开发帖编辑器必须**分原因**报错,不能一律"选择器需校准"。

    2026-11-11 实测:出口瞬断(`net::ERR_CONNECTION_CLOSED`)时,现场看到的
    错误是"没找到发帖入口(选择器需校准)" —— 归因指向选择器,真凶是网络。
    我当天差点去改选择器。**误导性的错误信息比没有更贵。**
    """
    from app.adapters.tieba import TiebaAdapter

    src = inspect.getsource(TiebaAdapter._open_editor)
    for code in ('return "net"', 'return "wall"', 'return "entry"', 'return ""'):
        assert code in src, f"缺原因码 {code}"
    # 连接失败要重试一次(出口偶发 RST,冷却几分钟就恢复)
    assert "range(2)" in src, "连接类失败没有重试"

    pub = inspect.getsource(TiebaAdapter._publish_in)
    assert "why = self._open_editor" in pub
    # net 不能被报成选择器问题,而且不该叫人去处理(等出口恢复即可)
    assert "连接被重置" in pub
    assert "选择器真的漂了" in pub, "入口没找到时也要说清不是网络问题"
    assert "needs_human=False" in pub, "net 失败不该挂人,应交给调度器重试"


def test_editor_open_requires_real_marker() -> None:
    """判"编辑器已开"必须用 placeholder 强特征,不能用裸 contenteditable。

    2026-11-11 14:31 的现场截图是反例:画面还是吧页、编辑器根本没开,错误
    却写"编辑器已开(正文区在)但找不到标题输入框"。原因是 `_open_editor`
    拿 `_BODY_SELECTORS` 的垫底项 `div[contenteditable='true']` 当成功判据 ——
    吧页上任何可编辑元素都能命中它。"点了没反应"于是被读成"已经开好了",
    接着必然在标题框上失败,**把真凶(入口没点开)栽给选择器**。

    这类误判最贵的地方不是发不出去,是人会照着错误信息去改一套本来没坏的
    选择器 —— 越改越坏。
    """
    from app.adapters import tieba

    # 强特征只认两条 Quill placeholder
    assert tieba._EDITOR_MARKERS == (".ql-editor[data-placeholder*='标题']",
                                     ".ql-editor[data-placeholder*='正文']")
    # 编辑器判据不许拿裸 contenteditable 当选择器(注释里提到它没关系,
    # 断言的是**代码字符串**,不是措辞)
    src = inspect.getsource(tieba._editor_open)
    assert "contenteditable='true'" not in src
    assert "_EDITOR_MARKERS" in src

    # _open_editor 的成功判据必须是它,而不是 _BODY_SELECTORS
    open_src = inspect.getsource(tieba.TiebaAdapter._open_editor)
    assert "_editor_open(s" in open_src
    assert "first_hit(s, _BODY_SELECTORS" not in open_src

    # 编辑器没开时,"选择吧输入框不存在"没有意义 —— 必须先验编辑器
    sel_src = inspect.getsource(tieba.TiebaAdapter._forum_selected)
    assert "_editor_open(s" in sel_src

    # 放弃发帖要把弹窗收掉:留着半开编辑器 = 一次"进创作态但零产出"的痕迹
    assert hasattr(tieba.TiebaAdapter, "_dismiss_editor")
    assert "Escape" in inspect.getsource(tieba.TiebaAdapter._dismiss_editor)


def test_env_failure_does_not_blame_account() -> None:
    """页面/环境类失败不计到账号头上(2026-11-12)。

    以前贴吧"弹窗自己塌了"和"账号被限流"走同一条路:`_note_fail`(熔断 +
    publish_fail 告警)+ `hub.report(False)`(状态机掉 unknown)。于是一个
    好号会因为前端抽风被反复记账,几次之后熔断进冷却,真正该发的帖子反而
    发不出去 —— **罚错号和放过坏号一样贵**。

    `env:` 是给这类失败留的专用前缀:不熔断、不告警、不动账号状态,
    但任务仍然 failed(不重排 —— 反复开编辑器才是真的脚本形态)。
    """
    from app.services import publisher
    from app.services.scheduler import TRANSIENT_PREFIXES

    pub = inspect.getsource(publisher.publish)
    # 2026-11-12 加了 `retry-later:`(出口被要求验证码),两者共用同一个分支:
    # 都是"不是账号的错",都不该被记账。所以这里认的是**分支存在且包含 env:**,
    # 不再要求字面量恰好是 `startswith("env:")` 单值。
    branch_at = pub.find("retry-later:")
    assert branch_at >= 0, "环境类失败没被单独识别"
    assert 'why.startswith(("env:", "retry-later:"))' in pub, "环境类失败没被单独识别"
    # 识别之后必须**在**记账之前 return,否则等于没改
    env_at = pub.index('why.startswith(("env:", "retry-later:"))')
    note_at = pub.index("_note_fail(db, gate, acc, why, st)", env_at)
    assert env_at < note_at
    assert "不计账号" in pub

    # env: 不能被当成瞬时失败去重排(重排 = 再开一次编辑器)
    assert "env:" not in TRANSIENT_PREFIXES

    # 贴吧那两条"编辑器塌了"必须带前缀
    from app.adapters.tieba import TiebaAdapter

    tsrc = inspect.getsource(TiebaAdapter._publish_in)
    assert tsrc.count('error=f"env:') >= 2, "编辑器消失的场景没全部打上 env: 前缀"


def test_bump_env_failure_does_not_blame_account() -> None:
    """顶帖这条路也要认 `env:` 前缀(2026-11-12 二次补漏)。

    实况:`publish()` 早就分了流,`auto_bump()` 没分 —— 15:03「飞鱼知州」
    回帖撞百度滑块墙,当场落 need_verify + 24h 冷却。一个 20 分钟前刚发帖
    成功的健康号,被自己的顶帖流程关停一天。**同一个错误在第二条路上重犯,
    说明当初只改了调用点、没查还有谁在调 `hub.report(False)`。**

    纪律:环境类失败退回**退避**(推进 last_bump_at),既不记账也不放弃该帖
    (`bump_count=5` 是给 needs_human 的,用在这里等于滑块墙一次就把帖子
    永久判死)。
    """
    from app.services import publisher

    src = inspect.getsource(publisher.auto_bump)
    guard_at = src.find('why.startswith(("env:", "retry-later:"))')
    assert guard_at >= 0, "顶帖路径没识别环境类失败"
    # 必须在记账之前 return
    note_at = src.find('_note_fail(db, gate, acc, why, st, action="顶帖")', guard_at)
    assert note_at > guard_at, "环境类失败仍然走到了 _note_fail"
    # ★ 窗口只取到这条分支自己的 return 为止 —— 2026-11-12 后面又加了
    #   needs_human 分支,再宽就会把"放弃该帖(bump_count=5)"算进来误报。
    ret_at = src.find("return res", guard_at)
    assert ret_at > guard_at
    guard = src[guard_at:ret_at]
    assert "last_bump_at" in guard, "环境类失败没做退避,会每 20 分钟撞一次墙"
    assert "bump_count = 5" not in guard, "滑块墙不该把帖子永久判死"


def test_bump_needs_human_does_not_blame_account() -> None:
    """顶帖的工具侧失败不许罚账号(2026-11-12 第三次补漏)。

    `needs_human=True` 在我们代码里同时表示两种完全不同的东西:
      ① 平台要求人(验证墙/掉登录)—— 该罚,该停;
      ② **我们自己的**选择器漂了/DOM 改版/目标是 404 页 —— 罚号纯属误伤。
    以前两者共用一条 `_note_fail` + `hub.report(False)`,于是「填不进评论框」
    这种纯工具问题每小时把号打成 unknown + 25 分钟冷却。2026-11-12 16:43
    又发生一次,而 #5 是当时唯一的知乎号 —— `Gate` 见 state≠healthy 直接拒发,
    等于我们自己把发布线关掉。

    判据交给 `from_error`(ERROR_MAP),不让一个布尔值代劳。
    """
    from app.services import publisher

    src = inspect.getsource(publisher.auto_bump)
    i = src.index("if res.needs_human:")
    j = src.index("from_error", i)
    k = src.index("hub.report(acc, False, why)", i)
    assert j > i, "needs_human 分支没有过 ERROR_MAP 就直接罚"
    assert k > j, "needs_human 分支仍然无条件 report(False)"
    # 放弃该帖仍然要有(不然每 20 分钟撞一次同一个坏选择器)
    # ★ 只数**赋值语句** `post.bump_count = 5`:2026-11-16 那段注释里引用了
    #   一次 "bump_count = 5"(解释为什么要给瞬时失败留活口),按裸词数会
    #   数到 2 而误判红 —— 注释不该让测试改判据。
    assert src[i:j].count("post.bump_count = 5") == 1


def test_success_clears_task_level_alert() -> None:
    """发成功要按**任务**消掉 `preflight_fail` —— 告警只进不出就没人看了。

    2026-11-11 实况:任务 #50 早上 04:11 因"静默时段"被彩排挂起(记
    `preflight_fail/50`),10:21 已正常发出,告警却一直挂在未解决列表 ——
    因为 `_note_ok` 只按**账号**消 publish_fail/circuit。记在哪个维度,
    就得在哪个维度销账。
    """
    from app.services import publisher

    src = inspect.getsource(publisher._note_ok)
    assert "preflight_fail" in src, "成功分支没消任务级彩排告警"
    assert "task" in src

    pub = inspect.getsource(publisher.publish)
    assert "_note_ok(db, acc, task)" in pub, "发布成功分支没把 task 传进去"


def test_content_guard_precision() -> None:
    from app.services.content_guard import audit

    for text, expect in _GUARD_CASES:
        ok, why = audit(text)
        assert ok is expect, f"{text!r} 期望{'放行' if expect else '拦截'},实际{ok}({why})"


def main() -> int:
    fns = [(n, o) for n, o in globals().items()
           if n.startswith("test_") and callable(o)]
    fails = []
    for name, fn in fns:
        try:
            fn()
            print(f"  ✓ {name}")
        except AssertionError as exc:
            fails.append((name, str(exc)))
            print(f"  ✗ {name}: {exc}")
    if fails:
        print(f"\n✗ {len(fails)}/{len(fns)} 项失败")
        return 1
    print(f"\n✓ 发布风控守卫 {len(fns)} 项全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
