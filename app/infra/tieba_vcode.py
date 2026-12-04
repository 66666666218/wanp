# -*- coding: utf-8 -*-
"""贴吧 App 协议出码 → 自动过一次验证 → 协议免码重发。

## 为什么这条路成立（2026-12-04 实证，不是推测）

贴吧的验证**状态挂在整个账号会话上，不挂在某一条通道上**：

| 观测 | 结果 |
|---|---|
| 协议发主帖（cmd=309730） | `errno=5 验证码不正确`（要码） |
| 同刻打开 `pic_url` 那道验证并过关 | 页面「验证通过」 |
| 过关后再发同一条协议请求 | `errno=230020 标题为空` —— 业务校验，**不再要码** |

`230020` 是"报文解析成功、被业务规则拒绝"的形态；要码时是 `5`。两者不会混淆。
所以**不需要**把 stk 塞回 `DataReq.vcode`（§23 的 9 条排除矩阵已经证明那条路
不通，真机也不填）——要码的解药是"让会话完成一次人机验证"，不是"在本请求里
带答案"。

## 本模块做什么

给一个 `pic_url`（`PostAntiInfo.vcode_pic_url`）与账号，开**同出口**的无头
浏览器把这道验证过一次，交回 `{ok, dx, note, shot}`。调用方（`adapters.tieba`）
在 `ok=True` 时重发一次协议请求即可。

## 纪律

- **只解一次**：票据一次性，解错就停，不连拖（连拖只会让出口更脏）。
- **只用于"过码"**：不替代发帖，也不改账号状态机 —— 解不开就当通道本次
  不可用，上层继续走原有的 `retry-later:`。
- **一号一 IP**：浏览器走账号绑定出口，与协议触发/重发同源；不带 `direct`。
"""
from __future__ import annotations

import contextlib
from typing import Any

from vendor._compat import get_logger

log = get_logger("tieba_vcode")

#: 打开票据页后等 SDK 把验证码渲染出来的上限。实测 3~6s 足够；
#: 给 12s 是留给慢出口（代理抖动时不要一进来就判"页面上没有验证码"）。
_RENDER_WAIT_MS = 12000

#: 不带 `ext` 也能出题（2026-12-04 实测：`GET aiCode` 直接 200 + p_puzzle）。
#: 所以响应里没带 `pic_url` 时不必放弃 —— 用这个兜底地址同样能过一次，
#: 而验证状态是按 BDUSS+出口 记的，与具体是哪张票据无关。
DEFAULT_PIC_URL = ("https://tieba.baidu.com/mo/q/wise-grow-operate/aiCode"
                   "?sub_id=tb_client_post_bfe&is_shenshou=0")


def solve(account: Any, pic_url: str = "", *, timeout_s: int = 120) -> dict:
    """打开 `pic_url` 把这道验证过一次。

    返回 `{"ok": bool, "dx": float, "note": str, "shot": str, "drag": str}`。
    `ok=False` 只代表"这次没过"，**不代表账号有问题** —— 调用方不得据此罚号。

    ★ 必须用无头浏览器：这道验证是移动端 UA 下的 touch SDK，纯协议要自己
      复现它的加密轨迹（`cap/log` 的 `fs` 参数，VMP 混淆），成本远高于收益。
      而"过一次"这件事每天只做一两次，浏览器是合适的工具。

    ★ `pic_url` 为空时回落 `DEFAULT_PIC_URL`：两者只是"票号"不同，
      验证过一次之后生效的是账号会话，所以照样能把发帖救回来。
    """
    url = (pic_url or "").strip() or DEFAULT_PIC_URL

    from app.infra.browser import open_session
    from app.infra.tieba_slider import solve as solve_wall

    try:
        with open_session(account, platform="tieba", headless=True) as s:
            if not s.goto(url, timeout=_RENDER_WAIT_MS):
                return {"ok": False, "note": "票据页打不开"}
            s.human_pause(1.2, 2.0)
            # `solve()` 自己会等 SDK 把题图渲染出来（"加载中"判据），
            # 也会分诊题型；这里只负责开页与交回结果。
            res = solve_wall(s.page)
            res.setdefault("note", "")
            log.info("贴吧过码: ok=%s dx=%s conf=%s drag=%s note=%s",
                     res.get("ok"), res.get("dx"), res.get("confidence"),
                     res.get("drag", ""), res.get("note", "")[:80])
            return res
    except Exception as exc:  # noqa: BLE001
        # 浏览器起不来 / 出口不通 / 页面结构变了 —— 都是"本次解不了"，
        # 不是账号结论。上层照旧 retry-later。
        log.warning("贴吧过码异常: %s: %s", type(exc).__name__, str(exc)[:120])
        return {"ok": False, "note": f"{type(exc).__name__}: {str(exc)[:100]}"}


def _selftest() -> None:  # pragma: no cover - 手工排障入口
    from app.db.database import get_session_factory
    from app.db.models import Account
    import sys

    db = get_session_factory()()
    try:
        acc = db.get(Account, int(sys.argv[1]))
        print(solve(acc, sys.argv[2]))
    finally:
        db.close()


if __name__ == "__main__":  # pragma: no cover
    with contextlib.suppress(Exception):
        _selftest()
