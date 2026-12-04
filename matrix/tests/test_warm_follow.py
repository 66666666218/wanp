# -*- coding: utf-8 -*-
"""关注动作进养号池的守卫（2026-11-18）。

## 背景：一条被"误判的数据"卡了一个月的链路

2026-10-22 把知乎/微博的 `follow` 从养号动作池里摘掉了，理由写得很具体：

1. warmer 把关注资源塞进 `forum` 字段，而适配器读 `action.target`
   ⇒ 打出去的是 `api/v4//followers`、`friendships/create?friend_uid=`；
2. "关注要的是用户 uid，而采集行只有 mid / 无 uid 来源"。

第 1 条是真的。**第 2 条是错的** —— `source_posts.author_uid` 的采集率实测
100%（zhihu 457/457、weibo 205/205、tieba 4186/4186），微博那份就是纯数字
uid（`5997404933`），正是 `friend_uid` 要的东西。当初只看了 `origin_url`，
没看这一列。

所以这一轮补的是**字段错位**，并且只接微博：
知乎的 `author_uid` 存的是 url_token（`mark-7-75-63`），而
`ZhihuAdapter._member_action` 的接口路径只认数字 id，接上去就是"排出来
必失败的动作"，得先补一步 url_token → id 的 GET（#5 现在读侧 unhuman，
不宜再打读接口）。
"""
from __future__ import annotations

import inspect

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.adapters.base import WarmAction
from app.adapters.weibo import WeiboAdapter
from app.adapters.zhihu import ZhihuAdapter
from app.db.models import Account, Base, SourcePost, WarmLog
from app.services import warmer


def _db() -> Session:
    eng = create_engine("sqlite://")
    Base.metadata.create_all(eng)
    return Session(eng)


def _seed(db: Session, platform: str, uids: list[str]) -> Account:
    acc = Account(platform=platform, nickname=f"{platform}-号", enabled=True)
    db.add(acc)
    db.commit()
    for i, uid in enumerate(uids):
        db.add(SourcePost(platform=platform, author_uid=uid,
                          author_name=f"作者{i}",
                          origin_url=f"https://example.com/{platform}/{i}",
                          title=f"帖子{i}"))
    db.commit()
    return acc


# ---------------------------------------------------------------- 素材池

def test_pick_follow_uids_returns_collected_authors() -> None:
    """采集库里的作者 uid 就是关注素材 —— 100% 采集率,不是"没有来源"。"""
    db = _db()
    acc = _seed(db, "weibo", ["5997404933", "3093744315", "7634992089"])

    uids = warmer.pick_follow_uids(db, "weibo", acc.id, n=10)

    assert sorted(uids) == ["3093744315", "5997404933", "7634992089"]


def test_pick_follow_uids_skips_already_followed() -> None:
    """已成功关注过的人不再排 —— 反复关注/取关同一个人是最典型的刷量形态。

    去重依据是 `WarmLog.target`:关注成功后 warmer 记的就是 uid。
    """
    db = _db()
    acc = _seed(db, "weibo", ["5997404933", "3093744315"])
    db.add(WarmLog(account_id=acc.id, action="follow",
                   target="5997404933", ok=True))
    db.commit()

    uids = warmer.pick_follow_uids(db, "weibo", acc.id, n=10)

    assert uids == ["3093744315"]


def test_pick_follow_uids_ignores_failed_follows() -> None:
    """失败过的**不算**已关注 —— 否则一次网络抖动就永久丢掉一个素材。"""
    db = _db()
    acc = _seed(db, "weibo", ["5997404933"])
    db.add(WarmLog(account_id=acc.id, action="follow",
                   target="5997404933", ok=False))
    db.commit()

    assert warmer.pick_follow_uids(db, "weibo", acc.id, n=10) == ["5997404933"]


def test_pick_follow_uids_isolated_by_platform() -> None:
    """微博的池子不许混进知乎/贴吧的作者(uid 形状与接口都不同)。"""
    db = _db()
    acc = _seed(db, "weibo", ["5997404933"])
    _seed(db, "zhihu", ["mark-7-75-63"])
    _seed(db, "tieba", ["3836377839"])

    assert warmer.pick_follow_uids(db, "weibo", acc.id, n=10) == ["5997404933"]


def test_pick_follow_uids_empty_when_no_material() -> None:
    """空库返回空列表,**不是** IndexError —— 上层靠它决定要不要排 follow。"""
    db = _db()
    acc = _seed(db, "weibo", [])
    assert warmer.pick_follow_uids(db, "weibo", acc.id) == []


