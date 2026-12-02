# -*- coding: utf-8 -*-
"""★ 把 `224011` 的响应报文**完整拆开**看：里面有没有验证码票据。

背景(2026-11-24):
  协议发主题帖稳定 224011；本机住宅 IP + 纯文字 + 个人吧照样 224011；
  真浏览器(无头/有头、本机/代理)打开吧页**直接跳** wappass 旋转验证。
  ⇒ 出口 IP 不是主因，账号/动作级挑战才是。

  剩下的问题只有一个：**服务端给不给"可自助攻破"的票据**。
  App 端遇到 224011 的正常流程是「拉图片验证码 → 带 vcode/vcode_md5 重发」。
  如果响应里带图片地址或 md5，就等于给了可以 OCR 攻破的路；
  如果什么都不给，那 App 协议这条路就是死的，只能回浏览器。

用法:
  python tools/tieba_vcode_probe.py --account 4 --forum 飞鱼知州
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from vendor._compat import _default_logging, get_logger  # noqa: E402

_default_logging()
log = get_logger("tieba_vcode_probe")


def _read_vint(buf: bytes, pos: int) -> tuple[int, int]:
    result, shift = 0, 0
    while True:
        b = buf[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        if not b & 0x80:
            return result, pos
        shift += 7


def walk(buf: bytes, prefix: str = "", depth: int = 0) -> None:
    """递归拆 protobuf，把每个字段都打出来。**不做语义猜测** —— 猜错
    字段含义比不知道更贵（这项目里已经有过一次：拿"看起来不可能的 uid"
    当探针，结果锁死了整条链路一个月）。"""
    pos = 0
    n = len(buf)
    while pos < n:
        try:
            key, pos = _read_vint(buf, pos)
        except IndexError:
            print(f"{prefix}(尾部残缺,剩 {n - pos} 字节)")
            return
        field, wt = key >> 3, key & 0x07
        tag = f"{prefix}{field}"
        try:
            if wt == 0:
                v, pos = _read_vint(buf, pos)
                print(f"  {tag}: varint = {v}")
            elif wt == 2:
                ln, pos = _read_vint(buf, pos)
                raw = buf[pos:pos + ln]
                pos += ln
                txt = ""
                try:
                    s = raw.decode("utf-8")
                    if s.isprintable() and s:
                        txt = f"  ← str {s[:120]!r}"
                except UnicodeDecodeError:
                    pass
                print(f"  {tag}: len={ln} hex={raw.hex()[:160]}{txt}")
                if not txt and depth < 5 and ln:
                    walk(raw, prefix=f"{tag}.", depth=depth + 1)
            elif wt == 5:
                print(f"  {tag}: fixed32 = {buf[pos:pos + 4].hex()}")
                pos += 4
            elif wt == 1:
                print(f"  {tag}: fixed64 = {buf[pos:pos + 8].hex()}")
                pos += 8
            else:
                print(f"  {tag}: 未知 wire type {wt}，停止")
                return
        except IndexError:
            print(f"  {tag}: (字段被截断)")
            return


async def _run(account_id: int, forum: str, title: str, content: str) -> int:
    from tools.tieba_publish import (ADD_THREAD_CMD, ADD_THREAD_PATH,
                                     _load_account, _send, build_add_thread)
    from vendor._compat import aiotieba_session

    bduss, stoken, proxy_url = _load_account(account_id)
    if not bduss:
        print("✗ 没有 bduss")
        return 3
    print(f"出口: {proxy_url or '（本机直连）'}")

    async with aiotieba_session(bduss, stoken, proxy_url=proxy_url) as client:
        await client._Client__init_tbs()
        tbs = client.account.tbs
        fid = await client.get_fid(forum)
        print(f"fid={fid} tbs={tbs[:8]}…")
        payload = build_add_thread(client, fid=fid, kw=forum, title=title,
                                   content=content, tbs=tbs, stoken=stoken)
        print(f"\n── 请求 {len(payload)} 字节 ──")
        walk(payload)
        body = await _send(client, ADD_THREAD_PATH, ADD_THREAD_CMD, payload)

    print(f"\n── 响应 {len(body)} 字节 hex={body.hex()} ──")
    if not body:
        print("（空响应体）")
        return 5
    walk(body)
    print("\n★ 判读口径：要找的是**图片地址 / md5 / 票据 token** 这类字段。")
    print("   全无 ⇒ App 协议无自助取码入口，回去做浏览器；")
    print("   有   ⇒ 下载图片 → OCR → 带 vcode+vcode_md5 重发。")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="224011 响应报文解剖")
    ap.add_argument("--account", type=int, required=True)
    ap.add_argument("--forum", required=True)
    ap.add_argument("--title", default="测试")
    ap.add_argument("--content", default="测试一下通道，请忽略。")
    args = ap.parse_args(argv)
    return asyncio.run(_run(args.account, args.forum, args.title, args.content))


if __name__ == "__main__":
    raise SystemExit(main())
