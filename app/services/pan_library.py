# -*- coding: utf-8 -*-
"""★ 三盘互通资源库 —— "先盘库，再决定要不要转存"。

## 为什么要有这一层(2026-10-19,用户要求)
以前的链路是**无条件转存**:采集到一条别人的盘链就抄进自己盘、再建一条新链。
问题是转存**不可撤销**:占我的空间、把账号暴露给平台一次、而且抄回来的东西
可能我盘里早就有三份了。矩阵规模一上来,采集量远大于"新资源"增量,
这条链路会把自己盘塞满重复文件。

所以要先把**我盘里有什么**编成本地索引(`pan_files`),再把**我发过哪些链**
编成第二层索引(`pan_shares`)。判重发生在转存**之前**,依据是那条分享链接
**里面装了什么**(`list_share_files`,只读,不落盘)。

## 三层判定(顺序即优先级)
1. **我建过这条链** → 直接复用(`reused`),不转存、不建链。最省。
2. **我盘里有这份文件、但没有链** → 不转存,但**也不能假装能发**
   (`duplicate`)—— 因为已有文件 ≠ 已有分享链。建链接口未接,如实记账。
3. 都没有 → 走原来的转存 + 建链。

★ 第 2 条是这套设计最容易做错的地方:只查 `pan_files` 就跳过转存,
会得到"文件在、但发不出去"的死结,而界面显示一切正常。
`PanShare` 就是为了堵这个洞而存在的。

## 三盘"互通"的含义(别过度承诺)
- **索引层互通**:三个盘的文件进同一张表,用同一个 `resource_key` 对齐;
  "这份资源在夸克有、百度没有"是可以直接查的。
- **不互通的部分**:跨盘复制文件必须"下载再上传"(GB 级、极慢且耗流量),
  本项目**不做**这件事。缺口靠**重新采集别人的链**来补,而不是搬自己的文件。
"""
from __future__ import annotations

import hashlib
import re
from datetime import datetime

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.db.models import PanFile, PanShare
from config.settings import Settings, get_settings
from vendor._compat import get_logger

logger = get_logger(__name__)

#: 有独立客户端、能列目录/列分享内容的盘型(迅雷转存未接入,见 pan_bridge)
SYNC_KINDS = ("baidu", "quark")

#: 多号池给 `pan_files.path` 打的账号前缀,形如 `[pan8]/自动转存/...`
_TAG_PREFIX = re.compile(r"^\[[^\[\]]{1,32}\]")


def path_tag(stored: str) -> str:
    """取 `pan_files.path` 上的账号标签(`[pan8]/…` → `pan8`),没有则空串。

    ★ 建链必须用**持有这个文件的号**:多号池下文件散在各号,拿 A 号的
      cookie 去分享 B 号盘里的路径,`/share/pset` 回的是
      `errno=-3 文件已被删除或移动` —— 和"文件真没了"完全同形。实测踩过。
    """
    m = _TAG_PREFIX.match((stored or "").strip())
    return m.group(0)[1:-1] if m else ""


def real_path(stored: str) -> str:
    """把 `pan_files.path` 还原成**平台认的真实路径**。

    ★ 2026-11-25 实测的坑:`sync_pan(tag=...)`(2026-11-05 多号池)给路径加了
      `[pan8]/…` 前缀来绕开 `(kind,path)` 唯一约束;判重按 `(kind,name,size)`
      对齐,**不看路径**,所以前缀一直"无害" —— 直到有人拿它去建链。
      `/share/pset` 的 `path_list` 要的是平台真实路径,带前缀一律回
      `errno=-3 文件已被删除或移动,请刷新后重试`,和"资源真的不在了"
      **完全同形**。结果:`_reuse_by_title`(空间满时唯一还能产出链的路)
      在任何多号环境下都是死路,但日志只会说"建链失败",没人怀疑前缀。
    """
    return _TAG_PREFIX.sub("", (stored or "").strip()) or "/"


# ============================ 纯逻辑(可单测) ============================