# ---------------------------------------------------------------- catalog

def test_weibo_catalog_lists_follow() -> None:
    """微博 catalog 必须列 follow —— 四步基建(分支/catalog/池/门)缺一不可。"""
    assert "follow" in WeiboAdapter().warm_catalog()


def test_zhihu_catalog_lists_follow() -> None:
    """知乎 catalog 也必须列 follow(2026-11-19 恢复)。

    ## 为什么一个月前摘掉、现在又装回来

    10-22 摘除的理由是"接口只认数字 id,而 `author_uid` 是 url_token"。
    11-19 实测两条都不成立:

    - `POST /api/v4/members/mark-7-75-63/followers` → **200**,
      `follower_count` 26→25(关注/取关各造成 ±1)。
    - `follower_count` 是**对方粉丝总数**,不是"我有没有关注他"的 0/1
      状态位。旧判据 `got != 1 → False` 会把每一次成功记成失败。
    - 真凶是适配器里 `uid.isdigit()` 那道闸 —— 把 token 全挡了,
      表现成"排了不执行",日志里一条失败都没有(最难查的那种)。

    这条断言防"好心再摘一次"。
    """
    assert "follow" in ZhihuAdapter().warm_catalog()


# ---------------------------------------------------------------- 排布

def test_warmer_only_uses_follow_uids_for_weibo_and_zhihu() -> None:
    """`pick_follow_uids` 只对**关注人**的平台调用(微博/知乎)。

    贴吧关注的是**吧**(走 `targets` 表),塞 uid 进去会变成
    `follow_user(uid)`(语义完全变了)。源码里必须能看到平台收窄,
    否则"给所有平台都喂 uid"就回来了。
    """
    src = inspect.getsource(warmer.pick_actions)
    assert '"weibo", "zhihu"' in src, "follow 素材必须按平台收窄"
    assert "pick_follow_uids" in src


# ---------------------------------------------------------------- 适配器分支

class _Recorder:
    def __init__(self) -> None:
        self.uids: list[str] = []

    def __call__(self, account, uid: str) -> bool:
        self.uids.append(uid)
        return True


def _warm_weibo(action: WarmAction, rec: _Recorder) -> bool:
    """跑微博 warm 的 follow 分支,把网络与凭据全部挡在外面。"""
    from unittest.mock import patch

    ad = WeiboAdapter()
    with patch.object(WeiboAdapter, "_cookie", lambda self, a: "ck"), \
         patch.object(WeiboAdapter, "ctx",
                      staticmethod(lambda *a, **kw: None)), \
         patch.object(WeiboAdapter, "follow", rec):
        return ad.warm(None, action)


def test_weibo_warm_follow_reads_target() -> None:
    """关注分支读 `target`(uid),并把它原样交给 `follow`。"""
    rec = _Recorder()
    ok = _warm_weibo(WarmAction(kind="follow", target="5997404933"), rec)
    assert ok is True
    assert rec.uids == ["5997404933"]


def test_weibo_warm_follow_ignores_forum_field() -> None:
    """`forum` 里有值、`target` 为空时必须**跳过**,不许拿 forum 顶上。

    这正是 10-22 摘除 follow 的第 ① 条原因:warmer 塞 `forum`、适配器读
    `target` ⇒ 打出去的是 `friend_uid=`(空),必失败且看不出来为什么。
    """
    rec = _Recorder()
    ok = _warm_weibo(WarmAction(kind="follow", target="", forum="考研吧"), rec)
    assert ok is False
    assert rec.uids == []


def test_weibo_warm_follow_rejects_non_digit_uid() -> None:
    """非数字不猜、不发请求 —— 关注错对象是不可撤销的社交痕迹。"""
    rec = _Recorder()
    assert _warm_weibo(WarmAction(kind="follow", target="mark-7-75-63"),
                       rec) is False
    assert rec.uids == []


# ---------------------------------------------------------------- 知乎：关注人

class _FakeResp:
    def __init__(self, status: int, payload) -> None:
        import json
        self.status_code = status
        self._payload = payload
        self.text = json.dumps(payload, ensure_ascii=False)

    def json(self):
        return self._payload


