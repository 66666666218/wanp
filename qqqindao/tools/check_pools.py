"""盘一下三个网盘还能发多久，并实抽一轮验证"多盘轮转"真的轮到了每一个盘。

用法::

    python tools/check_pools.py            # 只数池子（**不建分享链**，不消耗写配额）
    python tools/check_pools.py --draw 5   # 按当前 DAILY_ROLLOUT 的量实抽一轮

## 为什么要分开两种模式

「数池子」必须是**只读**的（列目录 + 本地过滤），不该消耗任何写配额 ——
建分享链是**写操作**，密集建必然撞限流。所以默认模式绕开 `Source.pool()`，
只用各自的 `_iter_items` / `list_candidates` 列目录，再套同一套过滤规则。

`--draw` 才是真抽：它会真的建 N 条分享链（跟一轮投放做的事一样），
用来验证「百度里的、迅雷里的也都发出去」—— 看分布是不是每个盘都有份。

⚠️ 迅雷侧**不能**用 `XunleiSource._collect` 来数：它内部会 `share_item()`
真建链，数一次就等于建几百条分享。只读路径走 `xl.list_candidates` + `_content_clean`。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from qqdrive.core.config import load_config                      # noqa: E402
from qqdrive.services.accounts import AccountRegistry, AccountRotator  # noqa: E402
from qqdrive.services.multi import MultiSource, build_combos     # noqa: E402
from qqdrive.services.source import (                            # noqa: E402
    _content_clean, drive_display_name, is_adult, is_noise_name,
    looks_like_resource, make_source,
)

_noop = lambda _m: None  # noqa: E731


def usable_title(raw: str) -> str:
    """过滤后还能不能发；返回清洗后的标题，空串 = 不可用。

    ⚠️ 必须与各 `Source.pool()` 里的判据**逐条一致**，否则报出来的
    "还能发几天"是虚的。
    """
    if not raw:
        return ""
    if is_adult(raw):
        return ""
    if not looks_like_resource(raw, allow_adult=False):
        return ""
    title = drive_display_name(raw)
    if not title or is_noise_name(title):
        return ""
    return title


def _iter_raw(pan: str, src):
    """只读列目录，产出**原始**盘名（不建任何分享链）。"""
    if pan == "quark-own":
        from qqdrive.services.quark import QuarkDrive
        q = QuarkDrive(src._cookie)
        try:
            for item in src._iter_items(q, _noop):
                yield str(item.get("file_name") or "")
        finally:
            q.close()
    elif pan == "baidu-own":
        from qqdrive.services import baidu
        client = baidu.BaiduOwnClient(src._cookie)
        try:
            for item in src._iter_items(client, _noop):
                yield str(item.get("server_filename") or "")
        finally:
            client.close()
    elif pan == "xunlei":
        from qqdrive.services import xunlei as xl
        # ⚠️ 多账号时凭据要接管（refresh_token 轮换会写回）
        with xl.using_account(src._cred()):
            for cand in xl.list_candidates(limit=5000):
                if str(cand.get("kind")) != "drive#folder":
                    continue
                raw = str(cand.get("name") or "")
                if not raw:
                    continue
                # 目录名干净不代表内容干净 —— 与 pool() 同一条判据（只读）
                if not _content_clean(cand):
                    continue
                yield raw
    else:
        raise SystemExit(f"不支持的源：{pan}")


def count_pool(pan: str, combos, cfg) -> tuple[int, int, int]:
    """返回 (候选数, 可用数, **去重后**数)。

    ⚠️ 「可用数」是**虚的**，不能直接拿来算"还能发几天"：实测夸克 1206 条里
    一半是同文副本（`霸王茶姬自定义杯贴` ×21），`resource_key` 去重后只剩 599。
    所以必须再过一遍"同名异写"判重，出来的才是**真正能发的条数**。
    """
    from qqdrive.services.source import accept_for_publish

    candidates = usable = distinct = 0
    seen: set[str] = set()
    seen_d: set[str] = set()
    for combo in combos:
        if combo.pan != pan:
            continue
        try:
            src = make_source(pan, cfg, "", cookie=combo.cookie)
        except Exception as exc:  # noqa: BLE001
            print(f"   {combo.name}: 建源失败 {type(exc).__name__}: {str(exc)[:60]}")
            continue
        for raw in _iter_raw(pan, src):
            candidates += 1
            title = usable_title(raw)
            if not title:
                continue
            usable += 1
            if not accept_for_publish(title, seen=seen, seen_d=seen_d):
                distinct += 1
    return candidates, usable, distinct


def _pan_of(url: str) -> str:
    if "quark.cn" in url:
        return "quark"
    if "baidu.com" in url:
        return "baidu"
    if "xunlei.com" in url:
        return "xunlei"
    return "?"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--draw", type=int, default=0,
                    help="实抽 N 条（会真的建分享链），用来验证多盘轮转分布")
    args = ap.parse_args()

    cfg = load_config()
    pans = list(cfg.daily.pans)
    per_round = cfg.daily.rollout_targets * cfg.daily.rollout_per
    print(f"DAILY_PAN = {pans}")
    print(f"每轮量 = {cfg.daily.rollout_targets} 目标 × {cfg.daily.rollout_per} 条"
          f" = {per_round}")

    registry = AccountRegistry.load()
    rotator = AccountRotator.load(registry)
    combos = build_combos(pans, registry, cfg=cfg)
    print(f"组合 {len(combos)} 个：" + ", ".join(c.name for c in combos))
    print()

    if not args.draw:
        tu = td = 0
        for pan in pans:
            c, u, d = count_pool(pan, combos, cfg)
            tu += u
            td += d
            print(f"  {pan:<12} 候选 {c:>5} → 可用 {u:>5} → **去重后 {d:>5}**")
        print(f"  {'合计':<12}         可用 {tu:>5} → **去重后 {td:>5}**"
              f"（去掉 {tu - td} 条同文副本/同名异写）")
        day = per_round * 12
        print(f"\n按 12 轮/天 × {per_round} 条 = {day} 条/天 估算："
              f"**约 {max(td // max(day, 1), 0)} 天见底**"
              f"（按未去重的 {tu} 条算会虚报到 {max(tu // max(day, 1), 0)} 天）")
        print("⚠️ 实际产出还被 `PUBLISH_DAILY_LIMIT × 可用 ok 目标数` 削顶"
              "（现在 3 × 17 ≈ 51 条/天）")
        return 0

    src = MultiSource(cfg=cfg, store_path="", combos=combos, rotator=rotator,
                      own_dir=cfg.daily.own_dir, own_exclude=cfg.daily.own_exclude)
    got = src.pool(args.draw, log=print)
    print(f"\n实抽 {len(got)} 条：")
    tally: dict[str, int] = {}
    for r in got:
        p = _pan_of(r.share_url)
        tally[p] = tally.get(p, 0) + 1
        print(f"  [{p:<6}] {r.name[:32]:<32} {r.share_url} {r.passcode}")
    print("\n分布：" + " / ".join(f"{k} {v}" for k, v in tally.items()))
    missing = {"quark", "baidu", "xunlei"} - set(tally)
    if missing:
        print(f"❌ 这轮没轮到：{missing} —— 多盘轮转没生效")
        return 1
    print("✅ 三个盘都出素材了")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