def _truthy(v) -> bool:
    """盘 API 的 `isdir` / `dir` 有时是**字符串** `"0"`/`"1"`。

    ★ `bool("0")` 是 `True` —— 直接 `bool()` 会把**每个文件都当目录**,
      后果是静默的、灾难性的(2026-10-19 真机实测):
      `resource_key` 只算文件 ⇒ 空指纹;`already_have` 的文件列表为空 ⇒
      **判重永远 0 命中**,而日志一切正常、界面显示"已有 0 条"。
      40 条链全 0 命中,查了半天才发现是这一行。
    """
    if isinstance(v, str):
        return v.strip().lower() in ("1", "true", "yes")
    return bool(v)


def normalize(entries: list[dict]) -> list[dict]:
    """把两个客户端各自的字段名归一成同一个形状。

    ★ 为什么必须归一:百度用 `server_filename`/`isdir`,夸克用
      `file_name`/`dir`。不归一会导致"同一个名字在两个盘算不出同一个
      `resource_key`" —— 那"三盘互通"就只是个说法,查的时候对不上。
    ★ `isdir` 必须过 `_truthy`:它是字符串 `"0"`/`"1"`(见 `_truthy`)。
      也别写成 `e.get("isdir") or e.get("dir")` —— `"0"` 是 truthy,
      短路之后 `dir` 那个字段根本轮不到。
    """
    out: list[dict] = []
    for e in entries or []:
        name = str(e.get("server_filename") or e.get("file_name")
                   or e.get("name") or "").strip()
        if not name:
            continue
        try:
            size = int(e.get("size") or 0)
        except (TypeError, ValueError):
            size = 0
        flag = e.get("isdir")
        if flag is None:
            flag = e.get("dir")
        if flag is None:
            flag = e.get("is_dir")
        out.append({
            "name": name,
            "size": size,
            "is_dir": _truthy(flag),
            "md5": str(e.get("md5") or "").strip().lower(),
            "fs_id": str(e.get("fs_id") or e.get("fid") or ""),
            "path": str(e.get("path") or "").strip(),
        })
    return out


def resource_key(entries: list[dict], max_entries: int = 50) -> str:
    """资源指纹:文件名+大小排序后的稳定哈希。**与条目顺序无关**。

    ★ 只用**名字 + 大小**,不用 md5:① 百度只在部分条目给 md5,夸克常不给 ——
      拿不到的字段不能当锚点;② 同名同大小在实践中足够区分
      ("XX考研数学 3.2G" 不会重复两次)。
    ★ **必须"先排序再截断"**(2026-10-19 冒烟抓到):先取前 N 条再排序的话,
      同一份资源在不同人那里列目录顺序不同 → 算出不同指纹 ⇒
      "三盘互通"直接失效,而且表现为"永远判不重、每次都重转一份"。
    ★ 只算**文件**,不算目录:同一份资源常被多包一层目录,
      目录名算进去会让同一份资源算出两个指纹。
    ★★★ **一个文件都没有时必须返回空串**(2026-10-20 修,实测):
      分享顶层只有一个目录时(夸克常见形态),旧实现会算出
      `sha1("[]")` —— 对**每一条**这样的链都是**同一个**指纹。
      后果不是"判不重",而是**两条完全不同的资源互相判成同一份**:
      `find_share` 命中后直接 `reused`,把 A 资源的链发给 B 资源的帖,
      而日志显示"复用已有链"一切正常。空指纹比没有指纹更危险。
      ⇒ 空串的语义是"**判不了**",调用方一律不许拿它去查/去登记。
    """
    files = [e for e in entries if not e.get("is_dir")]
    if not files:
        return ""
    sig = sorted((e["name"], int(e["size"] or 0)) for e in files)
    if max_entries and len(sig) > max_entries:
        sig = sig[:max_entries]
    return hashlib.sha1(repr(sig).encode("utf-8")).hexdigest()[:32]


# ============================ 分享清单(只读) ============================

