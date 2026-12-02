# -*- coding: utf-8 -*-
"""单条链路成本测算(2026-11-19)。

口径:一条链路 = 采集 → 转存换链 → 生成物料 → 选号 → 发布 → 巡检 → 顶帖 → 养号。
其中**只有 LLM 随篇数变动**;代理/网盘/机器都是包月固定支出 ——
所以"一篇多少钱"必须先说按什么产量摊,否则数字没有意义。

用法:
    python -X utf8 tools/cost_per_post.py
    python -X utf8 tools/cost_per_post.py --proxy-price 15 --pan-price 15
    python -X utf8 tools/cost_per_post.py --per-day 5

★ 单价是参数不是事实。代理单价按你实际采购价传(天星三条),
   别把默认值当结论。LLM 取 DeepSeek 官方中文价目表
   (deepseek-v4-flash:输入 1 元/百万、输出 2 元/百万)。
"""
from __future__ import annotations

import argparse
import sqlite3
from pathlib import Path

DB = Path("data/matrix.db")

#: LLM 单次改写的 token 估算(按 vendor/llm_client.py 的 prompt 实拼):
#:   固定模板+system ≈600 字,标题 20,原文取 source_posts.snippet 均值,
#:   输出取 materials.body 均值;1 汉字 ≈ 0.67 token。
FIXED_PROMPT_CHARS = 600


def _db() -> sqlite3.Connection:
    if not DB.exists():
        raise SystemExit(f"找不到 {DB}(请在项目根目录运行)")
    return sqlite3.connect(DB)


def baseline(db: sqlite3.Connection) -> dict:
    c = db.cursor()
    n_post = c.execute("select count(*) from published_posts").fetchone()[0]
    #: 真实跨度:首尾相差天数。用 distinct 天数会把空档日抹掉,产量虚高。
    span = c.execute(
        "select julianday(max(published_at)) - julianday(min(published_at)) + 1 "
        "from published_posts where published_at is not null").fetchone()[0] or 1
    n_warm = c.execute("select count(*) from warm_logs").fetchone()[0]
    n_proxy = c.execute("select count(*) from proxies where healthy=1").fetchone()[0]
    #: 付费座位 = 启用的网盘**类型数**(夸克 1 + 百度 1),不是账号条数 ——
    #: 池子里那些 blocked/禁用号不产生订阅费。
    n_pan = c.execute(
        "select count(distinct kind) from pan_accounts "
        "where enabled=1 and blocked=0").fetchone()[0]
    n_acc = c.execute(
        "select count(*) from accounts where state='healthy'").fetchone()[0]
    src_chars = c.execute(
        "select avg(length(snippet)) from source_posts").fetchone()[0] or 0
    body_chars = c.execute(
        "select avg(length(body)) from materials").fetchone()[0] or 0
    n_mat = c.execute("select count(*) from materials").fetchone()[0]
    return {
        "posted": n_post, "span_days": max(1.0, span),
        "warm": n_warm, "proxies": n_proxy, "pan_seats": n_pan,
        "accounts": n_acc, "src_chars": src_chars, "body_chars": body_chars,
        "materials": n_mat,
    }


def llm_per_post(b: dict, in_price: float, out_price: float,
                 calls: float = 1.4, waste: float = 1.2) -> dict:
    """单篇 LLM 成本。calls 含"干货现写/多版本分发"的额外调用;
    waste 是"相似度/高危词/撞题 → 丢稿重生成"的折损。"""
    tin = (FIXED_PROMPT_CHARS + b["src_chars"] + 20) / 1.5
    tout = (b["body_chars"] + 20) / 1.5
    one = (tin * in_price + tout * out_price) / 1_000_000
    return {"tin": tin, "tout": tout, "one_call": one,
            "per_post": one * calls * waste}


