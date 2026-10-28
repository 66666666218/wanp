"""公众号接口错误码 → 人话。

★ 为什么单独一个模块:
   微信接口失败时只返回 {"errcode": 40164, "errmsg": "invalid ip ..."}。
   把整个 dict 直接抛给用户, 等于什么都没说 —— 尤其是 40164(IP 不在白名单),
   这是配多账号时**必然撞到**的第一个错, 但字面上完全看不出要干什么。

这里只收录有把握的码。不确定的宁可原样透出, 也不要瞎给处置建议 —— 
错误的指引比没有指引更浪费时间。
"""

from __future__ import annotations

from typing import Any

# errcode -> (一句话病因, 具体怎么修)
_HINTS: dict[int, tuple[str, str]] = {
    40164: (
        "当前机器的出口 IP 不在这个公众号的 IP 白名单里",
        "到该公众号后台「设置与开发 → 基本配置 → IP白名单」把出口 IP 加进去。"
        "注意是「每个公众号各自填一遍」, 不是「每个号用一个 IP」—— 同一台机器"
        "(同一个出口 IP)可以同时授权给任意多个号",
    ),
    40001: (
        "AppSecret 不对, 或 access_token 已失效",
        "检查 .env / 账号设置里的 WX_APPSECRET 是否复制完整(32 位); "
        "改了 AppSecret 后要删掉 data/.wx_token*.json 重新取",
    ),
    40125: (
        "AppSecret 无效",
        "后台「基本配置」里重置 AppSecret 后重新填; 重置会让旧 token 立刻失效",
    ),
    40013: (
        "AppID 无效",
        "检查 WX_APPID 是不是这个号自己的(不是别的号的、也不是开放平台的)",
    ),
    40007: (
        "media_id 无效 —— 通常是拿了别的账号的素材",
        "thumb_media_id / 封面素材是**账号级**的, A 号上传的 id 在 B 号用不了。"
        "删掉 data/.wx_material_<id>.json 让它对这个号重新上传即可",
    ),
    40014: (
        "access_token 无效",
        "删掉 data/.wx_token*.json 重新取; 常见于两个程序同时用同一个号刷 token",
    ),
    42001: (
        "access_token 过期",
        "删掉 data/.wx_token*.json 重新取; 正常会自动续期, 反复出现说明系统时间不准",
    ),
    45009: (
        "接口当日调用次数用完了",
        "等第二天 0 点重置, 或减少无用的重复调用(本系统的封面缓存就是为了省这个)",
    ),
    48001: (
        "这个接口没有权限 —— 账号未认证",
        "草稿箱接口(draft/add)要求**已认证**的订阅号或服务号。"
        "未认证号只能人工复制粘贴, 或走浏览器自动化(稳定性差很多)",
    ),
    50002: (
        "调用方不是该公众号 —— appid 与 token 不匹配",
        "多账号场景下常见于 token 串号: 检查是否把 A 号的 token 拿去调 B 号的接口",
    ),
}


def explain(data: Any) -> str:
    """把接口返回体翻译成一句能照着做的话。"""
    if not isinstance(data, dict):
        return str(data)

    errcode = data.get("errcode")
    errmsg = str(data.get("errmsg") or "").strip()

    try:
        code = int(errcode)
    except (TypeError, ValueError):
        return f"{errmsg or data}"

    hit = _HINTS.get(code)
    if hit:
        what, how = hit
        return f"[{code}] {what}。→ {how}" + (f"（微信原文: {errmsg}）" if errmsg else "")

    # 不认识的码: 保留原样, 但把 errcode 提到最前面, 方便去官方文档搜
    return f"[{code}] {errmsg or '接口返回未知错误'}"


def is_ip_whitelist(data: Any) -> bool:
    """这个返回是不是"IP 不在白名单"。

    设置页/CLI 需要单独识别它 —— 因为它能被用户自己解决,
    而且解法是"把 IP 加进去", 不是"改代码"。
    """
    if not isinstance(data, dict):
        return False
    try:
        if int(data.get("errcode") or 0) == 40164:
            return True
    except (TypeError, ValueError):
        pass
    return "ip" in str(data.get("errmsg") or "").lower() and "whitelist" in str(
        data.get("errmsg") or ""
    ).lower()