def _client(kind: str, st: Settings, db: Session | None = None):
    """取该盘型的客户端。**cookie 走账号池**(池里第一条可用的,或 `.env`)。

    ★ 2026-10-25(多号池):以前直接读 `st.pan_baidu_cookie` —— 池里加了号
      这里还认旧的,于是"控制台上明明挂着两个百度号,判重却说没配 cookie"。
      只读用途(读**别人的**分享/列本方目录)不挑账号,`primary_cookie` 就够;
      要"写"的地方(转存)才看剩余空间(`pan_accounts.candidates`)。
    """
    from app.services.pan_accounts import primary_cookie

    ck = (primary_cookie(kind, st, db) or "").strip()
    if kind == "baidu":
        from vendor.baidupan_transfer import BaiduPanClient

        return BaiduPanClient(ck) if ck else None
    if kind == "quark":
        from vendor.quark_transfer import QuarkTransfer

        return QuarkTransfer(ck) if ck else None
    return None


def share_manifest(kind: str, share_url: str, st: Settings | None = None,
                   password: str = "", *, depth: int = 3,
                   max_items: int = 2000, db: Session | None = None) -> dict:
    """读一条分享链接**里面有什么**,不转存。

    返回 `{"ok": bool, "entries": [...], "key": str, "reason": str}`。
    ★ 失败必须显式:拿不到清单时**不许**当成"空分享"往下走 ——
      那样会算出一个假的空指纹,把"未知"读成"我没有"(反过来也可能
      把"未知"读成"已重复")。调用方见到 ok=False 应当照旧转存。

    ★ **必须递归**(2026-10-19 实测):百度分享顶层经常只有一个目录
      (`2025考研英语`,`size=0`)。只读顶层时清单里一个文件名都没有 ⇒
      `resource_key` 是空指纹 ⇒ 判重**永远比不中**,而且不会报错。
      递归之后同一条链拿到 173 个文件 / 18.4GB —— 判重才有依据。

    ★ **空指纹必须报 ok=False**(2026-10-20 修):递归之后仍然一个文件都没有
      (真空分享 / 全是被屏蔽的条目)时,`key` 是空串。空串不是"指纹",
      是"判不了"—— 拿它去 `find_share` 会命中**任意一条**同样判不了的链
      (旧实现两条不同资源算出同一个 `sha1("[]")`,实测坐实),
      于是把 A 的链复用给 B。**宁可多转一次,不许错发一次。**
    """
    st = st or get_settings()
    c = _client(kind, st, db)
    if c is None:
        return {"ok": False, "entries": [], "key": "",
                "reason": f"没有可用的 {kind} cookie(网盘账号池和 .env 都空着)"}
    try:
        if kind == "baidu":
            from vendor.pan_urls import extract_pwd

            pwd = password or extract_pwd("", share_url)
            raw = (c.walk_share(share_url, pwd, depth=depth,
                                max_items=max_items)
                   if hasattr(c, "walk_share") else c.list_share_files(share_url, password=pwd))
        elif kind == "quark":
            raw = _walk_quark_share(c, share_url, password=password,
                                    depth=depth, max_items=max_items)
        else:
            raw = c.list_share_files(share_url)
    except Exception as exc:  # noqa: BLE001 - 解析失败不该让整轮挂掉
        return {"ok": False, "entries": [], "key": "",
                "reason": f"{type(exc).__name__}: {exc}"[:200]}
    entries = normalize(raw)
    key = resource_key(entries)
    if not key:
        return {"ok": False, "entries": entries, "key": "",
                "reason": "分享里取不到文件(顶层只有目录/真空分享)—— 判不了重"}
    return {"ok": True, "entries": entries, "key": key,
            "reason": "", "n_files": len([e for e in entries
                                          if not e["is_dir"]]),
            "total_size": sum(e["size"] for e in entries if not e["is_dir"])}


