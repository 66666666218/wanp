"""导出发帖数据总表（多工作表 Excel）。

口径：
- 每帖指标取 post_metrics 最新一条采样（window row_number by ts,id）。
- views=0 对微博/知乎 = 平台不公开或历史未采，显示"不公开"；贴吧的 0 是真 0。
- 昵称按记忆里的真实称呼，不用 DB 里的 label。
"""
import sqlite3
from datetime import datetime
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "data" / "matrix.db"
OUT = ROOT / "data" / f"发帖数据表_{datetime.now().strftime('%Y%m%d')}.xlsx"

NICK = {3: "是非不良(微博)", 4: "飞鱼知州(贴吧)", 5: "小满上岸笔记(知乎)"}
PLAT_NAME = {"weibo": "微博", "tieba": "贴吧", "zhihu": "知乎"}
VIEW_NOTE = {
    "tieba": "真实浏览",
    "weibo": "真实浏览(data.reads)",
    "zhihu": "平台不公开浏览量",
}

HDR_FILL = PatternFill("solid", fgColor="1F4E78")
HDR_FONT = Font(bold=True, color="FFFFFF", size=11)
TITLE_FONT = Font(bold=True, size=14, color="1F4E78")
SUB_FONT = Font(bold=True, size=11, color="1F4E78")
OK_FILL = PatternFill("solid", fgColor="C6EFCE")
BAD_FILL = PatternFill("solid", fgColor="FFC7CE")
WARN_FILL = PatternFill("solid", fgColor="FFEB9C")
THIN = Side(style="thin", color="D0D0D0")
BORDER = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)


def style_header(ws, row, ncol):
    for c in range(1, ncol + 1):
        cell = ws.cell(row=row, column=c)
        cell.fill = HDR_FILL
        cell.font = HDR_FONT
        cell.alignment = Alignment(horizontal="center", vertical="center")
        cell.border = BORDER


def autosize(ws, widths):
    for i, w in enumerate(widths, 1):
        ws.column_dimensions[get_column_letter(i)].width = w


