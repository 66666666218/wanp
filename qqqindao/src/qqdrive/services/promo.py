"""引流文件判据（搬运自 redian 的 quark_dup 词表；方向相反，词表复用）。

需求方口径（2026-10-14）：qqqindao 的 Layer 2 = 在网盘资源里
    * 删除**别人**的引流文件（强模式命中且不是我们自己的简介）
    * 写入**我们自己的**简介文件

本模块只负责**判断**：给定一个文件名，它是不是「别人的引流」，
以及它属于「强模式（可删）」还是「弱模式（只报告、不删）」。
真正的删 / 抄动作由各个网盘客户端在 dry-run 守卫下完成。

⚠️ 词表来源与收敛依据（见 redian/app/services/quark_dup.py 顶部注释）：
    * 裸 `扫码` / `二维码` / `推广` / `公众号` 已去掉 —— 真资源尾部常挂
      「公众号xx分享」这类**来源标注**，按整名匹配会误删真资源本体。
    * 判据必须「剥掉括号内容之后再比」（`strip_brackets`）—— `【先保存才能看】`
      这类广告后缀挂在真资源名后，按整名会误删资源本体。
    * 裸 `代发` / `引流` 已去掉 —— `快递代发` 是真文档、`去引流版` 可能是干净版。
"""

from __future__ import annotations

import re

#: 强模式：命中即判定为别人的引流（指令式文件名，整名即广告）。可删。
STRONG_PATTERNS = (
    "切勿卸载", "不要卸载", "卸载网盘", "别卸载",
    "后续资源会同步更新", "请第二天重新打开", "重新打开网盘", "打开网盘下载",
    "下载前必看", "解压前必看", "先保存在", "先保存再", "先保存才能看", "保存后随时观看",
    "不易丢", "不要直接打开", "要下载到电脑", "下载到电脑里面",
    "点进去分开转存", "分开转存再使用",
    "加群", "进群", "赚米",
    # ⚠️ 整组「代发」词已于 2026-10-15 **移除**（原本有 招代发/代发兼职/代发助手/
    #   代发赚/代发日入）—— 这些是**我们自己的业务词**，不是别人的引流。
    #   实测踩过：`招兼职代发日入200-500.jpg`（我们的招代发图）被判成 strong 差点删掉。
    #   权衡：**误删自己人的代价 >> 漏删别人一条引流** —— 前者是事故，后者只是少清理一次。
    #   `PROTECT_NAMES` 是第二道保险，词表才是第一道。
    "微信扫码", "扫码注册", "扫码进群", "扫码打印", "扫码使用", "扫码即可", "扫码自助",
    "收藏不迷路", "防止丢失", "防丢失", "收藏防",
)

#: 弱模式：单看名字不足以判定 ⇒ **只报告，永不自动删**。
WEAK_PATTERNS = ("必看", "说明", "教程", "使用帮助", "注意", "公告",
                 "截图", "内部", "步骤", "福利")

#: 绝不删的文件名（我们自己的东西）兜底名单。
#:
#!⚠️ 这只是最低限度的兜底，别把它当成简介的完整保护 —— 简介一旦改名就静默失效。
#!   真正生效的是按配置「简介目录」现取文件名单（见各客户端 Layer 2 实现的
#!   `intro_protect` 逻辑），文件名怎么改都跟得上。
#:
#!⚠️ 但**现取名单也有失效的时候**（凭据故障 / 目录暂时取不到 ⇒ intro_items 为空
#!   ⇒ 这一层保护凭空消失）。所以下面这些**我们自己的宣传件**必须同时写死在这里：
#:   `招兼职代发日入200-500.jpg` 是**我们自己的招代发图**（2026-10-15 需求方确认
#:   「图片也需要加入进去」），而 STRONG_PATTERNS 里有 `代发日入` —— 不写死的话，
#:   哪一轮简介目录没取到，它就会被当成「别人的引流」删掉，删的还是我们自己的人。
PROTECT_NAMES = (
    "简介.doc",                        # 百度 / 迅雷盘的简介
    "热点监控第一时间获取.doc",          # 夸克盘的简介
    "招兼职代发日入200-500.jpg",        # 我们的招代发图（会被 `代发日入` 误伤）
)

#: 名字里的「标注」部分：【…】/（…）/(…)/[…]。
_BRACKET_RE = re.compile(r"[【（(\[][^】）)\]]*[】）)\]]")


def strip_brackets(name: str) -> str:
    """剥掉名字里的括号标注（来源 / 广告后缀），用于判据匹配。

    例：`课时19485_…ppt【公众号dc008免费分享】.pptx` → `课时19485_…ppt`（安全）；
        `黄一鸣曝王S聪聊天记录【先保存才能看】.rar` → `黄一鸣曝王S聪聊天记录`（安全）；
        而真正的引流文件整名即广告，剥完一字不少，照样命中。
    """
    return _BRACKET_RE.sub("", str(name or ""))


def is_promo_name(name: str, *, protected: set[str] | None = None) -> bool:
    """名字是否命中**强模式**引流（剥括号后再比）。

    `protected` 里的名字**直接判非引流**（我们自己的简介，即便恰好含某些词）。
    """
    name = str(name or "")
    if protected is not None and name in protected:
        return False
    body = strip_brackets(name)
    return any(p in body for p in STRONG_PATTERNS)


def is_weak_promo(name: str) -> bool:
    """名字是否命中**弱模式**（只报告，不删）。"""
    body = strip_brackets(name)
    return any(p in body for p in WEAK_PATTERNS)


def classify(name: str, *, protected: set[str] | None = None) -> str:
    """三态分类：``"strong"``（可删）/ ``"weak"``（仅报告）/ ``"none"``。"""
    if is_promo_name(name, protected=protected):
        return "strong"
    if is_weak_promo(name):
        return "weak"
    return "none"


def find_promo_items(items: list[dict], *, protected: set[str] | None = None,
                     include_dirs: bool = False) -> dict[str, list[dict]]:
    """从网盘条目列表里挑引流文件。

    Args:
        items: 形如 ``{"fid":..., "file_name":..., "dir": bool}`` 的条目。
        protected: 受保护的文件名集合（我们的简介），命中即跳过。
            **默认**用 `PROTECT_NAMES` 兜底；调用方应传入配置里的简介文件名单。
        include_dirs: 目录项是否参与判定（默认只判文件）。

    Returns:
        ``{"strong": [...], "weak": [...]}`` —— strong 可删，weak 仅报告。
    """
    protected = set(PROTECT_NAMES) if protected is None else protected
    out: dict[str, list[dict]] = {"strong": [], "weak": []}
    for it in items:
        if it.get("dir") and not include_dirs:
            continue
        name = str(it.get("file_name") or "")
        if not name:
            continue
        kind = classify(name, protected=protected)
        if kind in out:
            out[kind].append(it)
    return out
