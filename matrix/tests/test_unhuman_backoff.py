# -*- coding: utf-8 -*-
"""unhuman 退避回归（2026-11-18）。

这一组锁的是**三条判断规则**，不是实现细节：

1. `is_unhuman` 只认结构化特征（`redirect` 含 unhuman / `code=40352`），
   **不认 403 本身** —— 403 还可能是限流/签名/权限。把 403 一律当 unhuman，
   等于每抖一次就停 6 小时探测。
2. 退避窗口内 `check_post` **一个请求都不发**。这条闸必须在发请求之前，
   放在异常处理里就是马后炮：账号被固定在 unhuman 通道时，20 帖 × 2 请求
   / 20 分钟 ≈ 2880 次/天，探测不产生信息，只替它把限制续期。
3. unhuman **不是 probe_failed**：前者是"平台要求这个号先过人机验证"，
   要记事件 + 告警 + 退避；后者只是"这次没结论"。混成一个，人永远看不到
   该去看哪一步。
"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app.adapters.zhihu import is_unhuman  # noqa: E402
from app.db.models import (  # noqa: E402
    Account, AccountEvent, Alert, Base, PublishedPost,
)
from app.services import survival  # noqa: E402
from app.services.account_hub import AccountHub  # noqa: E402


class _Resp:
    """够用的假响应：只提供 is_unhuman 会读的三样东西。"""

    def __init__(self, status: int, payload=None, text: str = ""):
        self.status_code = status
        self._payload = payload
        self.text = text

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


def _db() -> Session:
    eng = create_engine("sqlite://")
    Base.metadata.create_all(eng)
    return Session(eng)


def _seed(db: Session) -> tuple[Account, PublishedPost]:
    acc = Account(platform="zhihu", nickname="小满上岸笔记", enabled=True)
    db.add(acc)
    db.commit()
    post = PublishedPost(account_id=acc.id, platform="zhihu",
                         url="https://www.zhihu.com/answer/123", tid="123")
    db.add(post)
    db.commit()
    return acc, post


# ---------------------------------------------------------------- 判据
def test_unhuman_detected_by_redirect() -> None:
    r = _Resp(403, {"error": {"need_login": False,
                             "redirect": "https://www.zhihu.com/account/"
                                         "unhuman?type=Q8J2L3"}})
    assert is_unhuman(r) is True


def test_unhuman_detected_by_app_code() -> None:
    """App 域那套：`code=40352`，没有 redirect。"""
    assert is_unhuman(_Resp(403, {"error": {"code": 40352}})) is True


def test_plain_403_is_not_unhuman() -> None:
    """★ 最关键的一条：普通 403（签名/限流/权限）不许被当成 unhuman。

    误判的代价是"每抖一次停 6 小时探测"—— 比不判更糟。
    """
    assert is_unhuman(_Resp(403, {"error": {"code": 10003,
                                           "message": "请求参数异常"}})) is False
    assert is_unhuman(_Resp(403, None, "Forbidden")) is False
    assert is_unhuman(_Resp(429, {"error": {"code": 429}})) is False


def test_unhuman_falls_back_to_text() -> None:
    """非 JSON 的错误页也要认（重定向落地页）。"""
    assert is_unhuman(_Resp(403, None, "…/account/unhuman?type=X")) is True


# ---------------------------------------------------------------- 退避
def test_mark_unhuman_opens_window_and_raises_alert() -> None:
    db = _db()
    acc, _ = _seed(db)
    hub = AccountHub(db)
    assert hub.unhuman_until(acc.id) is None
    state_before = acc.state

    until = hub.mark_unhuman(acc, note="测试")
    assert until > datetime.now() + timedelta(hours=5)
    assert hub.unhuman_until(acc.id) is not None

    kinds = [e.kind for e in db.query(AccountEvent).all()]
    assert "unhuman" in kinds, "必须落 AccountEvent，否则事后无据可查"
    alert = db.query(Alert).filter(Alert.kind == "account_unhuman").first()
    assert alert is not None and alert.resolved_at is None, "必须告警，且未自动消警"

    # ★ 不动状态机：unhuman 是接口级降权，专栏链（zhuanlan）其实还能走。
    #   改 state 会让 pick() 把整个号摘掉，等于自断一条还能用的通道。
    assert acc.state == state_before, "mark_unhuman 不许改账号状态"
    db.close()


def test_expired_window_stops_blocking() -> None:
    db = _db()
    acc, _ = _seed(db)
    hub = AccountHub(db)
    hub.mark_unhuman(acc)
    # 手工把到期时间挪到过去
    row = db.query(AccountEvent).filter_by(kind="unhuman").first()
    row.until = datetime.now() - timedelta(minutes=1)
    db.add(row)
    db.commit()
    assert hub.unhuman_until(acc.id) is None, "过期必须放行，否则号永久停摆"
    db.close()


def test_clear_unhuman_resolves_alert() -> None:
    """记号要写得进，也要摘得掉。"""
    db = _db()
    acc, _ = _seed(db)
    hub = AccountHub(db)
    hub.mark_unhuman(acc)
    hub.clear_unhuman(acc)
    alert = db.query(Alert).filter(Alert.kind == "account_unhuman").first()
    assert alert.resolved_at is not None
    db.close()


# ---------------------------------------------------------------- 接线
class _FakeAdapter:
    """记录 probe 的入参 —— 退避期内必须是**匿名身份**（cookie 空、account None）。"""

    def __init__(self, result=(True, "unhuman", None), anon_result=None):
        self.result = result
        self.anon_result = anon_result
        self.calls = 0
        self.seen: list[tuple[str, object]] = []

    def probe(self, url, cookie="", account=None):
        self.calls += 1
        self.seen.append((cookie, account))
        if account is None and self.anon_result is not None:
            return self.anon_result
        return self.result


def test_backoff_window_switches_to_anonymous() -> None:
    """退避窗口内**一个请求都不打**（2026-11-25 改）。

    ★ 这条以前锁的是"换成匿名身份继续探"：11-18 时以为赞数/评论数是公开
      数据、匿名读得到，所以停探会让结果回流断流。**那个前提已经被推翻**：
      11-24 实测匿名读一律 403（带签名 `need_login`、不带签名 `10003`），
      打匿名请求得到的必然是"未知"，唯一效果是每轮多烧几十个请求、在平台
      上多留一串读特征。

      于是正确姿势从"换身份探"变成"不探"：节流不该靠"打一个注定失败的
      请求"实现，不发请求才是最彻底的节流。恢复靠 `_RECHECK_AFTER` 那次
      带 cookie 复核（那时 anon_only=False，走真实探测）。
    """
    db = _db()
    acc, post = _seed(db)
    AccountHub(db).mark_unhuman(acc)
    fake = _FakeAdapter(anon_result=(True, "", {"likes": 3, "replies": 1}))
    saved = survival.get_adapter
    survival.get_adapter = lambda platform: fake
    try:
        alive, reason = survival.check_post(db, post)
    finally:
        survival.get_adapter = saved

    assert fake.calls == 0, f"窗口内不该发任何探测请求（实际 {fake.calls} 次）"
    assert alive is True, "没探到结论也不能判死（判死会触发补发）"
    assert reason == "probe_failed"
    db.close()


def test_probe_unhuman_records_event_without_anonymous_retry() -> None:
    """★ 2026-11-24 更正:带号撞 unhuman 后**不许**同一秒匿名补探。

    11-18 时以为匿名能读公开数据,补一次保住指标;实测匿名一律 403
    （need_login / 10003）,那次补探必然失败,还踩"同会话连打两个读接口
    第二个必 unhuman"的频率闸 —— 越试越糟。现在一律按未知收手。
    """
    db = _db()
    acc, post = _seed(db)
    fake = _FakeAdapter(result=(True, "unhuman", None),
                        anon_result=(True, "", {"likes": 5, "replies": 2}))
    saved = survival.get_adapter
    survival.get_adapter = lambda platform: fake
    try:
        alive, reason = survival.check_post(db, post)
    finally:
        survival.get_adapter = saved

    assert fake.calls == 1, "只带号探一次,绝不匿名补探"
    assert db.query(AccountEvent).filter_by(kind="unhuman").count() == 1
    assert post.alive is True, "unhuman 说的是账号,不是这条帖死了"
    assert (alive, reason) == (True, "unhuman"), "按未知收手,不进回流"
    assert post.probe_state == "unhuman"
    db.close()


def test_unhuman_with_failed_anonymous_keeps_unknown() -> None:
    """匿名也拿不到 → 记 unhuman，保持"未知"，绝不判死。"""
    db = _db()
    acc, post = _seed(db)
    fake = _FakeAdapter()          # 带号、匿名都回 unhuman
    saved = survival.get_adapter
    survival.get_adapter = lambda platform: fake
    try:
        alive, reason = survival.check_post(db, post)
    finally:
        survival.get_adapter = saved
    assert (alive, reason) == (True, "unhuman")
    assert post.alive is True
    # ★ 2026-11-20 口径变更：未知结论落 `probe_state`，不写 `death_reason`。
    #   活着却带"死因"，会让任何按 death_reason 统计的报表把它算成死的
    #   （实测 #16/#19/#20/#23 全是 `alive=1 + death_reason=probe_failed`）。
    assert post.probe_state == "unhuman"
    assert post.death_reason == ""
    db.close()


def test_unknown_reasons_are_all_treated_as_unknown() -> None:
    """回流口径：三种"没结论"都不许进结果回流（假绿与误杀都从这儿来）。"""
    assert {"probe_failed", "unhuman", "unhuman_backoff"} == set(
        survival.UNKNOWN_REASONS)
    db = _db()
    acc, post = _seed(db)
    fake = _FakeAdapter((True, "unhuman_backoff", None))
    saved = survival.get_adapter
    survival.get_adapter = lambda platform: fake
    try:
        _, reason = survival.check_post(db, post)
    finally:
        survival.get_adapter = saved
    assert reason == "unhuman_backoff"
    db.close()


def test_recovery_clears_alert() -> None:
    """探测恢复正常 → 自动消警（否则人会一直被叫去看已经好了的事）。

    ★ 必须先让退避窗口过期：窗口内 `check_post` 根本不会发请求（那是另一条
      纪律），否则这里测到的永远是"还在退避"，而不是"恢复后摘记号"。
    """
    db = _db()
    acc, post = _seed(db)
    AccountHub(db).mark_unhuman(acc)
    row = db.query(AccountEvent).filter_by(kind="unhuman").first()
    row.until = datetime.now() - timedelta(minutes=1)
    db.add(row)
    db.commit()

    fake = _FakeAdapter((True, "", {"likes": 1, "replies": 0}))
    saved = survival.get_adapter
    survival.get_adapter = lambda platform: fake
    try:
        survival.check_post(db, post)
    finally:
        survival.get_adapter = saved
    alert = db.query(Alert).filter(Alert.kind == "account_unhuman").first()
    assert alert.resolved_at is not None, "探测恢复后 unhuman 告警必须自动消掉"
    db.close()


# ------------------------------------------- 指数退避（2026-11-19 补）
# ★ 一个真实的共振 bug：#5 被"准点"打了整整一天 ——
#     19:15 → 01:22 → 07:23 → 13:43   （间隔正好 6 小时 ×4）
#   原因不是号有多坏，是**退避窗口等于巡检周期**：每轮巡检时窗口刚好过期，
#   于是又带 cookie 探一次、又被判 unhuman、又开 6h。每天 4 次负面互动，
#   等于替这个号把限制一直续期。

def _left_h(until: datetime) -> float:
    return (until - datetime.now()).total_seconds() / 3600


def test_repeats_double_the_window() -> None:
    """连续 unhuman：6 → 12 → 24 → 48(h)。"""
    db = _db()
    acc, _ = _seed(db)
    hub = AccountHub(db)
    got = [_left_h(hub.mark_unhuman(acc)) for _ in range(4)]
    assert 5.5 < got[0] < 6.5, got
    assert 11.5 < got[1] < 12.5, got
    assert 23.5 < got[2] < 24.5, got
    assert 47.5 < got[3] < 48.5, got
    db.close()


def test_backoff_is_capped_at_48h() -> None:
    """封顶 48h —— 不是"封到一周"。

    退避是"少打几次"，不是"停用"。真没人管时，48h 一次的低频重试是必要的：
    `clear_unhuman` 只在探测成功时才调用，没有探测就永远摘不掉。
    """
    db = _db()
    acc, _ = _seed(db)
    hub = AccountHub(db)
    last = None
    for _ in range(10):
        last = hub.mark_unhuman(acc)
    assert 47.5 < _left_h(last) < 48.5
    db.close()


def test_recovery_resets_the_counter() -> None:
    """探测真的恢复了 → 计数归零，下次从 6h 重新开始。

    ★ 只撤告警不归零的后果：下一轮 unhuman 按第 N 次算，越退越久、永不复原。
    """
    db = _db()
    acc, _ = _seed(db)
    hub = AccountHub(db)
    hub.mark_unhuman(acc)
    hub.mark_unhuman(acc)          # 已在 12h 档
    hub.clear_unhuman(acc)         # 恢复
    assert 5.5 < _left_h(hub.mark_unhuman(acc)) < 6.5
    db.close()


def test_backoff_window_exceeds_patrol_period() -> None:
    """★ 这个 bug 的核心：退避必须**跨过**下一轮巡检（6h）。

    退避若恰好 6h，每次巡检都踩在窗口刚过期那一刻 —— 这正是 #5 被准点打
    一天的原因。第二次起必须在 12h 以上。
    """
    db = _db()
    acc, _ = _seed(db)
    hub = AccountHub(db)
    hub.mark_unhuman(acc)
    assert _left_h(hub.mark_unhuman(acc)) > 7.0
    db.close()


def test_anon_unhuman_does_not_probe_twice() -> None:
    """退避窗口内（anon_only）**连一次都不打**，更不会补探第二次。

    ★ 旧版这里锁的是"只允许 1 次请求"（因为匿名连打两个读接口，第二个必
      unhuman）。现在更进一步：匿名期整段不发请求 —— 既然第一次的结果
      注定是 403，"只打一次"和"一次都不打"的信息量完全相同，后者不烧请求。
    """
    db = _db()
    acc, post = _seed(db)
    AccountHub(db).mark_unhuman(acc)        # 造出 anon_only
    fake = _FakeAdapter()                   # 带号、匿名都回 unhuman
    saved = survival.get_adapter
    survival.get_adapter = lambda platform: fake
    try:
        survival.check_post(db, post)
    finally:
        survival.get_adapter = saved
    assert fake.calls == 0, f"退避期一个请求都不该发，实际 {fake.calls} 次"
    db.close()


# ★ 2026-11-20 删除了 `test_anon_unhuman_extends_the_window`（11-19 加的）。
#   它锁的行为是"匿名被拦 → 账号窗口继续拉长到 12h"，与 11-18 的纪律
#   「匿名上的 unhuman 不许算到账号头上」直接冲突。当时加它的动机是
#   "窗口到期后又带 cookie 探、又判 unhuman、永远 6h"——但那个现象的真因
#   是 `clear_unhuman` 被探针噪音提前清账、strikes 恒归零（已修）。
#   现在账号窗口只由**带号探测**驱动，能正常 6→12→24→48h 递增；
#   匿名被频率闸误伤不会再无端拉长窗口、把还活着的采集通道一起关掉。
#   反向断言见上面 `test_anon_unhuman_is_not_charged_to_account`。


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    failed = 0
    for fn in tests:
        try:
            fn()
            print(f"  ✓ {fn.__name__}")
        except AssertionError as exc:
            failed += 1
            print(f"  ✗ {fn.__name__}: {exc}")
        except Exception as exc:                     # noqa: BLE001
            failed += 1
            print(f"  ✗ {fn.__name__}: {type(exc).__name__}: {exc}")
    print(f"\n{len(tests) - failed}/{len(tests)} 通过")
    raise SystemExit(1 if failed else 0)


def test_anonymous_success_does_not_clear_account_unhuman() -> None:
    """★ 窗口内的"非账号探测"**不能**清掉账号的 unhuman 账（2026-11-20/25）。

    两条通道互相独立（同一时刻匿名 200、带该号 cookie 403）。现在窗口内
    干脆不发请求，这条纪律表现为：**桩适配器即使会返回成功，也不该被调用**，
    窗口一点都不能被"顺手"清掉。以前这里无条件 clear：每轮巡检都把账清掉
    → 窗口作废 → 下一轮又带 cookie 撞 → 又开 6h。#5 被"准点"打 24 小时，
    这是真因之一。
    """
    db = _db()
    acc, post = _seed(db)
    hub = AccountHub(db)
    hub.mark_unhuman(acc)
    before = hub.unhuman_until(acc.id)
    assert before is not None

    fake = _FakeAdapter(anon_result=(True, "", {"likes": 3}))
    saved = survival.get_adapter
    survival.get_adapter = lambda platform: fake
    try:
        alive, reason = survival.check_post(db, post)
    finally:
        survival.get_adapter = saved

    assert alive is True and reason == "probe_failed"   # 未知，不当成功
    assert fake.calls == 0, "窗口内不许探测，更不许拿它的成功去清账"
    db.expire_all()                               # 丢掉 identity map 里的旧值
    assert AccountHub(db).unhuman_until(acc.id) is not None, \
        "非账号探测把账号的退避窗口清掉了 —— 降权并未解除"
    assert db.query(AccountEvent).filter_by(kind="unhuman_clear").count() == 0
    db.close()


def test_anon_unhuman_is_not_charged_to_account() -> None:
    """★ 匿名被拦不许算到账号头上（2026-11-20）。

    匿名身份有自己的频率闸（同会话连打两个读接口，第二个必 unhuman）。
    把它记到账号上，会让"匿名抖一下"变成"账号窗口 6→12→24h"无上限拉长，
    而账号其实一直在老实退避。账号窗口只由**带号探测**驱动。
    """
    db = _db()
    acc, post = _seed(db)
    hub = AccountHub(db)
    hub.mark_unhuman(acc)
    before = db.query(AccountEvent).filter_by(kind="unhuman").count()

    fake = _FakeAdapter()          # 带号匿名都回 unhuman；anon_only 下只发匿名一次
    saved = survival.get_adapter
    survival.get_adapter = lambda platform: fake
    try:
        survival.check_post(db, post)
    finally:
        survival.get_adapter = saved

    after = db.query(AccountEvent).filter_by(kind="unhuman").count()
    assert after == before, "匿名被拦被错误地记到账号头上（会让退避无限拉长）"
    db.close()


def test_clear_unhuman_lifts_the_window() -> None:
    """clear 之后窗口必须**立刻撤销**。

    ★ 2026-11-24 实测教训：以前 `unhuman_until` 只查 `kind="unhuman"` 且
      `until` 非空 —— `unhuman_clear` 的 `until` 恒为 None，被这个条件过滤
      掉，于是"清除事件"只撤了告警，摘不掉窗口。11-23 开的 48h 窗口，
      11-24 早上账号其实已经恢复（带 cookie + 签名读 200），系统却还按
      "坏着"处理，探活被迫走匿名，而匿名现在一律 403 ⇒ 7 条帖永远
      `probe_failed`。清除是"真的恢复了"的分界点，必须能撤销窗口。
    """
    db = _db()
    acc, _ = _seed(db)
    hub = AccountHub(db)
    hub.mark_unhuman(acc)
    assert hub.unhuman_until(acc.id) is not None
    hub.clear_unhuman(acc)
    assert hub.unhuman_until(acc.id) is None, "清除事件必须撤销退避窗口"
    db.close()


def test_window_rechecks_with_cookie_after_two_hours() -> None:
    """窗口内也要能自愈：距上次 unhuman 超过 2h，放一次**带 cookie** 的复核。

    ★ 为什么必须有这条路：窗口内一律匿名，而匿名读不到任何东西时，
      探测必然失败 → `clear_unhuman` 永远不触发 → 只能干等窗口走满
      （指数退避最长 48h）。账号可能第二天就好了，系统却还在装作它坏着。
      复核成功即清窗口、恢复常态巡检；失败则照常按 strikes 递增退避。
    """
    db = _db()
    acc, post = _seed(db)
    hub = AccountHub(db)
    hub.mark_unhuman(acc)
    # 把记账时间挪到 3 小时前（窗口本身仍未到期）
    row = db.query(AccountEvent).filter_by(kind="unhuman").first()
    row.ts = datetime.now() - timedelta(hours=3)
    db.add(row)
    db.commit()

    fake = _FakeAdapter(result=(True, "", {"likes": 1, "replies": 0}))
    saved = survival.get_adapter
    survival.get_adapter = lambda platform: fake
    try:
        alive, reason = survival.check_post(db, post)
    finally:
        survival.get_adapter = saved

    _ck, acc_used = fake.seen[0]
    assert acc_used is acc, "超过复核间隔必须带号复核，否则恢复永远发现不了"
    assert (alive, reason) == (True, ""), "复核成功要落正常结论"
    assert hub.unhuman_until(acc.id) is None, "复核成功应清掉窗口"
    db.close()