def _walk_quark_share(client, share_url: str, *, password: str = "",
                      depth: int = 3, max_items: int = 2000) -> list[dict]:
    """★ 本仓新增(2026-10-20):夸克分享的**递归展开** —— 与百度 `walk_share` 对齐。

    ## 为什么必须递归(与百度同一条实测)
    夸克 `list_share_files(share_url)` 这个公开门面**只读顶层**
    (`pdir_fid="0"`)。而夸克分享顶层经常就是一个目录 ⇒ 顶层一个文件名都没有
    ⇒ 指纹是空串 ⇒ 判重对夸克**永远比不中**(且不报错)。
    百度的解法是 vendor 里的 `walk_share`;夸克侧 vendor 没有等价门面。

    ## 为什么在 app 侧写、不进 vendor
    `vendor/` **禁改**(改动要走上游同步)。而 `_list_share_files` 本来就收
    `pdir_fid` 参数 —— 递归只是"用同一个方法换目录 id",**不是新协议**,
    所以没有"上游同步"可等。放在 app 侧并写明理由,同步时若上游补了公开的
    `walk_share`,这里换成调它即可(`pan_library.share_manifest` 已有
    `hasattr` 择优的写法)。

    ★ `password`(2026-10-24 夜审第 1 轮):`share_manifest` 一直收着
    `pan.src_pwd`(从帖子正文逐链取的码)却**没往下传** —— 带码夸克分享的
    stoken 必然 401,清单读不到 ⇒ 判重被静默跳过。与
    `link_audit.probe_share` 同口径:URL 里嵌的码优先,其次调用方传进来的。
    """
    share_id, url_pwd = client._parse_share(share_url)
    stoken = client._get_stoken(share_id, url_pwd or (password or ""))
    files: list[dict] = []
    queue: list[tuple[str, int]] = [("0", 0)]
    visited: set[str] = set()
    while queue and len(files) < max_items:
        fid, lv = queue.pop(0)
        if fid in visited:
            continue
        visited.add(fid)
        for it in client._list_share_files(share_id, stoken, pdir_fid=fid):
            if len(files) >= max_items:
                break
            if not _truthy(it.get("dir")):
                files.append(it)
                continue
            if lv + 1 < depth:
                queue.append((str(it.get("fid") or ""), lv + 1))
    return files[:max_items]


# ============================ 判重 ============================

def already_have(db: Session, kind: str, entries: list[dict]) -> dict:
    """我盘里有多少条已经在(按 名字+大小 对齐)。

    ★ 只比**文件**,不比目录:目录名在不同分享里包法不同,比它没有意义。
    ★ 返回 `ratio` 而不是布尔:一份资源常常"9 个文件有 8 个",
      卡死 100% 等于永远判不重;卡太低又会误判成"已有"而漏掉真资源。
      阈值交给调用方(配置项 `pan_dup_ratio`)。
    """
    files = [e for e in entries if not e["is_dir"]]
    if not files:
        return {"ratio": 0.0, "matched": 0, "total": 0, "matched_names": []}
    names = [e["name"] for e in files]
    rows = db.scalars(select(PanFile).where(PanFile.kind == kind,
                                            PanFile.name.in_(names))).all()
    mine = {(r.name, int(r.size or 0)) for r in rows}
    hit = [e["name"] for e in files if (e["name"], int(e["size"])) in mine]
    return {"ratio": len(hit) / len(files), "matched": len(hit),
            "total": len(files), "matched_names": hit[:10]}


def find_share(db: Session, kind: str, key: str) -> PanShare | None:
    return db.scalars(select(PanShare).where(
        PanShare.resource_key == key,
        PanShare.kind == kind)).first()


def find_share_anywhere(db: Session, key: str) -> list[PanShare]:
    """★ 跨盘复用:同一份资源我在夸克建过链,百度这条路就不用再建一次。

    这是"三盘互通"里**唯一真正可落地**的互通形式(不搬文件,只搬链接)。
    """
    return list(db.scalars(select(PanShare).where(
        PanShare.resource_key == key)).all())


def remember_share(db: Session, kind: str, key: str, share_url: str,
                   pwd: str, entries: list[dict]) -> PanShare | None:
    """登记我们自己建出来的链。已存在就更新 url/pwd/时间。

    ★ `key` 为空串时**不登记**(2026-10-20):空串是"判不了"不是指纹,
      登记它会造出一条 `resource_key=""` 的行,之后任意一条同样判不了的链
      都会在 `find_share` 命中它 ⇒ 拿错链去发(见 `resource_key` 的实测)。
      返回 None 让调用方知道"没登记"。
    """
    if not key:
        return None
    row = find_share(db, kind, key)
    files = [e for e in entries if not e["is_dir"]]
    if row is None:
        row = PanShare(resource_key=key, kind=kind)
        db.add(row)
    row.share_url = share_url[:512]
    row.pwd = (pwd or "")[:16]
    row.sample = (files[0]["name"] if files else "")[:255]
    row.n_files = len(files)
    row.total_size = sum(int(e["size"] or 0) for e in files)
    row.checked_at = datetime.now()
    db.commit()
    return row


