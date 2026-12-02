# -*- coding: utf-8 -*-
"""发前彩排(服务层)—— 把一个待发任务的全链路体检一遍,**只观测不发送**。

为什么需要(2026-11-09):
  11-04 贴吧首帖即封、11-08 知乎编辑器找不到、微博采集凭据漂移 35 轮 ——
  这些事故的共同点是**发之前没有任何观测点**,只能等发完从 toast/截图反推。
  而发一次的成本远高于彩排:封号不可逆,彩排免费。

四层检查:
  L1 账号层 —— 直接复用 `Gate.check`。门禁只有一份实现,彩排**不许另写一套**
              (两套判据必然漂移,那才是最大的坑)。
  L2 凭据层 —— cookie 键齐不齐 + 打一个**只读**接口验真。这是唯一能提前
              发现"库里那份 cookie 早就废了"的办法(微博踩过:库 SUB 90 字
              vs 浏览器 94 字,平台只认后者,35 轮采集全废)。
  L3 内容层 —— 按适配器真实拼法算最终正文,查长度/话题/外链/联系方式/
              敏感词/重复度。微博正文外链会把帖子踢出公域推荐,必须拦。
  L4 计划层 —— 距上次发帖间隔、滚动 24h 额度。

★ 彩排本身要发请求,**不能高频**:
  L2 探针每跑一次都是账号多一次非业务请求。所以调度侧只在
  "任务首次尝试(retry_count==0)"时彩排一次,重试轮不再重复 —— 见
  `scheduler._run_publish`。
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.adapters.base import get_adapter
from app.db.models import (Account, Material, PublishTask, PublishedPost,
                           Target)
from app.infra.credentials import credential_of
from app.services.publisher import Gate
from config.settings import Settings, get_settings

OK, WARN, BAD = "OK", "WARN", "BAD"

#: 正文长度:上限留 40 字余量给话题;下限太低像水贴,公域不给量
LEN_LIMIT = {"weibo": 1960, "zhihu": 20000, "tieba": 5000}
LEN_MIN = {"weibo": 40, "zhihu": 300, "tieba": 80}

#: 正文外链 → 微博切公域(11-09 调研)。知乎/贴吧同样降权,但不到"必拦"
_LINK_RE = re.compile(
    r"https?://|www\.|\b[a-z0-9-]{2,}\."
    r"(?:com|net|cn|cc|top|xyz|vip|club|site|online|io|me|tv|info|shop)\b", re.I)
#: 联系方式(私域导流,平台最敏感)
_CONTACT_RE = re.compile(
    r"微信|weixin|wx[:：]|vx[:：]|qq[:：]|扣扣|电话|手机号|"
    r"\b1[3-9]\d{9}\b", re.I)
#: ★ 保守敏感词:只放**明确会被机审打回**的导流/盗版词。
#:   曾把"第一轮复习"里的"第一"当广告词,警告立刻变成噪音 ——
#:   警告一旦频繁误报,人就不看了,比不报警更糟。
_SENSITIVE = ("免费领取", "一键转存", "内部资源", "破解版", "盗版",
              "加群", "拉群", "私我发你", "资源站")


def _row(level: str, layer: str, title: str, detail: str = "") -> dict:
    return {"level": level, "layer": layer, "title": title, "detail": detail}


def final_text(platform: str, title: str, body: str) -> str:
    """按适配器**真实拼法**还原最终正文 —— 彩排与实发必须是同一份文本。"""
    if platform == "weibo":
        from app.adapters.weibo import _tags_for

        content = f"{title}\n{body}" if title else body
        return content.rstrip() + _tags_for(content)
    return f"{title}\n{body}" if title else body


# ---------------------------------------------------------------- L1 账号
def check_account(db: Session, acc: Account, mat: Material,
                  target: Target | None, task_id: int | None,
                  at: datetime | None = None) -> list[dict]:
    st = get_settings()
    out = [_row(OK, "L1", f"账号「{acc.nickname or acc.label}」",
                f"state={acc.state} warm={acc.warm_level} enabled={acc.enabled}")]
    ok, why = Gate(db, st).check(acc, mat, target=target,
                                 exclude_task_id=task_id, at=at)
    out.append(_row(OK if ok else BAD, "L1", "门禁链(Gate.check)",
                    "全部通过" if ok else why))
    return out


# ---------------------------------------------------------------- L2 凭据
_PROBE_KEY = {"weibo": "sub", "zhihu": "cookie", "tieba": "bduss"}
_PROBE_NEED = {"weibo": {"SUB", "XSRF-TOKEN"}, "zhihu": {"z_c0"},
               "tieba": {"BDUSS"}}


def check_cred(db: Session, acc: Account) -> list[dict]:
    """★ 只读验真,不产生任何写入/发布副作用。"""
    kind = _PROBE_KEY.get(acc.platform, "cookie")
    ck = credential_of(acc, kind) or ""
    if not ck:
        return [_row(BAD, "L2", "凭据缺失", f"没有 {kind}")]

    if acc.platform == "tieba":
        # ★ 贴吧的 `bduss` 存的是**裸值**,不是 cookie 串
        #   (`TiebaAdapter._bduss()` 直接喂给 `aiotieba.Client(bduss)`,
        #   全程没有 "BDUSS=" 前缀)。这里以前套用微博那套"按键名检查",
        #   于是拿一个完好的号报「缺 BDUSS」—— 误判比不判更糟。
        out = [_row(OK if len(ck) >= 20 else BAD, "L2", "BDUSS 形态",
                    f"{len(ck)} 字符" + ("" if len(ck) >= 20 else " —— 过短,疑似残缺"))]
        # 真伪不在这里打网络请求:贴吧的登录态验证要 aiotieba 异步客户端,
        # 而养号/发帖本身就是最好的探针(任一动作成功即证明凭据可用)。
        out.append(_row(WARN, "L2", "登录态探针",
                        "贴吧不单独探测(凭据可用性由养号/发帖动作自然验证)"))
        return out

    keys = {p.split("=", 1)[0].strip() for p in ck.split(";") if "=" in p}
    miss = _PROBE_NEED.get(acc.platform, set()) - keys
    out = [_row(OK if not miss else BAD, "L2", "cookie 键完整性",
                ("缺 " + ", ".join(sorted(miss))) if miss
                else f"{len(ck)} 字 / {len(keys)} 键")]

    # ★ 判据只有一份:`app/services/login_probe.py`(每日体检也调它)。
    #   这里曾经自己写了一套"查 container/getIndex 的 ok" —— 而那是**游客
    #   也能读的公开接口**,掉登录照样 ok=1 并返回昵称,于是一个从没发出过
    #   一条微博的号一直判绿,直到发帖才以 errno=100006(请求非法)现形。
    #   探针判据选错比没有探针更糟:它给人虚假的安全感(2026-11-10)。
    from app.services.login_probe import LOST, OK as _LOGIN_OK, login_state

    state, detail = login_state(acc)
    if state == _LOGIN_OK:
        out.append(_row(OK, "L2", "登录态探针", detail))
    elif state == LOST:
        out.append(_row(BAD, "L2", "登录态探针",
                        f"{detail} —— 发出=白跑+留一次异常请求"))
    else:
        out.append(_row(WARN, "L2", "登录态探针", f"{detail}(不判死)"))
    return out


# ---------------------------------------------------------------- L3 内容
def check_content(db: Session, acc: Account, mat: Material,
                  text: str) -> list[dict]:
    plat = acc.platform
    out: list[dict] = []
    n = len(text)
    lim, low = LEN_LIMIT.get(plat, 2000), LEN_MIN.get(plat, 40)
    out.append(_row(OK if n <= lim else BAD, "L3", "正文长度",
                    f"{n} 字(上限 {lim})"))
    if n < low:
        out.append(_row(WARN, "L3", "正文过短",
                        f"{n} 字 < {low},公域基本不给量"))

    tags = len(re.findall(r"#[^#\s]{1,20}#", text))
    if plat == "weibo":
        if tags == 0:
            out.append(_row(WARN, "L3", "话题", "0 个 —— 公域推荐≈0"))
        elif tags <= 2:
            out.append(_row(OK, "L3", "话题", f"{tags} 个"))
        else:
            out.append(_row(BAD, "L3", "话题过多", f"{tags} 个 —— ≥3 会被降权"))
    else:
        out.append(_row(OK, "L3", "话题", f"{tags} 个(该平台不作硬性要求)"))

    links = _LINK_RE.findall(text)
    if links:
        lvl = BAD if plat == "weibo" else WARN
        out.append(_row(lvl, "L3", "正文含外链",
                        f"{len(links)} 处:{links[:3]} —— 微博正文外链会切掉"
                        f"公域推荐,导流应放评论区/主页置顶"))
    else:
        out.append(_row(OK, "L3", "正文外链", "无(干净)"))

    contacts = sorted(set(_CONTACT_RE.findall(text)))
    if contacts:
        out.append(_row(WARN, "L3", "疑似联系方式",
                        f"{contacts[:4]} —— 平台最敏感,建议移到评论区"))
    else:
        out.append(_row(OK, "L3", "联系方式", "无"))

    hits = [w for w in _SENSITIVE if w in text]
    out.append(_row(WARN if hits else OK, "L3", "广告敏感词",
                    str(hits) if hits else "无"))

    # 重复度:同一标题发过 = 换不来量,还可能判"重复内容"
    # ★ 标题不在 published_posts 上(那里只有 url/tid),得顺着
    #   PublishedPost.task_id → PublishTask.material_id → Material.title 取。
    #   旧写法 `p.title` 在账号一帖未发时永远不报错(**生成器空转不取值**),
    #   首帖发出去当天才现形 —— 2026-11-09 彩排实测崩溃。
    dup = 0
    if mat.title:
        titles = db.execute(
            select(Material.title)
            .join(PublishTask, PublishTask.material_id == Material.id)
            .join(PublishedPost, PublishedPost.task_id == PublishTask.id)
            .where(PublishedPost.account_id == acc.id)).scalars().all()
        dup = sum(1 for t in titles if (t or "").strip() == mat.title.strip())
    out.append(_row(BAD if dup else OK, "L3", "同号同题重复",
                    f"已发过 {dup} 次" if dup else "无重复"))

    # 与**更早的**同平台库存撞题(2026-11-09):计划一次排多条时,两条同题
    # 会一前一后发出去 = 平台判重复内容。只跟 id 更小的比 —— 先发的那条
    # 没毛病,该拦的是后发的那条,否则两条互相判死、谁都发不出去。
    from app.services.drygoods import _too_similar

    older = [m.title for m in db.scalars(select(Material).where(
        Material.state == "pending",
        Material.platform_hint == mat.platform_hint,
        Material.id < mat.id)).all() if m.title]
    if older and _too_similar(mat.title, older):
        clash = next(t for t in older if _too_similar(mat.title, [t]))
        out.append(_row(WARN, "L3", "与库存素材撞题",
                        f"与《{clash[:20]}》同题 —— 同期发两条会被判重复内容"))
    else:
        out.append(_row(OK, "L3", "库存撞题", "无"))

    # 盘链体检(2026-11-09):此前四层**完全不看链接**,一条已经失效的分享、
    # 或者带同行公众号的分享,都能一路绿灯发出去 —— 首帖那条链就是这么出去的。
    # ★ 这里只读(`inspect_share` 不打任何写接口):彩排的纪律是"观测不改变",
    #   改名/重建分享留到发布路径确认要发时再做。
    out.extend(check_pan_link(db, mat, get_settings()))
    return out


def check_pan_link(db: Session, mat: Material,
                   st: Settings | None = None) -> list[dict]:
    """L3 子项:这条素材挂的网盘链还活着吗、读者看到的名字干净吗。

    ★ 2026-11-30 与 `link_fallback.link_of` 对齐。以前这里只看 `pan.our_url`,
      死了就判 BAD —— 而发布路径会**降级借原链**(`local_borrow`),两边口径
      分叉的结果是:彩排红灯、真发却能发,人照着红灯去换链,白忙。
      "多把尺子必须同源"这条纪律在这儿的具体含义 = 彩排判的链必须就是
      发布要用的那条链。
    """
    from app.db.models import PanLink
    from app.services import link_fallback
    from app.services.pan_bridge import (LINK_DEAD, LINK_DIRTY, LINK_OK,
                                         inspect_share)
    from config.settings import get_settings

    if not mat.pan_link_id:
        return [_row(OK, "L3", "网盘链", "无(纯内容帖)")]
    pan = db.get(PanLink, mat.pan_link_id)
    if pan is None:
        return [_row(WARN, "L3", "网盘链", f"素材指向 #{mat.pan_link_id},库里查无此链")]

    st = st or get_settings()
    own_ok, own_why = link_fallback.own_usable(pan, st)
    if not own_ok:
        #: 自有链用不了 → 看发布路径会不会退到借原链。会退就只是 WARN:
        #: 帖子真能发、读者真能打开,红灯会把人引去修一条本来就不打算用的链。
        borrow_url, borrow_why = link_fallback.local_borrow(db, mat, st)
        if borrow_url:
            return [_row(WARN, "L3", "盘链降级(借原链)",
                         f"#{pan.id} 自有链不可用({own_why}) —— 本次发同资源原链,"
                         f"读者可打开:{borrow_url[:44]}")]
        return [_row(BAD, "L3", "盘链不可用",
                     f"#{pan.id} {own_why};原链也借不到:{borrow_why} "
                     "—— 换链,否则读者点开是死的")]

    url = (pan.our_url or "").strip()
    info = inspect_share(url, db=db)

    state = info.get("state")
    if state == LINK_OK:
        return [_row(OK, "L3", "盘链存活与命名",
                     f"#{pan.id} 正常,读者看到「{info.get('title') or '-'}」")]
    if state == LINK_DIRTY:
        return [_row(BAD, "L3", "盘链带同行引流",
                     f"#{pan.id} {info.get('reason')} —— 发布前会自动改名重建"
                     "(失败则拦下)")]
    if state == LINK_DEAD:
        return [_row(BAD, "L3", "盘链已失效",
                     f"#{pan.id} {info.get('reason')} —— 换链,否则读者点开是死的")]
    return [_row(WARN, "L3", "盘链未能核实",
                 f"{info.get('reason') or '未知'} —— 不当死链处理,发布时再查一次")]


# ---------------------------------------------------------------- L4 计划
def check_plan(db: Session, acc: Account, st: Settings,
               at: datetime | None = None) -> list[dict]:
    """L4 计划层。`at` 与 L1 同一基准(见 `inspect` 的说明)。

    ★ 日限这一项必须走 `publisher.daily_used` —— 以前这里自己算
      "全平台滚动 24h + 微博 2/其余 3",而门禁用"知乎滚动 24h、其余自然日
      + platform_daily_cap":同一件事两个答案。2026-11-23 实测 #81(微博
      11-23 21:49)被 L4 判"近 24h 已发 2 条",而按微博自然日当天一条没发。
    """
    from app.services.publisher import daily_used

    at = at or datetime.now()
    out: list[dict] = []
    need = float(getattr(st, "min_post_gap_h", 0) or 0)
    if acc.last_post_at:
        gap_h = (at - acc.last_post_at).total_seconds() / 3600
        out.append(_row(OK if gap_h >= need else BAD, "L4", "距上次发帖",
                        f"{gap_h:.1f}h(要求 ≥{need:g}h)"))
    else:
        out.append(_row(OK, "L4", "距上次发帖", "本号尚未发过 —— 首帖"))

    n, cap = daily_used(db, acc, st, at=at)
    label = "近24h" if acc.platform == "zhihu" else "今日"
    out.append(_row(OK if n < cap else BAD, "L4", f"{label}已发",
                    f"{n} 条(单号上限 {cap},新号宁少勿多)"))
    return out


def inspect(db: Session, acc: Account, mat: Material,
            target: Target | None = None,
            task_id: int | None = None,
            at: datetime | None = None) -> dict:
    """跑完四层,返回 `{rows, bad, warn, final_text}`。

    ★ `at` = 判定基准时刻(2026-11-23 修)。彩排经常**提前一天**跑一条任务,
      而门禁的时间类判据(休息日/日限/间隔/静默)默认拿"现在"算 ⇒ 明天的
      任务被今天的日限和间隔拦下。默认取 `max(now, 任务计划时刻)`:
        - 未来的任务 → 用它的计划时刻(模拟"到点那一刻是什么情况");
        - 已过期/现在的任务 → 用 now(模拟"现在就发能不能过")。
      不传 `at` 又给了 `task_id` 时自动推导;两者都没有才退化为 now。
    """
    st = get_settings()
    if at is None and task_id is not None:
        from app.db.models import PublishTask

        t = db.get(PublishTask, task_id)
        if t is not None and t.scheduled_at:
            at = max(datetime.now(), t.scheduled_at)
    text = final_text(acc.platform, mat.title, mat.body or "")
    rows: list[dict] = []
    rows += check_account(db, acc, mat, target, task_id, at=at)
    rows += check_cred(db, acc)
    rows += check_content(db, acc, mat, text)
    rows += check_plan(db, acc, st, at=at)
    return {"rows": rows, "final_text": text,
            "bad": sum(1 for r in rows if r["level"] == BAD),
            "warn": sum(1 for r in rows if r["level"] == WARN)}
