"""建**多图文**草稿（一条草稿里含多篇图文，multi-appmsg）。

## 为什么单独一个文件

`mp_draft.py` 里有 `tests/test_mp_draft.py` 的源码断言（不得出现
masssend / freepublish / sendall），本模块也不含它们。多图文只是「建草稿」
的一种形态，不涉及任何"发出去"的动作，与发表能力无关。

## 依据（不是猜的）

`logs/appmsg_edit_v2_gray_fe.js` @2961214 的 `getPostData` 是编辑器自己拼
保存表单的地方，它明确写着：

    var Ln={AppMsgId:..., count:cn.length, articlenum:cn.length, ...}
    $.each(cn, function(Gr, qr){ ... ii[Fi+Gr]=Si ... });   // 字段名 + 文章序号
    Ln.req=JSON.stringify({idx_infos:mn, appmsg_id:Ln.AppMsgId*1, ...});
    // 有文章的槽位 mn.push(完整对象); 空槽位 mn.push({save_old:1})

也就是说：
  * 顶层 `count` / `articlenum` = 篇数；
  * 每篇字段名 = `字段名 + 序号`（`title0/title1/...`、`content0/content1/...`）；
  * `req.idx_infos` 每篇一项，真实文章用完整对象。

单篇抓包模板见 `publishers/mp_create_fields.py`（127 字段，其中 109 个带
`0` 后缀 = 每篇字段，18 个是全局字段）。提交方式仍是 multipart，直接复用
`mp_draft._submit_form`，所以本模块只负责**把表单拼出来**。

## 边界

  * 1 篇 → 退化调 `mp_draft.create_draft_http` / `update_draft_http`
    （不让"单篇"走出两条不同的代码路径）；
  * 0 篇 → 参数错误；
  * 篇数上限由调用方（`mp_merge`）按 `PUBLISH_MERGE_MAX` 截断，本模块不静默截断
    —— 静默截断会让人以为全都合进去了。
"""
from __future__ import annotations

import json
import random
from dataclasses import dataclass, field

from publishers import mp_create_fields, mp_draft
from publishers.mp_draft import DraftResult
from publishers.mp_session import MPAccount

#: 模板里以 `0` 结尾的字段 = 每篇字段（`title0` → `title{i}`）
_SUFFIX = "0"
#: 每篇字段去掉序号后的名字（用于按篇填充）
_PER_ITEM_BASES = tuple(k[:-1] for k, _ in mp_create_fields.TEMPLATE
                        if k.endswith(_SUFFIX))
#: 第 0 篇的 idx_info 模板（编辑器保存时对有文章的槽位就发这一坨）
_IDX_INFO_TEMPLATE: dict = json.loads(mp_create_fields.DEFAULTS["req"])["idx_infos"][0]


@dataclass
class MultiItem:
    """多图文里的一篇。`content` 是正文 HTML（图片须已是微信 CDN 地址）。"""
    title: str
    content: str
    digest: str = ""
    author: str = ""
    cover_url: str = ""          # 微信 CDN 封面地址；空=不带封面
    source_appmsgid: str = ""    # 原单篇草稿 id（合并成功后要删掉）
    task_id: int = 0             # rewrite_tasks.id（卡密授权/追溯用）
    extra: dict = field(default_factory=dict)   # 预留：按篇覆盖模板字段

    def as_dict(self) -> dict:
        return {
            "title": self.title, "content": self.content, "digest": self.digest,
            "author": self.author, "cover_url": self.cover_url,
            "source_appmsgid": str(self.source_appmsgid or ""),
            "task_id": int(self.task_id or 0),
            "extra": dict(self.extra or {}),
        }


def _check_items(items: list[MultiItem]) -> str:
    """返回错误文案（空串 = 通过）。"""
    if not items:
        return "多图文至少要有一篇"
    for i, it in enumerate(items):
        if not (it.title or "").strip():
            return f"第 {i + 1} 篇标题为空"
        if not (it.content or "").strip():
            return f"第 {i + 1} 篇正文为空"
        if len(it.title) > 64:
            return f"第 {i + 1} 篇标题 {len(it.title)} 字 > 微信上限 64 字"
    return ""