def _zhihu_member_action(uid: str, *, status: int = 200, body=None,
                         before: int | None = None,
                         method: str = "POST") -> tuple[bool, list[str]]:
    """跑 `_member_action`，网络/凭据全挡在外面，返回 (结果, 打出去的 uid)。"""
    from unittest.mock import patch

    import app.infra.http as http_mod
    import tools.zhihu_draft as zd

    sent: list[str] = []

    def _rv(ctx, m, url, **kw):
        sent.append(url.rsplit("/", 2)[-2])
        return _FakeResp(status, body if body is not None else {})

    ad = ZhihuAdapter()
    with (patch.object(ZhihuAdapter, "_cookie",
                       lambda self, a: "d_c0=abc; z_c0=z"),
          patch.object(ZhihuAdapter, "ctx",
                       staticmethod(lambda *a, **kw: None)),
          patch.object(ZhihuAdapter, "_follower_count",
                       lambda self, ctx, u: before),
          patch.object(zd, "_dc0", lambda ck: "dc0"),
          patch.object(zd, "_xsrf", lambda ck: "xsrf"),
          patch.object(zd, "sign", lambda *a: "sig"),
          patch.object(http_mod, "request_via", _rv)):
        ok = ad._member_action(None, uid, method)
    return ok, sent


def test_zhihu_follow_accepts_url_token() -> None:
    """url_token 必须能进路径 —— 旧代码 `uid.isdigit()` 把它挡了一个月。

    11-19 实测 `POST members/mark-7-75-63/followers` → 200，所以"只认数字 id"
    这条假设是错的；挡掉它的那道闸才是"知乎 follow 从未执行"的真因。
    """
    ok, sent = _zhihu_member_action("mark-7-75-63",
                                    body={"follower_count": 26}, before=25)
    assert ok is True
    assert sent == ["mark-7-75-63"], "url_token 没有被打进去"


def test_zhihu_follow_accepts_hash_and_digit_ids() -> None:
    """三种 uid 形态都得过：url_token / 32 位 hash / 老号纯数字。"""
    for uid in ("1cf067db91e7784669ac9fe95d7bd319", "9999999999999"):
        ok, sent = _zhihu_member_action(uid, body={"follower_count": 5}, before=4)
        assert ok is True and sent == [uid]


def test_zhihu_follow_rejects_malformed_uid() -> None:
    """带分隔符/空白的 target 不猜、不发请求（路径注入）。"""
    for bad in ("", "  ", "a/b", "a?b", "a b"):
        ok, sent = _zhihu_member_action(bad, body={"follower_count": 1})
        assert ok is False and sent == [], f"{bad!r} 不该发出请求"


def test_zhihu_follow_follower_count_is_total_not_flag() -> None:
    """**回归守卫**：`follower_count=26` 必须是成功，不是失败。

    旧判据 `got != 1 → False` 会把每一次"关注一个已经有粉丝的人"记成失败
    （而那才是绝大多数情况）—— 这条钉住它。
    """
    ok, _ = _zhihu_member_action("mark-7-75-63",
                                 body={"follower_count": 26}, before=25)
    assert ok is True


def test_zhihu_follow_error_body_is_failure() -> None:
    """200/404 + `{"error":...}` 一律失败 —— 这个接口出错也可能回 200。"""
    ok, _ = _zhihu_member_action(
        "zzz-nobody", status=404,
        body={"error": {"message": "资源不存在", "code": 4041}})
    assert ok is False


def test_zhihu_follow_body_without_count_is_failure() -> None:
    """200 但没有 `follower_count` 也不算成功（结构变了要显形）。"""
    ok, _ = _zhihu_member_action("mark-7-75-63", body={"ok": True})
    assert ok is False


def test_zhihu_warm_follow_reads_target() -> None:
    """知乎 warm 的 follow 分支读 `target`（url_token），缺了显式跳过。"""
    from unittest.mock import patch

    rec = _Recorder()
    ad = ZhihuAdapter()
    with patch.object(ZhihuAdapter, "_cookie", lambda self, a: "ck"), \
         patch.object(ZhihuAdapter, "ctx",
                      staticmethod(lambda *a, **kw: None)), \
         patch.object(ZhihuAdapter, "_member_action",
                      lambda self, acc, t, m: rec(acc, t)):
        assert ad.warm(None, WarmAction(kind="follow",
                                        target="mark-7-75-63")) is True
        assert ad.warm(None, WarmAction(kind="follow", forum="考研吧")) is False
    assert rec.uids == ["mark-7-75-63"], "forum 里的值不许顶替 target"