# ★ `find_share_by_url()` 2026-10-22 删了:零引用,而且它想解决的"这条链里
#   本该装什么"已经有了**更可靠的答案** —— `link_audit.content_verdict`
#   直接探活比对两侧顶层名。`PanShare.sample` 记的是判重时递归拿到的第一个
#   文件名(常是子目录里的文件),拿它当锚点会把明明对得上的判成货不对版
#   (redian 第一版就栽在这:"对齐 0/15")。留一个"用 sample 当锚点"的入口,
#   就是在邀请别人踩回那个坑。


# ============================ 盘目录索引 ============================

def _walk_baidu(client, max_items: int, depth: int,
                priority: tuple[str, ...] = ()) -> list[dict]:
    """广度优先列目录树。返回 `seen` 列表,并在 `client` 上留 `_walk_failed`。

    ★ 2026-11-20:单个子目录列不动**不许拖垮整盘索引**。
      实证:盘里 `/自动转存/J-夹金拆-4K` 这一层列目录回 `errno=1`(文件不存在 ——
      多半是遍历间被人删了,或名字里的 `-` 被当成路径分隔),于是整个
      `_walk_baidu` 抛异常 ⇒ `sync_pan` 返回 ok=False ⇒ **3000 项的索引
      一个都不更新**,`bridge:sync_baidu` 连续报警 45 次,判重第 2 层失效。
      目录树里一个坏枝不该让整棵树作废 —— 跳过它,继续走其余分支。
      根目录列不动仍然抛(那才是"这个号根本没通")。

    ★ 2026-11-25:`priority`=**优先目录**,其子树排队时插到队首。
      为什么必须加:索引有 `max_items` 上限,纯广度优先会被"条目多但没用"的
      目录吃满 —— 实测百度 5.5TB 的盘,3000 条名额全被 `/来自：iPhone/2017~2019`
      的相册占掉,`/自动转存`(226 个资料目录)一条都没进索引。
      后果不是"索引旧",是**判重层彻底失效**:空间满 ⇒ 转存被配额门挡死,
      唯一还能产出链的路就是 `_reuse_by_title`(盘里已有 → `/share/pset` 直接建链),
      而它查的正是索引。索引里只有相册 ⇒ 永远匹配不到 ⇒ 全部掉进 quota_hold。
    """
    seen: list[dict] = []
    hot: list[tuple[str, int]] = []      # 优先目录的子树
    cold: list[tuple[str, int]] = [("/", 0)]
    visited: set[str] = set()
    failed: list[str] = []

    def _hot_path(p: str) -> bool:
        return any(p == d.rstrip("/") or p.startswith(d.rstrip("/") + "/")
                   for d in priority)

    while (hot or cold) and len(seen) < max_items:
        queue = hot if hot else cold
        path, lv = queue.pop(0)
        if path in visited:
            continue
        visited.add(path)
        try:
            items = client.list_dir(path)
        except Exception as exc:  # noqa: BLE001 - 单个目录失败要跳过
            if path == "/":
                raise
            failed.append(f"{path}: {type(exc).__name__} {str(exc)[:60]}")
            continue
        for it in items:
            if len(seen) >= max_items:
                break
            name = str(it.get("server_filename") or "")
            if not name:
                continue
            fpath = str(it.get("path") or (path.rstrip("/") + "/" + name))
            isdir = _truthy(it.get("isdir"))
            seen.append({"name": name, "size": int(it.get("size") or 0),
                         "is_dir": isdir, "md5": str(it.get("md5") or "").lower(),
                         "fs_id": str(it.get("fs_id") or ""), "path": fpath})
            if isdir and lv + 1 < depth:
                (hot if _hot_path(fpath) else cold).append((fpath, lv + 1))
    setattr(client, "_walk_failed", failed)
    return seen


