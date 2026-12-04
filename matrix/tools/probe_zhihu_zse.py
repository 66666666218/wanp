"""零风险验证知乎 `x-zse-96` 移植是否与线上一致。

做法：用真实浏览器会话访问知乎首页，**只读**请求头里的 `x-zse-96`，
再用同一组 (path, d_c0, body) 在 Python 里复算并逐条比对。

★ 全程不发送任何写请求，不改动任何数据 —— 只是旁听浏览器自己发出的请求。
★ 之所以能这么验证：signSource 里没有时间戳，同一输入永远同一签名。
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import argparse  # noqa: E402
import json  # noqa: E402

from app.db.database import get_session_factory  # noqa: E402
from app.db.models import Account  # noqa: E402
from vendor.zhihu_zse import zse96_header  # noqa: E402


def _path_with_query(url: str) -> str:
    """与上游 `"/" + url.substringAfter("//").substringAfter('/')` 等价。

    ★ 不能走 urlparse 重组 —— 那会重新编码 query，而服务端是按**原始请求行**
      重算签名的，`%2C` 和 `,` 是两个不同的签名。
    """
    rest = url.split("://", 1)[1]
    return rest[rest.find("/"):]


def _dc0(cookie: str) -> str:
    for part in cookie.split(";"):
        name, _, value = part.strip().partition("=")
        if name == "d_c0":
            return value
    return ""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--account", type=int, default=5)
    ap.add_argument("--timeout", type=float, default=12.0)
    ap.add_argument("--save", default="",
                    help="把原始样本存成 JSON，供离线试参数变体"
                         "（别为了试一个猜测反复开浏览器）")
    args = ap.parse_args()

    from app.infra.browser import open_session

    caught: list[dict] = []

    def on_request(req) -> None:
        try:
            if req.method not in ("GET", "POST"):
                return
            # ★ cookie 在 `headers` 里通常被抹掉，要 `all_headers()` 才拿得到
            try:
                headers = req.all_headers()
            except Exception:                        # noqa: BLE001
                headers = req.headers
            sig = headers.get("x-zse-96")
            if not sig or not sig.startswith("2.0_"):
                return
            caught.append({
                "url": req.url,
                "method": req.method,
                "zse93": headers.get("x-zse-93", ""),
                "zst81": headers.get("x-zst-81", ""),
                "sig": sig,
                "body": req.post_data,
                "cookie": headers.get("cookie", ""),
                "dc0": _dc0(headers.get("cookie", "")),
                "x_headers": {k: v for k, v in headers.items()
                              if k.lower().startswith("x-")},
            })
        except Exception:                            # noqa: BLE001
            pass

    with get_session_factory()() as db:
        acc = db.get(Account, args.account)
        if acc is None:
            print(f"✗ 账号 {args.account} 不存在")
            return 3

    with open_session(acc, platform="zhihu") as s:
        s.page.on("request", on_request)
        s.goto("https://www.zhihu.com/")
        s.human_pause(3.0, 4.5)
        # 滚动一下，多制造几个 API 请求（首页正文是懒加载的）
        try:
            s.page.mouse.wheel(0, 1500)
        except Exception:                            # noqa: BLE001
            pass
        s.human_pause(2.0, 3.0)

        if not caught:
            print("✗ 没抓到带 x-zse-96 的请求 —— "
                  "可能页面没走到 API，或该会话未登录")
            return 4

        if args.save:
            Path(args.save).write_text(
                json.dumps(caught, ensure_ascii=False, indent=1),
                encoding="utf-8")
            print(f"原始样本已存 {args.save}（{len(caught)} 条）\n")

        first = caught[0]
        print("诊断（第 1 条）：")
        print(f"  d_c0 = {first['dc0']!r}")
        print(f"  x-* 请求头 = {sorted(first['x_headers'])}")
        print(f"  x-zst-81 长度 = {len(first['zst81'])}")
        print()

        ok = bad = 0
        print(f"抓到 {len(caught)} 个带签名的请求，逐个复算：\n")
        seen: set[str] = set()
        for item in caught:
            path = _path_with_query(item["url"])
            key = f"{item['method']} {path}"
            if key in seen:
                continue
            seen.add(key)

            if not item["dc0"]:
                print(f"  ? {key}\n    cookie 里没有 d_c0，跳过")
                continue

            try:
                mine = zse96_header(path, item["dc0"],
                                    zse93=item["zse93"] or "101_3_3.0",
                                    body=item["body"])
            except Exception as exc:                 # noqa: BLE001
                print(f"  ✗ {key}\n    复算异常 {type(exc).__name__}: {exc}")
                bad += 1
                continue

            if mine == item["sig"]:
                ok += 1
                print(f"  ✓ {item['method']} {path[:88]}")
            else:
                # GET 不带 body 失败时，再试"把空串当 body"的情形
                alt = zse96_header(path, item["dc0"],
                                   zse93=item["zse93"] or "101_3_3.0",
                                   body=item["body"] if item["body"] else "")
                if alt == item["sig"]:
                    ok += 1
                    print(f"  ✓ {item['method']} {path[:88]}"
                          f"  (body 需按空串参与)")
                else:
                    bad += 1
                    print(f"  ✗ {item['method']} {path[:88]}")
                    print(f"    线上 {item['sig']}")
                    print(f"    复算 {mine}")
                    if item["body"]:
                        print(f"    body {item['body'][:100]!r}")

    print(f"\n结果：{ok} 一致 / {bad} 不一致 / 共 {len(seen)} 条唯一请求")
    return 0 if bad == 0 and ok else 5


if __name__ == "__main__":
    raise SystemExit(main())