def _print_llm_only(b: dict, llm: dict, a) -> None:
    """只算 key 的钱。三个调用点是全部 LLM 消耗:
    改写(每篇 1 次)、干货现写(无源帖时 1 次,失败重试)、每日归因(1 次/天)。"""
    #: 干货:sys_p 约 200 字 + 用户词 "写";输出 JSON 标题 + 600~900 字正文
    dry_in, dry_out = 135, 470
    #: 归因:digest JSON 约 2000 字(代码上限 6000);输出 1~3 条建议约 200 字
    attr_in, attr_out = 1500, 130

    dry = (dry_in * a.in_price + dry_out * a.out_price) / 1_000_000
    attr = (attr_in * a.in_price + attr_out * a.out_price) / 1_000_000
    per_post = llm["per_post"]
    per_day = b["posted"] / b["span_days"]
    daily = per_post * per_day + attr

    print("=" * 66)
    print("LLM key 单项成本(不含代理/网盘/机器)")
    print("-" * 66)
    print(f"  单价:输入 {a.in_price} 元/百万,输出 {a.out_price} 元/百万"
          f"(deepseek-v4-flash 官方价)")
    print()
    print(f"  {'调用点':<10}{'输入':>9}{'输出':>9}{'每次':>11}  {'频率'}")
    print(f"  {'改写一篇':<10}{llm['tin']:>7.0f}tok{llm['tout']:>7.0f}tok"
          f"{llm['one_call'] * 100:>9.3f}分  每篇 1 次")
    print(f"  {'干货现写':<10}{dry_in:>8}tok{dry_out:>8}tok"
          f"{dry * 100:>9.3f}分  无源帖时 1 次")
    print(f"  {'每日归因':<10}{attr_in:>8}tok{attr_out:>8}tok"
          f"{attr * 100:>9.3f}分  每天 1 次")
    print()
    print(f"  一篇物料(含 1.4 次调用 ×1.2 丢稿折损) = {per_post * 100:.3f} 分"
          f" = {per_post:.5f} 元")
    print()
    print("按产量折算")
    print("-" * 66)
    print(f"  当前实际 {per_day:.2f} 篇/天"
          f"  → {daily:.4f} 元/天 = {daily * 30:.2f} 元/月")
    for name, pd in (("日发 5 篇", 5.0), ("日限打满 11 篇", 11.0)):
        d = per_post * pd + attr
        print(f"  {name:<10} → {d:.4f} 元/天 = {d * 30:.2f} 元/月"
              f"  ({pd * 30:.0f} 篇/月)")
    print()
    print(f"  ★ 20 元余额 ≈ {20 / per_post:.0f} 篇"
          f"(按 {per_post * 100:.2f} 分/篇,不含归因的零头)")
    print("  ★ 峰时价(工作日 09-12、14-18)若翻倍,上表成本 ×2 —— 仍不到 0.5 分。")
    print("=" * 66)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--proxy-price", type=float, default=20.0,
                    help="每条代理每月(元),默认 20 —— ★ 按实际采购价改")
    ap.add_argument("--pan-price", type=float, default=15.0,
                    help="每个网盘会员每月(元),默认 15(夸克年卡折算)")
    ap.add_argument("--machine", type=float, default=35.0,
                    help="机器常开电费+折旧每月(元),默认 35")
    ap.add_argument("--in-price", type=float, default=1.0,
                    help="LLM 输入 元/百万 token")
    ap.add_argument("--out-price", type=float, default=2.0,
                    help="LLM 输出 元/百万 token")
    ap.add_argument("--per-day", type=float, default=0.0,
                    help="按每天多少篇摊固定成本(0=用实际历史产量)")
    ap.add_argument("--traffic-per-post", type=float, default=0.0,
                    help="单篇代理流量费(元);代理包月不限流量就保持 0")
    ap.add_argument("--account-cost", type=float, default=0.0,
                    help="一个号的全成本(买号+养号期代理),用于号损分摊;0=不计")
    ap.add_argument("--account-life", type=float, default=150.0,
                    help="一个号一生大约发多少篇(默认 150,仅供号损分摊用)")
    ap.add_argument("--llm-only", action="store_true",
                    help="只算 LLM key 的钱(不含代理/网盘/机器)")
    a = ap.parse_args()

    db = _db()
    b = baseline(db)
    llm = llm_per_post(b, a.in_price, a.out_price)

    if a.llm_only:
        _print_llm_only(b, llm, a)
        return

    fixed = {
        "代理": b["proxies"] * a.proxy_price,
        "网盘会员": b["pan_seats"] * a.pan_price,
        "机器常开": a.machine,
    }
    fixed_total = sum(fixed.values())
    marginal = llm["per_post"] + a.traffic_per_post
    loss_per_post = (a.account_cost / a.account_life) if a.account_life > 0 else 0.0

    actual_per_day = b["posted"] / b["span_days"] if b["posted"] else 0
    scenarios = [
        ("实际产量", actual_per_day),
        ("日发 5 篇", 5.0),
        ("日限打满 11 篇", 11.0),   # 知乎 1 + 贴吧 5 + 微博 5
    ]
    if a.per_day > 0:
        scenarios = [("指定产量", a.per_day)] + scenarios

    print("=" * 66)
    print("数据基线")
    print("-" * 66)
    print(f"  已发帖 {b['posted']} 条 / 跨 {b['span_days']:.0f} 天"
          f"  → 实际 {actual_per_day:.2f} 条/天")
    print(f"  养号动作 {b['warm']} 次    素材 {b['materials']} 条"
          f"    在用账号 {b['accounts']} 个")
    print(f"  代理 {b['proxies']} 条   网盘付费类型 {b['pan_seats']} 个")
    print(f"  源帖正文均值 {b['src_chars']:.0f} 字  →  成稿均值 {b['body_chars']:.0f} 字")

    print()
    print("边际成本(每多一篇才增加的钱)")
    print("-" * 66)
    print(f"  LLM 输入 ≈{llm['tin']:.0f} tok × {a.in_price} 元/M"
          f"  = {llm['tin'] * a.in_price / 1e6 * 100:.3f} 分")
    print(f"  LLM 输出 ≈{llm['tout']:.0f} tok × {a.out_price} 元/M"
          f"  = {llm['tout'] * a.out_price / 1e6 * 100:.3f} 分")
    print(f"  单次改写 {llm['one_call'] * 100:.3f} 分"
          f" × 1.4 次调用 × 1.2 折损 = {llm['per_post'] * 100:.3f} 分")
    print(f"  代理流量 {a.traffic_per_post * 100:.2f} 分"
          f"(采集/发帖/巡检/养号;包月则 0)")
    print(f"  ── 边际合计 {marginal * 100:.2f} 分/篇 = {marginal:.4f} 元")

    print()
    print("固定支出(每月,与产量无关)")
    print("-" * 66)
    for k, v in fixed.items():
        print(f"  {k:<8}{v:>9.1f} 元")
    print(f"  {'合计':<8}{fixed_total:>9.1f} 元/月")

    print()
    print("完全成本(固定摊到每篇)")
    print("-" * 66)
    print(f"  {'产量口径':<14}{'篇/月':>7}{'固定/篇':>9}"
          f"{'边际/篇':>9}{'合计/篇':>9}")
    for name, per_day in scenarios:
        per_month = per_day * 30
        if per_month <= 0:
            continue
        share = fixed_total / per_month
        print(f"  {name:<14}{per_month:>7.0f}{share:>9.2f}"
              f"{marginal:>9.2f}{share + marginal:>9.2f}")

    print()
    if a.account_cost > 0:
        print(f"含号损:一个号 {a.account_cost:.0f} 元 / 发 {a.account_life:.0f} 篇"
              f" = {loss_per_post:.2f} 元/篇(上面表格未含)")
        print(f"  加上号损后,打满产量 ≈ {fixed_total / 330 + marginal + loss_per_post:.2f} 元/篇")
    else:
        print("号损未计入:补号要钱(买号/养号期代理/静默 72h 的时间),")
        print("  按 `--account-cost 10 --account-life 150` 传进来才算得进去。")
        print("  历史口径:一个号 ≈ 0.07~0.15 元/篇(号 10~20 元、发 150 篇)。")
    print("未计入:人工、素材版权风险、封号造成的断供损失。")
    print("=" * 66)


if __name__ == "__main__":
    main()