def _walk_quark(client, max_items: int, depth: int,
                priority: tuple[str, ...] = ()) -> list[dict]:
    """同 `_walk_baidu`:单目录失败跳过,根目录失败才抛;`priority` 子树优先走。"""
    seen: list[dict] = []
    hot: list[tuple[str, str, int]] = []
    cold: list[tuple[str, str, int]] = [("0", "", 0)]   # (fid, path, level)
    visited: set[str] = set()
    failed: list[str] = []

    def _hot_path(p: str) -> bool:
        return any(p == d.rstrip("/") or p.startswith(d.rstrip("/") + "/")
                   for d in priority)

    while (hot or cold) and len(seen) < max_items:
        queue = hot if hot else cold
        fid, base, lv = queue.pop(0)
        if fid in visited:
            continue
        visited.add(fid)
        try:
            items = client.list_dir(fid)
        except Exception as exc:  # noqa: BLE001 - 单个目录失败要跳过
            if not base:      # 根目录
                raise
            failed.append(f"{base}: {type(exc).__name__} {str(exc)[:60]}")
            continue
        for it in items:
            if len(seen) >= max_items:
                break
            name = str(it.get("file_name") or "")
            if not name:
                continue
            fpath = f"{base}/{name}" if base else f"/{name}"
            isdir = _truthy(it.get("dir"))
            seen.append({"name": name, "size": int(it.get("size") or 0),
                         "is_dir": isdir, "md5": str(it.get("md5") or "").lower(),
                         "fs_id": str(it.get("fid") or ""), "path": fpath})
            if isdir and lv + 1 < depth:
                (hot if _hot_path(fpath) else cold).append(
                    (str(it.get("fid") or ""), fpath, lv + 1))
    setattr(client, "_walk_failed", failed)
    return seen


#: 索引**优先目录**(2026-11-25)。这些目录放的是"要发出去的内容",相册/私人
#: 目录不该抢占 `max_items` 名额。改这里等于改判重层能看见哪些资源 ——
#: 空间满的号上,它决定了还有没有链可发。
PRIORITY_DIRS: dict[str, tuple[str, ...]] = {
    "baidu": ("/自动转存", "/自动转存_", "/我的资源", "/redian百度转存"),
    "quark": ("/考研", "/资料", "/课程"),
}

#: 索引条目上限。★ 太小 = 资料目录进不来;太大 = 每轮遍历变慢。
#: 3000→9000 是 2026-11-25 实测调整:百度盘 5.5TB、`/自动转存` 就有 226 个
#: 顶层目录,3000 条连一个资料目录都覆盖不到。
DEFAULT_MAX_ITEMS = 9000