def test_zhihu_follower_count_circuit_breaks_on_403() -> None:
    """匿名读被 403 挡一次后,本进程内不再打这个出口。

    实测：账号出口上的匿名 `GET members/{uid}` 回 `40353 need_login`
    （unhuman 通道）。这是**确定性拒绝**,不是网络抖动 —— 每个关注动作都
    先打一次必 403 的请求，等于替那条通道续期（与 `mark_unhuman` 同一条
    教训）。所以挡一次就熔断，进程重启后自动重试一次。
    """
    from types import SimpleNamespace
    from unittest.mock import patch

    import app.infra.http as http_mod
    from app.adapters import zhihu as zh_mod

    calls: list[str] = []

    def _rv(ctx, m, url, **kw):
        calls.append(url)
        return _FakeResp(403, {"error": {"code": 40353}})

    zh_mod._ANON_BLOCKED.clear()
    ad = ZhihuAdapter()
    ctx = SimpleNamespace(proxy_url="http://p1:1")
    with patch.object(http_mod, "request_via", _rv):
        assert ad._follower_count(ctx, "mark-7-75-63") is None
        assert ad._follower_count(ctx, "mark-7-75-63") is None
    assert len(calls) == 1, f"403 之后不该再打（实际打了 {len(calls)} 次）"
    assert "http://p1:1" in zh_mod._ANON_BLOCKED
    # 别的出口不受影响
    with patch.object(http_mod, "request_via", _rv):
        ad._follower_count(SimpleNamespace(proxy_url="http://p2:2"), "x")
    assert len(calls) == 2
    zh_mod._ANON_BLOCKED.clear()


@pytest.mark.parametrize("platform", ["weibo"])
def test_follow_scoring_targets_are_declared(platform: str) -> None:
    """follow 的积分与日上限必须在 SCORES 里 —— 缺了就是"半假接线"。"""
    gain, cap = warmer.SCORES["follow"]
    assert gain > 0 and cap > 0


# ---------------------------------------------------------------- 贴吧:关注吧

def test_pick_follow_forums_narrows_by_domain() -> None:
    """只关注**和画像同领域**的吧。

    反例来自实测:`source_posts.forum_name` 里会混进「大地影院」「都来追剧」
    —— 一个考研资料号去关注大地影院,比不关注更可疑。`targets` 是已经在
    发帖的吧,按 `domain` 一收窄就全是高校/考研吧。
    """
    from app.db.models import AccountProfile, Target

    db = _db()
    acc = _seed(db, "tieba", [])
    db.add(AccountProfile(account_id=acc.id, domain="考研资料"))
    db.add_all([
        Target(platform="tieba", kind="forum", key="考研", domain="考研资料"),
        Target(platform="tieba", kind="forum", key="考研英语", domain="考研资料"),
        Target(platform="tieba", kind="forum", key="大地影院", domain="影视"),
        Target(platform="tieba", kind="forum", key="都来追剧", domain="影视"),
    ])
    db.commit()

    forums = warmer.pick_follow_forums(db, "tieba", acc.id, n=10)

    assert sorted(forums) == ["考研", "考研英语"]


def test_pick_follow_forums_skips_banned_and_followed() -> None:
    """关停的目标位不关注;已关注过的不再排(去重依据 `WarmLog.target`)。"""
    from app.db.models import AccountProfile, Target

    db = _db()
    acc = _seed(db, "tieba", [])
    db.add(AccountProfile(account_id=acc.id, domain="考研资料"))
    db.add_all([
        Target(platform="tieba", kind="forum", key="考研", domain="考研资料"),
        Target(platform="tieba", kind="forum", key="考研数学", domain="考研资料"),
        Target(platform="tieba", kind="forum", key="异环内鬼", domain="考研资料",
               banned=True),
    ])
    db.add(WarmLog(account_id=acc.id, action="follow", target="考研", ok=True))
    db.commit()

    assert warmer.pick_follow_forums(db, "tieba", acc.id, n=10) == ["考研数学"]


def test_pick_follow_forums_falls_back_to_collected_forum_names() -> None:
    """`targets` 空(新库)时回退采集吧名,但**仍按领域关键词过滤**。"""
    from app.db.models import AccountProfile

    db = _db()
    acc = _seed(db, "tieba", [])
    db.add(AccountProfile(account_id=acc.id, domain="考研资料"))
    for i, name in enumerate(("考研英语", "大地影院", "考研数学")):
        # origin_url 上有 (platform, origin_url) 唯一约束,给每条不同 URL
        db.add(SourcePost(platform="tieba", forum_name=name, author_uid="1",
                          origin_url=f"https://tieba.baidu.com/p/{i}",
                          title="t"))
    db.commit()

    forums = warmer.pick_follow_forums(db, "tieba", acc.id, n=10)

    assert "大地影院" not in forums, "杂吧没有被领域闸挡住"
    assert set(forums) <= {"考研英语", "考研数学"} and forums
