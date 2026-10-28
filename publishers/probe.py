"""账号体检 —— 逐号验证"这个号现在能不能真的投草稿"。

★ 为什么需要它:
   多账号最容易翻车的不是代码, 是账号本身的状态: AppSecret 复制少了两位、
   出口 IP 忘了加白名单、号还没认证(没有 draft 权限)、草稿箱满了 100 条。
   这些错误在批量跑的时候只会变成一行 "创建草稿失败", 很难定位到是哪个号、哪一步。

   所以接号第一件事就是**逐号真跑一遍最小链路**: 取 token → 读草稿箱条数。
   这两步能覆盖 90% 的配置问题, 而且不往草稿箱里塞任何东西。
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

from core import accounts
from publishers import wechat_draft, wx_errors


@dataclass
class ProbeResult:
    account_id: int
    name: str
    source: str = ""
    configured: bool = False
    appid_tail: str = ""
    token_ok: bool = False
    token_error: str = ""
    ip_whitelist_ok: bool = True
    certified: bool = True
    draft_count: int = -1
    draft_limit: int = 100
    material_cached: int = 0
    verdict: str = "unknown"          # ok / no_cred / ip / auth / error
    next_step: str = ""
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _classify(err: str, r: ProbeResult) -> None:
    """把错误文本归到具体病灶上 —— 决定"下一步该改什么"。"""
    low = (err or "").lower()
    if "40164" in err or "whitelist" in low:
        r.verdict = "ip"
        r.ip_whitelist_ok = False
        r.next_step = ("到该号后台「设置与开发 → 基本配置 → IP白名单」加入本机出口 IP "
                       "（跑 python main.py ip 可查）。每个号各填一遍，填同一个 IP 即可")
    elif "48001" in err or "unauthorized" in low:
        r.verdict = "auth"
        r.certified = False
        r.next_step = "该号未认证，没有 draft/add 权限。需要先完成微信认证，或改人工复制粘贴"
    elif "40001" in err or "40125" in err or "invalid credential" in low:
        r.verdict = "no_cred"
        r.notes.append("AppSecret 可能复制不完整（应为 32 位），或已被重置")
        r.next_step = "后台重置 AppSecret 后重新填写；重置会让旧 token 立刻失效"
    elif "40013" in err:
        r.verdict = "no_cred"
        r.notes.append("AppID 无效 —— 确认是不是这个号自己的")
        r.next_step = "检查 AppID 是否填错/串号"
    elif "45009" in err:
        r.verdict = "quota"
        r.notes.append("接口当日调用次数已用完")
        r.next_step = "等次日 0 点重置；期间不要反复重试"
    else:
        r.verdict = "error"
        r.next_step = "看下面的原始错误；网络问题可加 FETCH_PROXY 或稍后重试"


def probe(account_id: int | None = None, deep: bool = True) -> ProbeResult:
    """体检一个号。deep=False 时只看本地配置，不联网。"""
    a = accounts.resolve(account_id)
    if a is None:
        return ProbeResult(account_id=-1, name="（无此账号）", verdict="no_cred",
                           next_step="先添加账号：python main.py account --add 名字 --appid ... --secret ...")

    r = ProbeResult(
        account_id=a.id, name=a.name, source=a.source, configured=a.configured,
        appid_tail=(a.appid[-4:] if a.appid else ""),
        material_cached=wechat_draft.material_cache_size(a.id),
        draft_limit=wechat_draft.DRAFT_LIMIT,
    )
    if not a.configured:
        r.verdict = "no_cred"
        r.next_step = "填 AppID / AppSecret（.env 或设置页「公众号账号」）"
        return r
    if not deep:
        r.verdict = "ok"
        r.notes.append("未联网：只确认了凭证齐全")
        return r

    # 1) 取 token —— 同时验证 AppID/Secret 与 IP 白名单
    try:
        wechat_draft.get_token(a.id)
        r.token_ok = True
    except Exception as e:  # noqa: BLE001
        err = str(e)
        r.token_error = err
        _classify(err, r)
        return r

    # 2) 读草稿箱条数 —— 验证 draft 权限是否开通（未认证号这里会挂）
    try:
        n = wechat_draft.draft_box_size(wechat_draft.get_token(a.id), force=True,
                                        account_id=a.id)
        r.draft_count = int(n)
    except Exception as e:  # noqa: BLE001
        err = str(e)
        r.token_error = err
        _classify(err, r)
        return r

    r.verdict = "ok"
    left = r.draft_limit - r.draft_count
    if left <= 0:
        r.verdict = "draft_full"
        r.next_step = (f"草稿箱已满 {r.draft_count}/{r.draft_limit}，"
                       f"先去后台删或发布一些才能继续投")
    elif left <= 10:
        r.notes.append(f"草稿箱只剩 {left} 条，建议清理")
        r.next_step = "可以先投，但很快会满"
    else:
        r.next_step = f"可以投递（草稿箱 {r.draft_count}/{r.draft_limit}）"
    return r


def probe_all(deep: bool = True) -> list[ProbeResult]:
    return [probe(a.id, deep=deep) for a in accounts.list_accounts()]


VERDICT_LABEL = {
    "ok": "可用",
    "no_cred": "凭证问题",
    "ip": "IP 白名单",
    "auth": "未认证",
    "quota": "额度用尽",
    "draft_full": "草稿箱满",
    "error": "其他错误",
    "unknown": "未知",
}


def summarize(results: list[ProbeResult]) -> str:
    """一句话总结，给 CLI/接口直接用。"""
    if not results:
        return "还没有任何账号"
    ok = [r for r in results if r.verdict == "ok"]
    bad = [r for r in results if r.verdict not in ("ok",)]
    if not bad:
        return f"全部 {len(ok)} 个号可用"
    reasons = {}
    for r in bad:
        reasons[VERDICT_LABEL.get(r.verdict, r.verdict)] = \
            reasons.get(VERDICT_LABEL.get(r.verdict, r.verdict), 0) + 1
    detail = "、".join(f"{k} {v} 个" for k, v in reasons.items())
    return f"{len(ok)}/{len(results)} 可用（{detail}）"