def sync_pan(db: Session, kind: str, st: Settings | None = None,
             max_items: int = DEFAULT_MAX_ITEMS, depth: int = 3,
             rebuild: bool = True, client=None, tag: str = "",
             priority: tuple[str, ...] | None = None) -> dict:
    """把我盘里的目录树索引到 `pan_files`。

    ★ `rebuild=True` 时先清掉该盘旧索引再写:文件被删/改名后,
      残留的旧行会让判重"以为我还有" —— 于是跳过转存,结果发出去一条
      指向已经不在的文件的链。宁可重建慢一点。
    ★ `tag`(2026-11-05,多号池):**转存按剩余空间分号**,同一盘型的文件
      散在 N 个账号里;只索引第一个号 = 其余号的存量对判重全瞎(实测:
      百度 3 个号,索引只见 primary 号的 37 个文件,另两个号的 215 份
      转存全部隐身)。传 `tag`(账号标签)后 path 前缀成 `[tag]/…`,
      绕开 (kind,path) 唯一约束 —— 判重按 (kind,name,size) 对齐,
      **不看 path**,前缀不影响任何匹配。多账号时第一个号 rebuild=True、
      其余 False(别把别人刚写的行删了)。
    """
    st = st or get_settings()
    if kind not in SYNC_KINDS:
        return {"ok": False, "kind": kind,
                "reason": f"{kind} 暂无客户端(转存/列目录未接入)"}
    c = client if client is not None else _client(kind, st, db)
    if c is None:
        return {"ok": False, "kind": kind,
                "reason": f"没有可用的 {kind} cookie(网盘账号池和 .env 都空着)"}
    prio = PRIORITY_DIRS.get(kind, ()) if priority is None else tuple(priority)
    try:
        if kind == "baidu":
            rows = _walk_baidu(c, max_items, depth, prio)
        else:
            rows = _walk_quark(c, max_items, depth, prio)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "kind": kind,
                "reason": f"{type(exc).__name__}: {exc}"[:200]}
    # ★ 部分目录列不动 ≠ 整盘失败(2026-11-20):索引不完整但能用,
    #   标 `partial` 让人看得出"这盘有坏枝",别当成"这盘完全没索引"。
    bad_dirs = list(getattr(c, "_walk_failed", []) or [])
    if rebuild:
        db.execute(delete(PanFile).where(PanFile.kind == kind))
    now = datetime.now()
    # ★ 按 (kind, path) 去重(2026-11-05 实测):夸克列目录会返回重复条目
    #   (同一文件在不同页/不同父目录下各报一次),pan_files 有 (kind,path)
    #   唯一约束 —— 不去重的话一次 INSERT 冲突把整个重建滚回去。
    seen: set[tuple[str, str]] = set()
    dup = 0
    for r in rows:
        real_path = r["path"][:512]
        store_path = (f"[{tag}]{real_path}" if tag else real_path)[:512]
        k = (kind, store_path)
        if k in seen:
            dup += 1
            continue
        seen.add(k)
        db.add(PanFile(kind=kind, path=store_path, name=r["name"][:255],
                       size=r["size"], is_dir=r["is_dir"], md5=r["md5"][:64],
                       fs_id=r["fs_id"][:64], synced_at=now))
    if dup:
        logger.info("sync_pan(%s%s):API 返回重复条目 %d 个,已按路径去重",
                    kind, f"[{tag}]" if tag else "", dup)
    db.commit()
    res = {"ok": True, "kind": kind, "indexed": len(rows),
           "dirs": sum(1 for r in rows if r["is_dir"]),
           "files": sum(1 for r in rows if not r["is_dir"]),
           "size": sum(r["size"] for r in rows if not r["is_dir"])}
    if bad_dirs:
        res["partial"] = True
        res["failed_dirs"] = len(bad_dirs)
        res["failed_sample"] = bad_dirs[:3]
        logger.warning("sync_pan(%s%s):%d 个目录列不动,已跳过 —— 索引不完整"
                       "(判重可能漏,链本身不受影响):%s",
                       kind, f"[{tag}]" if tag else "", len(bad_dirs),
                       bad_dirs[0][:80])
    return res