def main():
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row

    # 每帖最新指标
    rows = conn.execute("""
        WITH latest AS (
          SELECT pm.*, ROW_NUMBER() OVER (PARTITION BY pm.post_id ORDER BY pm.ts DESC, pm.id DESC) rn
          FROM post_metrics pm
        )
        SELECT p.id, p.platform, p.account_id, p.published_at, p.alive,
               p.death_reason, p.probe_state, p.url, p.tid,
               l.views, l.replies, l.likes, l.ts AS metric_ts
        FROM published_posts p
        LEFT JOIN latest l ON l.post_id = p.id AND l.rn = 1
        ORDER BY p.published_at DESC
    """).fetchall()
    posts = [dict(r) for r in rows]

    wb = Workbook()

    # ---------- Sheet1 总览 ----------
    ws = wb.active
    ws.title = "总览"
    ws["A1"] = "发帖数据总表"
    ws["A1"].font = TITLE_FONT
    ws["A2"] = f"生成时间：{datetime.now():%Y-%m-%d %H:%M}　数据截至：{max(p['published_at'] or '' for p in posts)[:19]}"
    ws["A2"].font = Font(italic=True, size=10, color="666666")

    total = len(posts)
    alive = sum(1 for p in posts if p["alive"])
    ws["A4"] = "总体数据"
    ws["A4"].font = SUB_FONT
    summary = [
        ("累计发帖", total),
        ("存活", alive),
        ("存活率", f"{alive / total * 100:.1f}%"),
        ("在运营账号", 3),
        ("浏览量口径", "贴吧/微博=真实值；知乎=平台不公开"),
    ]
    for i, (k, v) in enumerate(summary, 5):
        ws.cell(row=i, column=1, value=k).font = Font(bold=True)
        ws.cell(row=i, column=2, value=v)

    ws["A11"] = "按平台汇总"
    ws["A11"].font = SUB_FONT
    head = ["平台", "主号", "发帖数", "存活数", "存活率", "总浏览", "总回复", "总点赞", "单帖最高浏览", "浏览量说明"]
    for c, h in enumerate(head, 1):
        ws.cell(row=12, column=c, value=h)
    style_header(ws, 12, len(head))

    r = 13
    for plat in ("weibo", "zhihu", "tieba"):
        ps = [p for p in posts if p["platform"] == plat]
        n = len(ps)
        a = sum(1 for p in ps if p["alive"])
        views = sum(int(p["views"] or 0) for p in ps)
        reps = sum(int(p["replies"] or 0) for p in ps)
        likes = sum(int(p["likes"] or 0) for p in ps)
        vmax = max((int(p["views"] or 0) for p in ps), default=0)
        acc = next((p["account_id"] for p in ps if p["account_id"] in NICK), None)
        vals = [PLAT_NAME[plat], NICK.get(acc, "—" if acc is None else str(acc)), n, a,
                f"{a / n * 100:.0f}%" if n else "—",
                views if plat != "zhihu" else "不公开", reps, likes,
                vmax if plat != "zhihu" else "不公开", VIEW_NOTE[plat]]
        for c, v in enumerate(vals, 1):
            cell = ws.cell(row=r, column=c, value=v)
            cell.border = BORDER
            cell.alignment = Alignment(horizontal="center" if c in (3, 4, 5, 6, 7, 8, 9) else "left")
        for c in (6, 9):
            ws.cell(row=r, column=c).fill = WARN_FILL
        r += 1
    autosize(ws, [10, 20, 9, 9, 9, 11, 9, 9, 14, 24])
    ws.freeze_panes = "A12"

    # ---------- Sheet2 帖子明细 ----------
    ws2 = wb.create_sheet("帖子明细")
    head2 = ["#", "平台", "账号", "发布时间", "存活", "浏览量", "回复", "点赞", "链接", "备注"]
    for c, h in enumerate(head2, 1):
        ws2.cell(row=1, column=c, value=h)
    style_header(ws2, 1, len(head2))
    for i, p in enumerate(posts, 2):
        plat = p["platform"]
        views_raw = int(p["views"] or 0)
        if plat == "zhihu":
            views = "不公开"
        elif plat == "weibo" and views_raw == 0:
            views = "不公开/未采"
        else:
            views = views_raw
        note = ""
        if plat == "zhihu":
            note = "知乎不公开浏览量"
        elif views_raw == 0 and plat == "weibo":
            note = "该帖采样时无 reads"
        elif p["probe_state"]:
            note = f"探测:{p['probe_state']}"
        vals = [p["id"], PLAT_NAME.get(plat, plat), NICK.get(p["account_id"], str(p["account_id"])),
                (p["published_at"] or "")[:19],
                "存活" if p["alive"] else (p["death_reason"] or "已死"),
                views, int(p["replies"] or 0), int(p["likes"] or 0), p["url"], note]
        for c, v in enumerate(vals, 1):
            cell = ws2.cell(row=i, column=c, value=v)
            cell.border = BORDER
            if c == 5:
                cell.fill = OK_FILL if p["alive"] else BAD_FILL
            if c == 6 and isinstance(v, int) and v >= 100:
                cell.fill = WARN_FILL
        ws2.cell(row=i, column=9).hyperlink = p["url"]
        ws2.cell(row=i, column=9).font = Font(color="0563C1", underline="single")
    autosize(ws2, [6, 8, 20, 20, 12, 14, 8, 8, 52, 20])
    ws2.freeze_panes = "A2"
    ws2.auto_filter.ref = f"A1:J{len(posts) + 1}"

    # ---------- Sheet3 每日趋势 ----------
    ws3 = wb.create_sheet("每日趋势")
    head3 = ["日期", "微博", "知乎", "贴吧", "合计", "当天存活"]
    for c, h in enumerate(head3, 1):
        ws3.cell(row=1, column=c, value=h)
    style_header(ws3, 1, len(head3))
    by_day = {}
    for p in posts:
        d = (p["published_at"] or "")[:10]
        if not d:
            continue
        slot = by_day.setdefault(d, {"weibo": 0, "zhihu": 0, "tieba": 0, "alive": 0})
        slot[p["platform"]] = slot.get(p["platform"], 0) + 1
        slot["alive"] += 1 if p["alive"] else 0
    for i, d in enumerate(sorted(by_day), 2):
        s = by_day[d]
        vals = [d, s.get("weibo", 0), s.get("zhihu", 0), s.get("tieba", 0),
                sum(s.get(k, 0) for k in ("weibo", "zhihu", "tieba")), s["alive"]]
        for c, v in enumerate(vals, 1):
            ws3.cell(row=i, column=c, value=v).border = BORDER
    autosize(ws3, [14, 10, 10, 10, 10, 12])
    ws3.freeze_panes = "A2"

    # ---------- Sheet4 账号状态 ----------
    ws4 = wb.create_sheet("账号状态")
    head4 = ["ID", "平台", "账号", "状态", "发帖数", "首帖", "末帖", "说明"]
    for c, h in enumerate(head4, 1):
        ws4.cell(row=1, column=c, value=h)
    style_header(ws4, 1, len(head4))
    acc_rows = conn.execute("SELECT id, platform, label, state FROM accounts ORDER BY id").fetchall()
    for i, a in enumerate(acc_rows, 2):
        ps = [p for p in posts if p["account_id"] == a["id"]]
        first = min((p["published_at"] or "" for p in ps), default="")[:10]
        last = max((p["published_at"] or "" for p in ps), default="")[:10]
        desc = ""
        if a["id"] == 4:
            desc = "出口墙已解，路径恢复"
        elif a["id"] == 5:
            desc = "写侧正常；读侧 imfrozen 偶发，不加读请求"
        elif a["state"] == "banned":
            desc = "已弃用"
        vals = [a["id"], PLAT_NAME.get(a["platform"], a["platform"]),
                NICK.get(a["id"], a["label"]), a["state"], len(ps), first, last, desc]
        for c, v in enumerate(vals, 1):
            cell = ws4.cell(row=i, column=c, value=v)
            cell.border = BORDER
            if c == 4:
                cell.fill = OK_FILL if v == "healthy" else BAD_FILL
    autosize(ws4, [6, 8, 22, 12, 9, 12, 12, 40])
    ws4.freeze_panes = "A2"

    OUT.parent.mkdir(parents=True, exist_ok=True)
    wb.save(OUT)
    print(f"SAVED: {OUT}")
    print(f"posts={total} alive={alive} sheets={wb.sheetnames}")


if __name__ == "__main__":
    main()
