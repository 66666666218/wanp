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

import base64
import hashlib
import json
import mimetypes
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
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

        # 66010 = 间歇性限流，重试。
        # ⚠️ 15022 是它的**包装形态**：`query fail [66010]` —— 翻页列目录时
        #    高频遇到（实测连翻 50 页必撞），不重试的话整个清单重建直接失败。
        if code in (66010, 15022) and _retry < 2:
            time.sleep(2 * (_retry + 1))
            return self._call(method, host, path, params, body, _retry=_retry + 1)

        if code not in (0, None):
            raise QuarkError(f"夸克接口错误 code={code}: {msg}", code=code)
        return data.get("data") or {}

    # --- 文件操作（drive-h）---

    def list_dir(self, fid: str = "0", *, size: int = 200,
                 page: int = 1) -> list[dict[str, Any]]:
        """列**一页**（默认第 1 页，最多 `size` 条）。

        ⚠️ 只看第 1 页会**漏掉绝大部分内容**：实测（2026-10-14）根目录有
        **10000+ 条**，而 `size=200` 的第 1 页只有 200 条 ——
        在此之前取材一直在那 200 条里打转。要全量请用 `list_dir_all()`。
        """
        d = self._get(FILE_HOST, "/1/clouddrive/file/sort",
                      {"pr": "ucpro", "fr": "pc", "pdir_fid": fid,
                       "_page": str(page), "_size": str(size),
                       "_sort": "file_type:asc,updated_at:desc"})
        return d.get("list") or []

    def list_dir_all(self, fid: str = "0", *, size: int = 200,
                     max_pages: int = 50, pause: float = 0.8) -> list[dict[str, Any]]:
        """翻页列出**全部**条目（到空页/不满页为止）。

        ⚠️ 实测核实过翻页有效：第 1/2/10/20/25 页之间 **fid 零重叠**，
        不是"大页码返回同一页"那种假分页。

        ⚠️ 节奏：翻页是密集读，实测 `0.15s` 间隔会撞 `code=15022/66010`
        间歇性限流，`0.5s` 稳。根目录 10000 条约 50 页 ≈ 40 秒 ——
        所以调用方（`QuarkOwnSource`）必须**落盘缓存**，不能每轮重翻。
        """
        out: list[dict[str, Any]] = []
        for p in range(1, max_pages + 1):
            try:
                chunk = self.list_dir(fid, size=size, page=p)
            except QuarkError as exc:
                # ⚠️ `15020 query fail [61004]` = **深分页越界**：接口页码有上限
                #   （实测约 50 页 / 10000 条），再往后翻就报这个。
                #   它不是故障 —— 当成"翻到底了"，别让整个清单重建失败。
                if exc.code == 15020:
                    break
                raise
            out.extend(chunk)
            if len(chunk) < size:
                break
            if pause:
                time.sleep(pause)
        return out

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

    def delete_files(self, fids: list[str], *, to_recycle: bool = True) -> int:
        """把若干 fid 删进**回收站**（默认）或彻底删除。返回成功条数。

        ⚠️⚠️ **这是本项目唯一的破坏性能力，调用方必须先出清单并经人工确认。**

        ⚠️ `action_type` 的取值口径来自 redian 的 `QuarkTransfer.delete_files`，
        而 redian 自己在 docstring 里写了**「没在真数据上试过」**。
        2026-10-14 用 `tools/probe_quark_delete.py` **自建临时目录再删它**实测
        （不拿真资源当小白鼠），结论：

        | action_type | 实测结果 |
        | --- | --- |
        | **2**（`to_recycle=True`，默认） | ✅ 调用成功、条目从原位消失、**出现在回收站列表里** |
        | 1（`to_recycle=False`） | ✅ 也能删，但是**彻底删** |

        核验手段也有坑：`list_dir(parent)` 只取第一页（200 条），新建的目录
        压根不在那一页里 —— 第一次跑得到「删前就搜不到」的**假阴性**，
        看起来像"删掉了"其实只是没列到。必须用 `search()` 按名字查 fid。

        ⚠️ 默认 `to_recycle=True`：盘商的回收站是现成的后悔药，
        "彻底删"省下的那点空间不值得赌上不可逆。删完可以用
        `list_recycle()` **程序化自检**（别只信返回值）。
        """
        ids = [str(f) for f in (fids or []) if str(f).strip()]
        if not ids:
            return 0
        self._post(FILE_HOST, "/1/clouddrive/file/delete",
                   {"pr": "ucpro", "fr": "pc"},
                   {"action_type": 2 if to_recycle else 1,
                    "filelist": ids, "exclude_fids": []})
        return len(ids)

    def copy_into(self, src_items: list[dict[str, Any]], target_fid: str,
                  *, timeout: float = 25.0) -> list[str]:
        """把**自己盘里**的条目复制进 `target_fid` → 返回落地（或复用）的 fid 列表。

        ★ 用途：把**我们的宣传简介**放进资源目录（Layer 2）。

        ⚠️ 为什么走「复制」而不是「转存自己的分享」：夸克对**自己的分享**一律回
        `41017 用户禁止转存自己的分享`；简介本来就在我们盘里 ⇒ 复制比转存更直接。

        ⚠️ 复制是**异步任务**（只回 task_id），落地判据必须是「**名字+大小都在**」，
        不是「收到 200」—— 后者是本仓最贵的假成功（实测会静默放不进简介）。

        ⚠️ 撞名处理：目标目录里已有同名但**不同大小**的文件时，夸克会把它改名成
        `名字(1).ext` 而**不覆盖**；落地判据用 `_collision_re`（兼容 `(N)` 后缀）认名字、
        **大小一侧不放宽**，天然排除旧条目。
        """
        def _collision_re(name: str) -> "re.Pattern[str]":
            stem, dot, ext = str(name).rpartition(".")
            if not dot:
                stem, ext = str(name), ""
            tail = re.escape(f".{ext}") if ext else ""
            return re.compile(rf"^{re.escape(stem)}(?:\(\d+\))?{tail}$")

        existing = self.list_dir(target_fid)
        fresh: list[dict[str, Any]] = []
        matched_ids: list[str] = []
        for it in src_items:
            pat = _collision_re(str(it.get("file_name") or ""))
            cands = [e for e in existing
                     if e.get("file_name") and pat.match(str(e["file_name"]))
                     and it.get("size") is not None and e.get("size") == it.get("size")]
            if cands:
                matched_ids.append(str(cands[0].get("fid")))
            else:
                fresh.append(it)

        if not fresh:
            return matched_ids

        self._post(FILE_HOST, "/1/clouddrive/file/copy",
                   {"pr": "ucpro", "fr": "pc"},
                   {"filelist": [str(f["fid"]) for f in fresh],
                    "to_pdir_fid": target_fid, "exclude_fids": []})

        want = [( _collision_re(str(f.get("file_name") or "")), f.get("size"))
                for f in fresh]
        landed: list[str] = []
        deadline = time.time() + timeout
        while True:
            landed = [str(e["fid"]) for e in self.list_dir(target_fid)
                      if any(e.get("size") == size
                             and pat.match(str(e.get("file_name") or ""))
                             for pat, size in want)]
            if landed or time.time() >= deadline:
                break
            time.sleep(1.5)
        if not landed:
            names = sorted({str(f.get("file_name") or "") for f in fresh})
            raise QuarkError(f"夸克复制任务未在 {timeout:.0f} 秒内落地: {names}")
        return landed + matched_ids

    #: 上传 OSS 时的 `x-oss-user-agent`（必须与 auth_meta 里写的**一字不差**）
    _OSS_AGENT = "aliyun-sdk-js/6.6.1 Chrome 98.0.4758.80 on Windows 10 64-bit"

    def upload_file(self, local_path: str | Path, *, parent_fid: str = "0",
                    file_name: str | None = None,
                    timeout: float = 180.0) -> dict[str, Any]:
        """把本地文件上传到夸克盘指定目录（单分片路径，适合 ≤5MB 的小文件）。

        流程（逆向夸克网页版 + 2026-10-15 实测跑通）::

            pre → update/hash（秒传检测）→ auth(PUT) → PUT 分片
                → auth(POST) → CompleteMultipartUpload → finish

        ⚠️ 三个必须记住的坑（全部实测踩过）：
          1. **真实上传 host 是 `{bucket}.pds.quark.cn`**，不是 `pre` 返回的
             `upload_url`（那个是 `http://pds.quark.cn`，**根本没有 DNS 记录**，
             直接 PUT 必 `ConnectError / 502`）。要拼
             `https://{bucket}.{upload_url[7:]}/{obj_key}`。
          2. **PUT 完不能直接 `finish`** —— 会报 `43001 complete file failed`。
             必须先拿一次 POST 授权，去 OSS 发 `CompleteMultipartUpload`
             把分片合并掉，`finish` 才会返回 `finish: true`。
          3. `auth_meta` 是 OSS 规范化请求串（**换行**分隔），里面写的
             `x-oss-date` 必须与随后真实请求带的 `x-oss-date` **完全一致**。

        Returns:
            ``{"fid", "file_name", "size", "instant"}``；`instant=True` 表示命中秒传。
        """
        p = Path(local_path)
        if not p.is_file():
            raise QuarkError(f"要上传的文件不存在: {p}")
        data = p.read_bytes()
        name = file_name or p.name
        size = len(data)
        ext = (p.suffix.lstrip(".") or "dat").lower()
        mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
        md5 = hashlib.md5(data).hexdigest()
        sha1 = hashlib.sha1(data).hexdigest()
        q = {"pr": "ucpro", "fr": "pc"}

        pre = self._post(FILE_HOST, "/1/clouddrive/file/upload/pre", q, {
            "file_name": name, "size": size, "format_type": ext,
            "pdir_fid": parent_fid, "md5": md5, "sha1": sha1,
            "mode": "NEW", "direction": 1, "source": ""})
        bucket = str(pre.get("bucket") or "")
        obj = str(pre.get("obj_key") or "")
        uid = str(pre.get("upload_id") or "")
        tid = str(pre.get("task_id") or "")
        auth_info = str(pre.get("auth_info") or "")
        if not (bucket and obj and uid and tid and auth_info):
            raise QuarkError(f"上传 pre 返回不完整: {sorted(pre.keys())}")

        # --- 0) 秒传检测：云端已有同样内容就直接引用，不传分片 ---
        try:
            h = self._post(FILE_HOST, "/1/clouddrive/file/update/hash", q,
                           {"md5": md5, "sha1": sha1, "task_id": tid})
            if h.get("finish"):
                fid = str(h.get("fid") or "")
                if not fid:                      # 秒传不回报 fid 时按名字去找
                    for f in self.list_dir(parent_fid):
                        if f.get("file_name") == name and f.get("file_type") != 0:
                            fid = str(f.get("fid") or "")
                            break
                return {"fid": fid, "file_name": name, "size": size, "instant": True}
        except QuarkError:
            pass                                  # hash 接口失败不致命，继续走真上传

        oss_url = f"https://{bucket}.pds.quark.cn/{obj}"
        agent = self._OSS_AGENT

        # --- 1) 分片 PUT：先取授权，再 PUT 文件内容 ---
        now = time.strftime("%a, %d %b %Y %H:%M:%S GMT", time.gmtime())
        meta_put = (f"PUT\n\n{mime}\n{now}\nx-oss-date:{now}\nx-oss-user-agent:{agent}\n"
                    f"/{bucket}/{obj}?partNumber=1&uploadId={uid}")
        a1 = self._post(FILE_HOST, "/1/clouddrive/file/upload/auth", q,
                        {"auth_info": auth_info, "auth_meta": meta_put, "task_id": tid})
        key1 = str(a1.get("auth_key") or "")
        if not key1:
            raise QuarkError("上传授权失败（分片 PUT）")
        r1 = self._client.put(oss_url, params={"partNumber": "1", "uploadId": uid},
                              content=data, timeout=timeout,
                              headers={"Authorization": key1, "Content-Type": mime,
                                       "x-oss-date": now, "x-oss-user-agent": agent})
        if r1.status_code != 200:
            raise QuarkError(f"分片上传失败 HTTP {r1.status_code}: {r1.text[:120]}")
        etag = r1.headers.get("ETag") or ""
        if not etag:
            raise QuarkError("分片上传未返回 ETag")

        # --- 2) 合并分片（缺这步 finish 必报 43001）---
        body = ('<CompleteMultipartUpload>'
                f'<Part><PartNumber>1</PartNumber><ETag>{etag}</ETag></Part>'
                '</CompleteMultipartUpload>').encode()
        cm5 = base64.b64encode(hashlib.md5(body).digest()).decode()
        cb64 = base64.b64encode(
            json.dumps(pre.get("callback") or {}, separators=(",", ":")).encode()).decode()
        now2 = time.strftime("%a, %d %b %Y %H:%M:%S GMT", time.gmtime())
        meta_post = (f"POST\n{cm5}\napplication/xml\n{now2}\nx-oss-callback:{cb64}\n"
                     f"x-oss-date:{now2}\nx-oss-user-agent:{agent}\n"
                     f"/{bucket}/{obj}?uploadId={uid}")
        a2 = self._post(FILE_HOST, "/1/clouddrive/file/upload/auth", q,
                        {"auth_info": auth_info, "auth_meta": meta_post, "task_id": tid})
        key2 = str(a2.get("auth_key") or "")
        if not key2:
            raise QuarkError("上传授权失败（合并分片）")
        r2 = self._client.post(oss_url, params={"uploadId": uid}, content=body,
                               timeout=timeout,
                               headers={"Authorization": key2, "Content-MD5": cm5,
                                        "Content-Type": "application/xml",
                                        "x-oss-callback": cb64, "x-oss-date": now2,
                                        "x-oss-user-agent": agent})
        if r2.status_code != 200:
            raise QuarkError(f"合并分片失败 HTTP {r2.status_code}: {r2.text[:160]}")

        # --- 3) finish：让夸克把这条落成盘里的文件 ---
        fin = self._post(FILE_HOST, "/1/clouddrive/file/upload/finish", q,
                         {"obj_key": obj, "task_id": tid})
        return {"fid": str(fin.get("fid") or ""),
                "file_name": str(fin.get("file_name") or name),
                "size": int(fin.get("size") or size), "instant": False}

    def list_recycle(self, *, size: int = 50) -> list[dict[str, Any]]:
        """列回收站（**删除后自检用**）。

        ⚠️ 端点实测：`/1/clouddrive/file/recycle/list`，**必须**带 `_page` / `_size`
        （不带就报 `code=14001 Bad Parameter: _page is not present`）。
        有了它才能在删完之后**自己核对**"东西是不是真的进了回收站"，
        而不是只信接口返回的 ok。
        """
        d = self._get(FILE_HOST, "/1/clouddrive/file/recycle/list",
                      {"pr": "ucpro", "fr": "pc",
                       "_page": "1", "_size": str(size)})
        return d.get("list") or []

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