def sync_stale_pans(db: Session, st: Settings | None = None,
                    max_age_h: float = 2.0) -> list[dict]:
    """各盘索引**过期才重走**(2026-11-05):转存作业每轮前调它。

    ## 为什么必须有这一步(用户 11-05 点破的问题)
    `sync_pan` 建好后**从来没接进调度** —— 索引 10-19 手动跑过一次就再没更新,
    判重第 2 层("我盘里有这文件")对之后 17 天存进去的东西**全瞎**:
    队列里的链对着过期索引判重,判不出重复就往盘里又塞一份。

    ## 多账号(同日修)
    转存按剩余空间在 N 个账号间分号,文件散在各号 —— **每个启用的账号都要
    走一遍**,只走 primary 号时其余号的存量对判重全瞎(实测:百度索引只见
    37 个文件,另两号的 215 份转存隐身)。列表是只读操作,配额被锁的号
    照样要索引(它盘里的文件照样算"我盘里有")。cookie 相同的号只走一次。

    ## 节流
    走全盘目录树不便宜(夸克根目录就 3000+ 文件),同一盘 `max_age_h` 小时内
    不重走。判据:`pan_files.synced_at` 的最大值。

    返回每个账号的同步结果列表(供日志摘要),失败不抛 —— 索引旧一点
    只是判重弱一点,不该拖垮整轮转存。
    """
    # ★ 2026-12-02 修:以前只用 `db.query(PanAccount)` 挑号,**根本没读 `.env`**,
    #   却报「账号池没有启用账号,.env 兜底也没配」—— 文案撒谎,而且与
    #   `pan_health.capacity` / `pan_supply` 的 `pool()` 不是一把尺子:
    #   同一时刻「容量」显示有号(读的是 .env)、「盘库同步」说没号,
    #   控制台上两条检查互相打脸(用户实拍截图就是这一幕)。
    #   现在统一走 `pool()`:池在前、`.env` 兜后、按指纹去重,口径与其它模块同源。
    from app.services.pan_accounts import pool as pan_creds

    st = st or get_settings()
    out: list[dict] = []
    for kind in SYNC_KINDS:
        newest = db.scalar(select(func.max(PanFile.synced_at))
                           .where(PanFile.kind == kind))
        age_h = ((datetime.now() - newest).total_seconds() / 3600
                 if newest else 1e9)
        if age_h < max_age_h:
            out.append({"ok": None, "kind": kind,
                        "reason": f"索引仅 {age_h:.1f}h 新,跳过"})
            continue
        # 该盘型所有可用凭据(池里的启用号 + `.env` 兜底,已按指纹去重)
        # ★ 只读列表,配额锁不挡索引(盘里的文件照样算"我盘里有")
        targets: list[tuple[str, str]] = []   # (tag, cookie)
        for c in pan_creds(db, kind, st):
            ck = (c.cookie or "").strip()
            if not ck:
                continue
            # tag 沿用 `pan<id>`(路径前缀 `[pan2]/…` 已写进存量索引,别改形状);
            # `.env` 那条没有行 id,用 `.env` 当 tag,一眼能看出"这份不在池里"。
            tag = f"pan{c.account_id}" if c.account_id else ".env"
            if all(ck != t for _, t in targets):
                targets.append((tag, ck))
        if not targets:
            out.append({"ok": False, "kind": kind,
                        "reason": "账号池没有启用账号,`.env` 兜底也没配"})
            continue
        for i, (tag, ck) in enumerate(targets):
            try:
                if kind == "baidu":
                    from vendor.baidupan_transfer import BaiduPanClient
                    cl = BaiduPanClient(ck)
                else:
                    from vendor.quark_transfer import QuarkTransfer
                    cl = QuarkTransfer(ck)
            except Exception as exc:  # noqa: BLE001
                out.append({"ok": False, "kind": kind, "tag": tag,
                            "reason": f"客户端构建失败:{exc}"[:160]})
                continue
            r = sync_pan(db, kind, st, rebuild=(i == 0),
                         client=cl, tag=tag)
            r["tag"] = tag
            r["age_h_before"] = round(min(age_h, 9999), 1)
            out.append(r)
    return out


def overview(db: Session) -> dict:
    """资源库总览:各盘文件数/体积 + 跨盘重叠(同名同大小算同一份)。"""
    per: dict[str, dict] = {}
    for kind, n, sz in db.execute(
            select(PanFile.kind, func.count(), func.sum(PanFile.size))
            .where(PanFile.is_dir.is_(False)).group_by(PanFile.kind)).all():
        per[kind] = {"files": int(n or 0), "size": int(sz or 0)}
    # 跨盘重叠:按 (name,size) 出现在几个盘里
    rows = db.execute(
        select(PanFile.name, PanFile.size, func.count(func.distinct(PanFile.kind)))
        .where(PanFile.is_dir.is_(False))
        .group_by(PanFile.name, PanFile.size)).all()
    shared = [r for r in rows if int(r[2]) > 1]
    return {
        "per_kind": per,
        "total_files": sum(v["files"] for v in per.values()),
        "total_size": sum(v["size"] for v in per.values()),
        "shared_across_pans": len(shared),
        "shared_sample": [{"name": r[0], "size": int(r[1]), "pans": int(r[2])}
                          for r in shared[:10]],
        "shares": int(db.scalar(select(func.count()).select_from(PanShare)) or 0),
    }
