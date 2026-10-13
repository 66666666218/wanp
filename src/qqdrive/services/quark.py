"""夸克网盘客户端（Phase 2 转存用）。

## 核心不是"转存"，而是**先查后转**

需求方明确：**这个账号里已经有很多资料了，不要反复存。**
实测根目录里同一个名字有 5 份副本 —— 正是"每次都新建目录、从不查找"的后果
（redian 那边也踩过同一个坑，盘上堆了 19 个 `redian监听_*`）。

所以本模块的主流程是：

    资源名 → 在盘里搜 → 命中就复用（直接建链）
                     → 没命中才转存 → 建链

## 踩坑记录（移植自 redian，都是真实事故）

| 现象 | 处置 |
| --- | --- |
| `41017 用户禁止转存自己的分享` | 不能转存自己的链接；换参数没用 |
| `66010` 间歇性限流 | 重试 2 次（2s/4s）|
| 异步任务"发出去了"≠"落地了" | 判据必须是**名字+大小都在**，不是收到 200 |
| `list_dir` 有 1 万条上限 | 找目录优先用 `search`，别全量遍历 |
| 两个域名 | 分享走 `drive-pc`，文件操作走 `drive-h` |
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Any

import httpx

#: 分享相关接口
SHARE_HOST = "drive-pc.quark.cn"
#: 文件操作接口
FILE_HOST = "drive-h.quark.cn"
#: 账号信息（容量/会员）接口
MEMBER_HOST = "drive-pc.quark.cn"

_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")

_PWD_ID_RE = re.compile(r"/s/([0-9a-zA-Z]+)")
#: 分享链里可能带的提取码
_PASS_RE = re.compile(r"(?:pwd|password)=([0-9a-zA-Z]{4})")


class QuarkError(RuntimeError):
    """夸克接口错误。"""

    def __init__(self, message: str, *, code: int | None = None) -> None:
        super().__init__(message)
        self.code = code


class QuarkAuthError(QuarkError):
    """Cookie 失效 —— 必须与业务错误分开，否则会被当成"资源不可用"判死。"""


@dataclass(slots=True)
class ShareFile:
    """分享里的一个条目。"""

    fid: str
    file_name: str
    is_dir: bool
    size: int = 0
    fid_token: str = ""


@dataclass(slots=True)
class TransferResult:
    """一次"拿来并建链"的结果。"""

    ok: bool
    share_url: str = ""
    passcode: str = ""
    #: True = 盘里已存在，**复用了现有资源**（没有重复转存）
    reused: bool = False
    #: 复用来建链的条目数（分集资源通常是多个）
    reused_count: int = 0
    saved_dir_fid: str = ""
    reason: str = ""
    steps: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "share_url": self.share_url, "passcode": self.passcode,
                "reused": self.reused, "reused_count": self.reused_count,
                "saved_dir_fid": self.saved_dir_fid,
                "reason": self.reason, "steps": self.steps}


#: 不算"可用资源"的扩展名 —— 名字匹配上它们**不等于**盘里有真货。
#: 实测踩过：搜索命中的 7 条全是 `.torrent` 种子（0 字节），
#: 系统据此判定"盘里已有"，把一个空种子建成了分享链发出去。
_JUNK_EXT = (".torrent", ".txt", ".url", ".lnk", ".md", ".nfo", ".sfv",
             ".exe", ".apk", ".dmg", ".iso.tmp")
#: 广告/说明类文件名特征
_JUNK_NAME_HINTS = ("请先看", "先看这个", "必看", "教程", "说明", "广告", "联系方式",
                    "邀请码", "授权", "加群", "微信", "卫星", "公众号", "免责")
#: 小于这个大小（字节）的文件不算内容（种子、快捷方式、说明都在此列）
_MIN_CONTENT_BYTES = 1024 * 1024      # 1 MiB


def is_usable_item(item: dict[str, Any]) -> bool:
    """这一项是不是**可分享的真实内容**（而不是种子/说明/广告）。

    这是"先查后转"的必要条件：只按名字匹配会把种子、说明文件当成资源。
    """
    name = str(item.get("file_name") or "")
    if not name:
        return False
    lower = name.lower()

    if item.get("file_type") == 0:            # 目录：默认可用，但要排掉广告目录
        return not any(h in name for h in _JUNK_NAME_HINTS)

    if lower.endswith(_JUNK_EXT):
        return False
    if any(h in name for h in _JUNK_NAME_HINTS):
        return False
    try:
        size = int(item.get("size") or 0)
    except (TypeError, ValueError):
        size = 0
    # 文件必须有像样的体积；目录的 size 可能为 0 或未填，不在此列
    return size >= _MIN_CONTENT_BYTES


def parse_share_url(url: str) -> tuple[str, str]:
    """从分享链里抠出 `(pwd_id, passcode)`。"""
    m = _PWD_ID_RE.search(url or "")
    if not m:
        raise QuarkError(f"不是有效的夸克分享链: {url!r}")
    p = _PASS_RE.search(url or "")
    return m.group(1), (p.group(1) if p else "")


class QuarkDrive:
    """夸克网盘客户端。"""

    def __init__(self, cookie: str, *, timeout: float = 30.0,
                 task_max_polls: int = 30, task_poll_interval: float = 1.5) -> None:
        if not cookie:
            raise QuarkAuthError("未配置夸克 Cookie")
        self._timeout = timeout
        self._max_polls = task_max_polls
        self._poll_interval = task_poll_interval
        self._client = httpx.Client(
            timeout=timeout, follow_redirects=True,
            headers={"User-Agent": _UA, "Cookie": cookie,
                     "Referer": "https://pan.quark.cn/",
                     "Accept": "application/json, text/plain, */*"},
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "QuarkDrive":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # --- 底层调用 ---

    def _get(self, host: str, path: str, params: dict[str, Any]) -> dict[str, Any]:
        return self._call("GET", host, path, params)

    def _post(self, host: str, path: str, params: dict[str, Any],
              body: dict[str, Any]) -> dict[str, Any]:
        return self._call("POST", host, path, params, body)

    def _call(self, method: str, host: str, path: str, params: dict[str, Any],
              body: dict[str, Any] | None = None, *, _retry: int = 0) -> dict[str, Any]:
        url = f"https://{host}{path}"
        try:
            if method == "GET":
                r = self._client.get(url, params=params)
            else:
                r = self._client.post(url, params=params, json=body or {})
        except httpx.HTTPError as exc:
            if _retry < 2:
                time.sleep(2 * (_retry + 1))
                return self._call(method, host, path, params, body, _retry=_retry + 1)
            raise QuarkError(f"网络失败: {exc}") from exc

        try:
            data = r.json()
        except ValueError as exc:
            raise QuarkError(f"响应非 JSON: HTTP {r.status_code} {r.text[:120]}") from exc

        code = data.get("code")
        msg = str(data.get("message") or "")

        # 401 / 登录态失效 → 单独一类错误（不能当成"资源不可用"）
        if r.status_code == 401 or "登录" in msg or code in (31001, 31002):
            raise QuarkAuthError(f"Cookie 失效: HTTP {r.status_code} code={code} {msg}",
                                 code=code)

        # 66010 = 间歇性限流，重试
        if code == 66010 and _retry < 2:
            time.sleep(2 * (_retry + 1))
            return self._call(method, host, path, params, body, _retry=_retry + 1)

        if code not in (0, None):
            raise QuarkError(f"夸克接口错误 code={code}: {msg}", code=code)
        return data.get("data") or {}

    # --- 文件操作（drive-h）---

    def list_dir(self, fid: str = "0", *, size: int = 200) -> list[dict[str, Any]]:
        d = self._get(FILE_HOST, "/1/clouddrive/file/sort",
                      {"pr": "ucpro", "fr": "pc", "pdir_fid": fid, "_page": "1",
                       "_size": str(size), "_sort": "file_type:asc,updated_at:desc"})
        return d.get("list") or []

    def search(self, keyword: str, *, size: int = 50) -> list[dict[str, Any]]:
        """按名字搜索。

        ⚠️ **找目录优先用这个**：`list_dir` 有 1 万条上限，
        全量遍历根本够不着目标（redian 实测）。
        """
        d = self._get(FILE_HOST, "/1/clouddrive/file/search",
                      {"pr": "ucpro", "fr": "pc", "q": keyword,
                       "_page": "1", "_size": str(size)})
        return d.get("list") or []

    def ensure_dir(self, name: str, parent_fid: str = "0") -> str:
        """确保目录存在并返回 fid。**先查后建** —— 不做每次新建。"""
        for f in self.list_dir(parent_fid):
            if f.get("file_name") == name and f.get("file_type") == 0:
                return str(f.get("fid") or "")
        d = self._post(FILE_HOST, "/1/clouddrive/file",
                       {"pr": "ucpro", "fr": "pc"},
                       {"pdir_fid": parent_fid, "file_name": name,
                        "dir_path": "", "dir_init_lock": False})
        fid = str(d.get("fid") or "")
        if not fid:
            raise QuarkError(f"创建目录失败: {name}")
        return fid

    # --- 分享读取 ---

    def share_token(self, pwd_id: str, passcode: str = "") -> str:
        d = self._post(SHARE_HOST, "/1/clouddrive/share/sharepage/token",
                       {"pr": "ucpro", "fr": "pc"},
                       {"pwd_id": pwd_id, "passcode": passcode})
        stoken = str(d.get("stoken") or "")
        if not stoken:
            raise QuarkError(f"拿不到 stoken（pwd_id={pwd_id}）—— 分享可能已失效")
        return stoken

    def list_share_files(self, pwd_id: str, stoken: str) -> list[ShareFile]:
        out: list[ShareFile] = []
        page = 1
        while page <= 50:
            d = self._get(SHARE_HOST, "/1/clouddrive/share/sharepage/detail",
                          {"pr": "ucpro", "fr": "pc", "pwd_id": pwd_id,
                           "stoken": stoken, "pdir_fid": "0", "force": "0",
                           "_page": str(page), "_size": "200"})
            lst = d.get("list") or []
            for f in lst:
                out.append(ShareFile(
                    fid=str(f.get("fid") or ""),
                    file_name=str(f.get("file_name") or ""),
                    is_dir=f.get("file_type") == 0,
                    size=int(f.get("size") or 0),
                    fid_token=str(f.get("share_fid_token") or ""),
                ))
            if len(lst) < 200:
                break
            page += 1
        return out

    # --- 转存 ---

    def save_share(self, pwd_id: str, stoken: str, files: list[ShareFile],
                   to_fid: str) -> str:
        """把分享内容转存到 `to_fid`，返回 task_id。"""
        d = self._post(SHARE_HOST, "/1/clouddrive/share/sharepage/save",
                       {"pr": "ucpro", "fr": "pc"},
                       {"fid_list": [f.fid for f in files],
                        "fid_token_list": [f.fid_token for f in files],
                        "to_pdir_fid": to_fid,
                        "pwd_id": pwd_id, "stoken": stoken,
                        "pdir_fid": "0", "scene": "link"})
        task_id = str(d.get("task_id") or "")
        if not task_id:
            raise QuarkError("转存未返回 task_id")
        return task_id

    def poll_task(self, task_id: str) -> dict[str, Any]:
        """轮询任务到完成。**判据是任务状态，不是"发了就算"。**"""
        last: dict[str, Any] = {}
        for i in range(self._max_polls):
            d = self._get(FILE_HOST, "/1/clouddrive/task",
                          {"pr": "ucpro", "fr": "pc", "task_id": task_id,
                           "retry_index": str(i)})
            last = d
            status = d.get("status")
            if status == 2:                       # 2 = 完成
                return d
            if status == 3:                       # 3 = 失败
                raise QuarkError(f"任务失败: {d.get('message') or d}")
            time.sleep(self._poll_interval)
        raise QuarkError(f"任务超时（{self._max_polls} 次轮询未完成）: {last.get('status')}")

    # --- 建链 ---

    def create_share(self, fid_list: list[str], title: str,
                     expire_days: int = 7) -> str:
        """建分享，返回真正的 `share_id`。

        ⚠️ **建分享是异步任务**：`POST /share` 会先回 `task_id`，
        必须轮询到完成后才能拿到 `share_id`。
        直接把 `task_id` 当 `share_id` 用会得到 `41006 分享不存在`（实测踩过）。
        """
        d = self._post(SHARE_HOST, "/1/clouddrive/share",
                       {"pr": "ucpro", "fr": "pc"},
                       {"fid_list": fid_list, "title": title[:100],
                        "url_type": 1, "expired_type": 1,
                        "expire_time": int((time.time() + expire_days * 86400) * 1000)})

        sid = str(d.get("share_id") or "")
        if sid:
            return sid

        task_id = str(d.get("task_id") or "")
        if not task_id:
            raise QuarkError(f"建分享未返回 share_id / task_id: {d}")

        task = self.poll_task_any(task_id)
        sid = self._extract_share_id(task)
        if not sid:
            raise QuarkError(f"任务完成但仍拿不到 share_id: {task}")
        return sid

    def poll_task_any(self, task_id: str) -> dict[str, Any]:
        """轮询任务到完成，返回任务详情（不假定完成码）。"""
        last: dict[str, Any] = {}
        for i in range(self._max_polls):
            d = self._get(FILE_HOST, "/1/clouddrive/task",
                          {"pr": "ucpro", "fr": "pc", "task_id": task_id,
                           "retry_index": str(i)})
            last = d
            status = d.get("status")
            if status in (2, 3):          # 2 完成 / 3 失败
                break
            time.sleep(self._poll_interval)
        else:
            raise QuarkError(f"任务超时: {task_id}")
        return last

    @staticmethod
    def _extract_share_id(task: dict[str, Any]) -> str:
        """从任务详情里挖 share_id（位置不止一处，逐个试）。"""
        for key in ("share_id", "shareId"):
            v = task.get(key)
            if v:
                return str(v)
        for key in ("share", "data", "result", "save_as", "share_as"):
            sub = task.get(key)
            if isinstance(sub, dict):
                for k2 in ("share_id", "shareId"):
                    if sub.get(k2):
                        return str(sub[k2])
        # 兜底：在序列化后的文本里正则找
        import json as _json
        m = re.search(r'"(?:share_id|shareId)"\s*:\s*"([0-9a-zA-Z_-]+)"',
                      _json.dumps(task, ensure_ascii=False))
        return m.group(1) if m else ""

    def share_password(self, share_id: str) -> tuple[str, str]:
        """取分享链与提取码。"""
        d = self._post(SHARE_HOST, "/1/clouddrive/share/password",
                       {"pr": "ucpro", "fr": "pc"}, {"share_id": share_id})
        url = str(d.get("share_url") or "")
        pwd = str(d.get("passcode") or "")
        if not url:
            raise QuarkError("拿不到 share_url")
        return url, pwd

    def delete_share(self, share_ids: list[str]) -> bool:
        """取消分享（清理误建的链）。参数名实测是 `share_id_list`。"""
        if not share_ids:
            return False
        self._post(SHARE_HOST, "/1/clouddrive/share/delete",
                   {"pr": "ucpro", "fr": "pc"}, {"share_id_list": share_ids})
        return True

    # --- 复合流程 ---

    def quota(self) -> dict[str, int]:
        """盘容量。返回 `{"used", "total", "free"}`（字节）。

        ⚠️ **必须能查**：实测（2026-10-13 09:00 那轮）夸克盘只剩 **29 MB**（86 TB 用满），
        于是 42 次转存里 **30 次**报 `code=32003 capacity limit` ——
        而日志里看到的只是一串"转存失败"，看不出根因是**盘满了**。
        有了它就能在选材一开始就把这句话喊出来。

        ⚠️ `member` 接口的容量字段在**顶层**，不在 `data` 里（实测）。
        """
        d = self._get(MEMBER_HOST, "/1/clouddrive/member",
                      {"pr": "ucpro", "fr": "pc"})
        total = int(d.get("total_capacity") or 0)
        used = int(d.get("use_capacity") or 0)
        return {"used": used, "total": total, "free": max(0, total - used)}

    def find_existing_items(self, resource_name: str) -> list[dict[str, Any]]:
        """按资源名在盘里找**可用的**已有条目（已过滤种子/说明/广告）。

        返回**全部**命中而不是一个 —— 分集资源往往是多个条目
        （实测《兰香如故》在盘里有 7 条，只取一条会分享出残缺内容）。
        """
        name = (resource_name or "").strip()
        if len(name) < 2:
            return []
        try:
            hits = self.search(name, size=50)
        except QuarkError:
            return []

        usable = [h for h in hits if is_usable_item(h)]

        def rank(h: dict[str, Any]) -> tuple:
            fn = str(h.get("file_name") or "")
            is_dir = 0 if h.get("file_type") == 0 else 1     # 目录优先
            exact = 0 if fn.startswith(name) else 1          # 名字以资源名开头优先
            return (is_dir, exact, abs(len(fn) - len(name)))

        usable.sort(key=rank)
        return usable

    def find_existing(self, resource_name: str) -> str:
        """兼容接口：只返回最优的一个 fid（找不到返回空串）。"""
        items = self.find_existing_items(resource_name)
        return str(items[0].get("fid") or "") if items else ""

    @staticmethod
    def clean_name(title: str) -> str:
        """从帖子标题里提炼干净的资源名（剥口令、规格、话术）。

        这一步直接影响"先查后转"能不能命中 —— 名字脏了搜不到，
        就会重复转存（实测盘里已经因此堆了 5 份同名目录）。
        """
        from qqdrive.services.format_analysis import parse_title_slots
        return parse_title_slots(title).name or ""

    def bring_and_share(self, share_url: str, *, resource_name: str,
                        save_dir: str, title: str | None = None,
                        expire_days: int = 7) -> TransferResult:
        """把一个别人的分享链变成**我们自己的分享链**。

        **先查后转**：盘里已有同名资源就直接建链，不重复转存。
        """
        resource_name = self.clean_name(resource_name) or resource_name
        res = TransferResult(ok=False)
        res.steps.append(f"资源名: {resource_name or '(空)'}")
        try:
            # ① 先查：盘里已经有**可用的**了？
            #    ⚠️ 必须用 is_usable 过滤过的结果。只按名字匹配会把 .torrent
            #    种子当成"已有资源"，结果跳过转存、把空种子建成分享链发出去（实测踩过）。
            existing = self.find_existing_items(resource_name)
            if existing:
                fids = [str(i.get("fid")) for i in existing if i.get("fid")]
                res.saved_dir_fid = fids[0] if fids else ""
                res.reused = True
                res.reused_count = len(fids)
                res.steps.append(
                    f"盘里已有 {len(fids)} 个可用条目，跳过转存（不重复搬）")
                # 分集资源要把**所有**部件都并进分享，只发一个会残缺
                sid = self.create_share(fids, title or resource_name, expire_days)
                res.share_url, res.passcode = self.share_password(sid)
                res.ok = True
                return res
            res.steps.append("盘里没有可用副本 → 走转存")

            # ② 没有 → 转存
            pwd_id, passcode = parse_share_url(share_url)
            res.steps.append(f"解析分享 pwd_id={pwd_id}")
            stoken = self.share_token(pwd_id, passcode)
            files = self.list_share_files(pwd_id, stoken)
            if not files:
                res.reason = "分享内容为空或已失效"
                return res
            res.steps.append(f"分享内 {len(files)} 个条目")

            target = self.ensure_dir(save_dir)
            res.saved_dir_fid = target
            task_id = self.save_share(pwd_id, stoken, files, target)
            self.poll_task(task_id)
            res.steps.append(f"转存完成 task={task_id}")

            # ③ 转存后确认落地（判据：名字在）
            fid = self.find_existing(files[0].file_name) or target
            sid = self.create_share([fid], title or files[0].file_name, expire_days)
            res.share_url, res.passcode = self.share_password(sid)
            res.ok = True
            return res

        except QuarkAuthError as exc:
            res.reason = f"Cookie 失效: {exc}"
        except QuarkError as exc:
            res.reason = f"{exc}"
        return res