def _item_repl(items: list[MultiItem]) -> dict[int, dict[str, str]]:
    """按篇生成要覆盖的字段：{篇序号: {字段基名: 值}}。"""
    out: dict[int, dict[str, str]] = {}
    for i, it in enumerate(items):
        vals = {
            "title": it.title,
            "content": it.content,
            "digest": it.digest,
            "author": it.author,
        }
        if it.cover_url:
            vals["cdn_url"] = it.cover_url
            vals["show_cover_pic"] = "1"
        for k, v in (it.extra or {}).items():
            if k in _PER_ITEM_BASES:
                vals[k] = str(v)
        out[i] = vals
    return out


def build_multi_form(acct: MPAccount, items: list[MultiItem],
                     appmsgid: str = "") -> list[tuple[str, str]]:
    """拼出多图文的 multipart 字段列表（顺序与编辑器一致）。

    `appmsgid` 为空 = 新建（`sub=create`）；有值 = 更新已有草稿（`sub=update`）。
    """
    per = _item_repl(items)
    n = len(items)
    repl = {
        "token": acct.token,
        "random": f"{random.random():.17f}",
        "fingerprint": mp_draft._fingerprint(acct),
        "AppMsgId": str(appmsgid or ""),
        "count": str(n),
        "articlenum": str(n),
        "req": json.dumps({
            # 真实文章槽位每篇一项，与编辑器一致（save_old=0 + 完整对象）
            "idx_infos": [dict(_IDX_INFO_TEMPLATE) for _ in range(n)],
            "appmsg_id": int(appmsgid or 0),
            "is_use_flag": 0,
            "template_version": "81108510",
        }, ensure_ascii=False, separators=(",", ":")),
    }

    out: list[tuple[str, str]] = []
    for k, v in mp_create_fields.TEMPLATE:
        if not k.endswith(_SUFFIX):
            out.append((k, repl.get(k, v)))
            continue
        base = k[:-1]
        for i in range(n):
            out.append((f"{base}{i}", (per.get(i) or {}).get(base, v)))
    return out


def create_multi_draft(acct: MPAccount, items: list[MultiItem],
                       timeout: int = 120) -> DraftResult:
    """新建一条多图文草稿。1 篇自动退化到单篇实现。"""
    bad = _check_items(items)
    if bad:
        return DraftResult(ok=False, step="参数", error=bad)
    if len(items) == 1:
        it = items[0]
        return mp_draft.create_draft_http(
            acct, it.title, it.content, digest=it.digest,
            author=it.author, cover_url=it.cover_url)
    form = build_multi_form(acct, items)
    return mp_draft._submit_form(acct, form, sub="create", timeout=timeout)


def update_multi_draft(acct: MPAccount, appmsgid: str, items: list[MultiItem],
                       timeout: int = 120) -> DraftResult:
    """更新已有的多图文草稿（篇数可变）。1 篇自动退化到单篇实现。"""
    if not str(appmsgid or "").strip():
        return DraftResult(ok=False, step="参数", error="appmsgid 不能为空")
    bad = _check_items(items)
    if bad:
        return DraftResult(ok=False, step="参数", error=bad)
    if len(items) == 1:
        it = items[0]
        return mp_draft.update_draft_http(
            acct, appmsgid, it.title, it.content, digest=it.digest,
            author=it.author, cover_url=it.cover_url)
    form = build_multi_form(acct, items, appmsgid=str(appmsgid))
    return mp_draft._submit_form(acct, form, sub="update", timeout=timeout)


def form_summary(form: list[tuple[str, str]], per_item_limit: int = 40
                 ) -> list[dict]:
    """给探测工具用的表单摘要（不打印正文全文）。"""
    import re

    out: list[dict] = []
    for k, v in form:
        if k == "content" or re.fullmatch(r"content\d+", k):
            out.append({"key": k, "len": len(v or ""),
                        "head": (v or "")[:per_item_limit]})
        elif k in ("req",):
            out.append({"key": k, "len": len(v or ""), "head": (v or "")[:300]})
        else:
            out.append({"key": k, "len": len(v or ""), "value": (v or "")[:120]})
    return out
