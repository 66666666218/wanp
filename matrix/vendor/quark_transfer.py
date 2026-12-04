"""夸克网盘转存 + 二次分享(移植自 xg.djxx.club providers/quark,async→sync 同构改写)。

协议要点(来自 QuarkPanDirectLine 项目,xg 生产验证):
- 分享域名: https://drive-pc.quark.cn   文件域名: https://drive-h.quark.cn
- 取分享 token: POST /1/clouddrive/share/sharepage/token  {pwd_id, passcode}
- 列分享详情:  GET  /1/clouddrive/share/sharepage/detail?pwd_id&stoken&pdir_fid&_page&_size
- 转存:        POST /1/clouddrive/share/sharepage/save (任务轮询 /1/clouddrive/task)
- 创建分享:    POST /1/clouddrive/share (任务轮询) + POST /1/clouddrive/share/password
- 凭证: 浏览器登录 pan.quark.cn 后复制的完整 Cookie
- 错误语义: 401=Cookie 失效;"capacity limit"=容量不足
"""
from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime
from collections.abc import Mapping
from typing import Any

import requests

from ._compat import get_logger

logger = get_logger(__name__)

QUARK_SHARE_API = "https://drive-pc.quark.cn"
QUARK_FILE_API = "https://drive-h.quark.cn"
SHARE_RE = re.compile(r"https?://pan\.quark\.cn/s/([0-9A-Za-z]+)")
SHARE_URL_RE = re.compile(r"https?://pan\.quark\.cn/s/[0-9A-Za-z]+")
PWD_RE = re.compile(r"(?:提取码|密码|passcode|pwd)[:：=\s]*([0-9A-Za-z]{4})", re.IGNORECASE)
QUARK_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) quark-cloud-drive/2.5.20 Chrome/100.0.4896.160 "
    "Electron/18.3.5.4-b478491100 Safari/537.36 Channel/pckk_other_ch"
)
COMMON_PARAMS = {"pr": "ucpro", "fr": "pc", "uc_param_str": "", "sys": "win32",
                 "ve": "2.5.56", "ut": "", "guid": ""}

# 确定性失败:重试**不会**变好,只会把每条死链拖成 6.6s(2s+4s 退避 × 2 轮)。
# 41008 要提取码 / 41012 分享已取消 / 41019 分享已过期 /
# 41030 我方账号转存被封 / 41031 分享者(建链的号)被封,链接对**匿名**也不可见。
_FATAL_CODES = {41008, 41012, 41019, 41030, 41031, 41035}


class QuarkError(Exception):
    """夸克转存/分享失败(message 带语义)。"""


class QuarkAuthError(QuarkError):
    """Cookie 失效(401),需重新复制。"""


def extract_quark_urls(text: str) -> list[str]:
    """从文本提取夸克分享链接(保序去重)。"""
    seen: set[str] = set()
    out = []
    for m in SHARE_URL_RE.finditer(text or ""):
        if m.group(0) not in seen:
            seen.add(m.group(0))
            out.append(m.group(0))
    return out


def _dir_recency_key(name: str, base: str, updated_at: Any) -> tuple:
    """目录的「新旧」排序键(**越大越新**)—— 按**名字里的 MMDD**,`updated_at` 只做次键。

    ⚠️⚠️ **不能只按 `updated_at`**(2026-10-08 实测踩到):
    `redian监听_0929` 的 `updated_at` 被改成了**当天**(只是被动过),于是按它排序
    `_0929` 会排到 `_1007` 前面 —— 而 `_0929` 是 **9 月 29 日**建立的家。
    一旦据此选"家",后续资源会被写进一个早已停用的旧目录,
    而查重**按目录**做 ⇒ 又一轮重复占用(正是 `_adopt_existing_dir` 要根治的那件事)。

    名字里的 `MMDD` 是**建立那天**写死的、不会被别处触碰,所以拿它当主键。
    ⚠️ 它没有年份:跨年时同一个月会撞车。但梯子(`name_MMDD`)只在同一年内累积,
    且真到了跨年,`updated_at` 作为次键仍能把它们分开 —— 记在这里,免得将来被当成 bug。
    """
    suffix = str(name or "")[len(base) + 1:] if str(name or "").startswith(f"{base}_") else ""
    mmdd = ""
    for part in suffix.split("_"):
        if part.isdigit() and len(part) == 4:
            mmdd = part
            break
    return (mmdd, int(updated_at or 0))


class QuarkTransfer:
    """夸克转存 + 二次分享最小客户端(同步)。"""

    def __init__(self, cookie: str, timeout: float = 30.0,
                 fid_store: str = "") -> None:
        self.cookie = str(cookie or "").strip()
        self.timeout = timeout
        self._dir_cache: dict[str, str] = {}  # path -> fid(一轮监听多次转存复用,免重复解析)
        self._used_store: set[str] = set()    # 本次从 fid_store 复用的路径(保存失败时自愈回重建)
        # 本地**主动作废**过的路径(墓碑)—— 合并写回时要把它们排除,
        # 否则刚被 invalidate 掉的 fid 会被磁盘上的旧值**又并回来**(见 `_persist_fids`)
        self._dropped: set[str] = set()
        self._fid_store_path = str(fid_store or "")
        self._persisted: dict[str, str] = {}
        if self._fid_store_path and os.path.isfile(self._fid_store_path):
            try:
                with open(self._fid_store_path, encoding="utf-8") as f:
                    self._persisted = {str(k): str(v) for k, v in (json.load(f) or {}).items()}
            except (OSError, ValueError):
                self._persisted = {}

    def _persist_fids(self) -> None:
        """把 path→fid 写回 fid_store。

        ⚠️⚠️ **必须先读回磁盘再合并,不能直接 dump 内存那份**(2026-10-08 修)。

        原来是把 `self._persisted`(构造时载入、之后只增不减的那一份)**整份覆盖写**。
        后果是一个典型的**丢更新**:盘上明明有一份正确的映射,某个进程只要在
        "别人写之后"落一次盘,就会用自己那份**旧快照**把它抹掉 ⇒ 下次 `_ensure_dir`
        缓存缺失 ⇒ 走梯度候选**新建一个 `redian监听_MMDD`**。

        代价是实打实的:实测该账号盘上有 **19 个 `redian监听_*` 目录**
        (0913/0915/0916/0918/0920/0926~0929/1001/1004/1007,约每 3 天一个),
        而查重是**按目录**做的(在目标目录里找同名同大小)——
        换了目录就等于**一个都找不到** ⇒ 同一个资源在新目录里**又存一份**。
        实例:`高性价比人生指南-HowToLiveBetter-现代-338页.pdf` 同时躺在
        `redian监听_0929` 与 `redian监听_1004` 里各一份。

        ⇒ 现在:读磁盘 → 合并(我们的值优先)→ 排除本地刚作废的路径 → 原子替换。
        """
        if not self._fid_store_path:
            return
        try:
            os.makedirs(os.path.dirname(self._fid_store_path) or ".", exist_ok=True)
            merged: dict[str, str] = {}
            try:
                if os.path.isfile(self._fid_store_path):
                    with open(self._fid_store_path, encoding="utf-8") as f:
                        merged = {str(k): str(v) for k, v in (json.load(f) or {}).items()}
            except (OSError, ValueError):
                merged = {}
            merged.update(self._persisted)
            for gone in self._dropped:      # ⚠️ 本地作废的**不许**被磁盘上的旧值并回来
                merged.pop(gone, None)
            self._persisted = merged
            tmp = self._fid_store_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(merged, f, ensure_ascii=False)
            os.replace(tmp, self._fid_store_path)
        except OSError:
            logger.warning("夸克 fid 缓存写入失败: %s", self._fid_store_path)

    def invalidate_dir(self, path: str) -> None:
        """清除目录缓存(目录被删/fid 失效时),下次 _ensure_dir 会重新创建。

        ⚠️ 同时记进 `_dropped`(墓碑):`_persist_fids` 会合并磁盘上的旧值,
        不排除的话**这个刚被作废的 fid 会被原样并回来**,作废等于没作。
        """
        path = path.strip("/") or "/来自监听"
        self._dir_cache.pop(path, None)
        self._used_store.discard(path)
        self._persisted.pop(path, None)
        self._dropped.add(path)
        self._persist_fids()

    # ---- HTTP ----
    def _headers(self) -> dict:
        if not self.cookie:
            raise QuarkAuthError("夸克网盘缺少 Cookie(浏览器登录 pan.quark.cn 后复制)")
        return {"User-Agent": QUARK_UA, "Accept": "application/json, text/plain, */*",
                "Cookie": self.cookie, "Origin": "https://pan.quark.cn",
                "Referer": "https://pan.quark.cn/", "Content-Type": "application/json"}

    @staticmethod
    def _params(params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        merged = dict(COMMON_PARAMS)
        if params:
            merged.update(params)
        return merged

    @staticmethod
    def _raise(data: Mapping[str, Any], fallback: str) -> None:
        code, status = data.get("code"), data.get("status")
        if status == 401 or code == 401:
            raise QuarkAuthError("夸克 Cookie 已失效或未登录,请重新复制 pan.quark.cn 的 Cookie")
        if code not in (None, 0, 200) or status not in (None, 0, 200):
            message = str(data.get("message") or data.get("msg") or data.get("error") or fallback)
            if "capacity limit" in message.lower():
                raise QuarkError("夸克网盘容量不足,请清理空间或更换账号")
            raise QuarkError(f"夸克接口失败: {message}")

    def _request(self, method: str, path: str, *, api: str = QUARK_SHARE_API,
                 params: Mapping[str, Any] | None = None,
                 json: Mapping[str, Any] | None = None, timeout: float | None = None) -> dict[str, Any]:
        # 66010(query fail)是间歇性限流,自动重试 2 次
        last_err = None
        for attempt in range(3):
            if attempt:
                time.sleep(2 * attempt)  # 2s / 4s
            try:
                resp = requests.request(method, api + path, params=self._params(params),
                                        json=json, timeout=timeout or self.timeout, headers=self._headers())
            except requests.RequestException as exc:
                # 连接/超时等瞬时网络故障纳入同一重试:耗尽后归一为 QuarkError 抛出。
                # 否则它会绕过 per-URL 的 except QuarkError 直接掀翻整轮监听(连带百度转存
                # 与共振推送全被跳过),与百度侧宽兜底不对称。只取类型名,比照 urllib3 防 URL 回显。
                last_err = QuarkError(f"夸克网络异常:{type(exc).__name__}")
                continue
            try:
                data = resp.json()
            except ValueError:
                last_err = QuarkError(f"夸克接口返回非 JSON: {resp.text[:300]}")
                continue
            code = data.get("code")
            if code in (None, 0, 200):
                return data
            msg = str(data.get("message") or data.get("msg") or resp.text[:200])
            if code == 401 or data.get("status") == 401:
                raise QuarkAuthError("夸克 Cookie 已失效,请重新复制 pan.quark.cn 的 Cookie")
            if "capacity limit" in msg.lower():
                raise QuarkError("夸克网盘容量不足,请清理空间或更换账号")
            if code in _FATAL_CODES:
                # ★ 确定性失败**不重试**(2026-11-24 实测):41031「分享者用户封禁」
                #   以前落到下面的 last_err 然后 2s+4s 重试两次 —— 每条死链白等
                #   **6.6s**,153 条自有链探活要跑 17 分钟,而且重试不会让它变好。
                #   41030/41031/41019/41012/41008 都是"这个对象/这个账号就是这样",
                #   与 66010(限流)、网络异常这类"等会儿再来"不是一类。
                raise QuarkError(f"夸克接口失败({code}): {msg}")
            # 66010 = 间歇性 query fail,重试
            last_err = QuarkError(f"夸克接口失败({code}): {msg}")
        raise last_err or QuarkError("夸克接口连续失败")

    # ---- 业务 ----
    def _parse_share(self, url: str):
        m = SHARE_RE.search(url or "")
        if not m:
            raise QuarkError(f"无法解析夸克分享链接:{url}")
        pm = PWD_RE.search(url)
        return m.group(1), (pm.group(1) if pm else "")

    def _get_stoken(self, share_id: str, password: str) -> str:
        data = self._request("POST", "/1/clouddrive/share/sharepage/token",
                             json={"pwd_id": share_id, "passcode": password})
        stoken = data.get("data", {}).get("stoken")
        if not stoken:
            raise QuarkError("夸克分享 token 获取失败,链接可能失效或提取码错误")
        return str(stoken)

    def _list_share_files(self, share_id: str, stoken: str,
                          pdir_fid: str = "0") -> list[dict]:
        items: list[dict] = []
        for page in range(1, 51):
            data = self._request("GET", "/1/clouddrive/share/sharepage/detail",
                                 params={"pwd_id": share_id, "stoken": stoken,
                                         "pdir_fid": pdir_fid,
                                         "force": "0", "_page": page, "_size": 200})
            page_items = list(data.get("data", {}).get("list", []) or [])
            items.extend(x for x in page_items if x.get("fid"))
            if len(page_items) < 200:
                break
        return items

    def _list_dir(self, fid: str = "0") -> list[dict]:
        entries = []
        for page in range(1, 51):
            data = self._request("GET", "/1/clouddrive/file/sort", api=QUARK_FILE_API,
                                 params={"pdir_fid": fid, "_page": page, "_size": 200,
                                         "_sort": "file_name:asc"})
            items = list(data.get("data", {}).get("list", []) or [])
            entries.extend(x for x in items if x.get("fid"))
            if len(items) < 200:
                break
        return entries

    def list_dir(self, fid: str = "0") -> list[dict]:
        """列目录的**公开门面**(2026-10-06)。夸克口令那条链要"在 App 把文件存进我盘后把它找出来",
        而原方法叫 `_list_dir`(私有)—— 跨模块调私有方法等于把两边实现焊死。"""
        return self._list_dir(fid)

    def search_files(self, keyword: str, size: int = 20) -> list[dict]:
        """按名字搜我盘里的文件(`/1/clouddrive/file/search`)。

        ⚠️ **为什么必须用它、而不是 `list_dir`**(2026-10-06 实测):找「来自：分享」这种目录时,
        `list_dir` 返回的**正好是 10000 项** —— 也就是 50 页 × 200 的**硬上限**,
        而该目录**排在第 1 万条之外**,全量遍历**根本够不着**(我当时据此误判成"文件没保存成功")。
        搜索接口**一次就命中**。
        """
        data = self._request("GET", "/1/clouddrive/file/search", api=QUARK_FILE_API,
                             params={"q": keyword, "_page": 1, "_size": size})
        return list((data.get("data") or {}).get("list") or [])

    def list_recent(self, fid: str = "0", size: int = 30) -> list[dict]:
        """按**更新时间倒序**取一页 —— 回答"**刚存进来的文件在哪**"(2026-10-06)。

        ⚠️ 别用 `list_dir`(它按文件名分页遍历**整个目录**):在大盘上(实测该账号上万文件)
        既慢、又**可能翻不到目标**(`_list_dir` 最多 50 页 × 200 = 1 万条就停),
        而"刚保存的"**一定在最新一页**。
        """
        data = self._request("GET", "/1/clouddrive/file/sort", api=QUARK_FILE_API,
                             params={"pdir_fid": fid, "_page": 1, "_size": size,
                                     "_sort": "updated_at:desc"})
        return list((data.get("data") or {}).get("list") or [])

    def share_fids(self, fid_list: list, title: str = "监听转存",
                   password: str = "", expire_days: int = 0) -> dict:
        """给**已经在盘里**的文件建我方分享链 → `{"share_url","password","share_id"}`。

        ⚠️ **为什么抽出来**(2026-10-06):这段原来**内联在 `transfer_and_share` 里**,
        于是"文件已经在盘里、只想建条链"的场景(夸克口令链正是这种)没法复用,
        只能把 `/1/clouddrive/share` 那套协议**再抄一遍** —— 同一协议两处实现,迟早飘。
        现在 `transfer_and_share` 也改成调它。
        """
        ids = [str(x) for x in (fid_list or []) if x]
        if not ids:
            raise QuarkError("无可分享文件(fid_list 为空)")
        expired_type = 1 if expire_days <= 0 else 2
        share_payload: dict[str, Any] = {"fid_list": ids, "title": (title or "监听转存")[:100],
                                         "url_type": 1, "expired_type": expired_type}
        if expire_days > 0:
            share_payload["expire_time"] = expire_days * 86400
        if password:
            share_payload["passcode"] = password
        share_resp = self._request("POST", "/1/clouddrive/share", json=share_payload)
        share_id = self._find_share_id(share_resp)
        if not share_id:
            tid = str(self._find_first(share_resp, {"task_id", "taskId"}) or "") \
                if isinstance(share_resp, Mapping) else ""
            if not tid:
                raise QuarkError(f"夸克创建分享失败,未返回 share_id/task_id: {str(share_resp)[:200]}")
            share_id = self._find_share_id(self._wait_share_task(tid))
            if not share_id:
                raise QuarkError("夸克创建分享完成但未返回 share_id")
        pwd_resp = self._request("POST", "/1/clouddrive/share/password",
                                 json={"share_id": share_id})
        sd = pwd_resp.get("data", {}) or {}
        um = SHARE_URL_RE.search(str(sd.get("share_url") or "")) if sd.get("share_url") else None
        return {"share_url": um.group(0) if um else f"https://pan.quark.cn/s/{share_id}",
                "password": str(sd.get("passcode") or password or ""), "share_id": share_id}

    def _mk_dir(self, parent_fid: str, name: str) -> str:
        """创建目录;成功返回 fid,撞名/幽灵占用(23008)抛 QuarkError。"""
        created = self._request("POST", "/1/clouddrive/file", api=QUARK_FILE_API,
                                json={"pdir_fid": parent_fid, "file_name": name,
                                      "dir_path": "", "dir_init_lock": False})
        fid = created.get("data", {}).get("fid")
        if not fid:
            raise QuarkError(f"夸克创建目录未返回 fid: {name}")
        return str(fid)

    def set_dir_fid(self, path: str, fid: str) -> None:
        """预设目录 fid(跳过解析,大盘必备)。调用方通过 API/配置获取 fid 后注入。"""
        path = path.strip("/") or "/"
        parts = [x.strip() for x in path.split("/") if x.strip()]
        walked = ""
        for part in parts:
            walked += "/" + part
        self._dir_cache[walked.rstrip("/")] = fid

    def _ensure_dir(self, path: str) -> str:
        """确保目录存在并返回末级 fid。

        大盘实测:根目录 10000+ 文件时**按名分页遍历**一次要几十个慢请求
        (一次补偿转存拖到半小时),故**不做分页重扫** —— 存在性判定走
        「搜索接口一次命中」(`_adopt_existing_dir`)或「创建接口的成功/23008」,
        后者撞名时沿 "原名→_MMDD→_MMDD_2→_MMDD_3" 候选梯继续建。
        ⚠️ **但"新建"必须是最后手段**(2026-10-08 订正):旧 docstring 把
        "完全不做重扫"当特性,连**查找**都不做,于是缓存一丢就新建一个 `_MMDD` 目录、
        而查重按目录做 ⇒ 同一资源重复占用(实测 19 个 `redian监听_*`),
        详见 `_adopt_existing_dir`。23008 还包含"幽灵占用"(目录实际不存在却报同名,
        旧转存任务残留,线上案例 "redian监听")—— 搜索会先证伪它,证伪不了才建新名。
        解析出的 fid 持久化到 fid_store,下轮直接复用,避免幽灵场景每轮新堆目录;
        fid 失效(目录被删)时保存会报错,调用方经 invalidate_dir() 清除后自动重建。
        """
        path = path.strip("/") or "/来自监听"
        if path in self._dir_cache:
            return self._dir_cache[path]
        cached = self._persisted.get(path, "")
        if cached:
            self._dir_cache[path] = cached
            self._used_store.add(path)
            return cached
        parts = [x.strip() for x in path.split("/") if x.strip()]
        parent = "0"
        walked = ""
        for part in parts:
            walked += "/" + part
            if walked in self._dir_cache:
                parent = self._dir_cache[walked]
                continue
            parent = self._dir_cache[walked] = self._create_with_fallback(parent, part)
        self._dir_cache[path] = parent
        self._persisted[path] = parent
        self._persist_fids()
        return parent

    def _adopt_existing_dir(self, parent_fid: str, name: str) -> str:
        """按名字找回**已经在用**的那个目录,而不是新建一个。找不到返回 `""`。

        ★★ 这是 2026-10-08 那次「夸克反复保存同一个资源、白占空间」的**正解**。

        ## 病根
        `_ensure_dir` 原来**只创建、从不查找**(它的 docstring 就把"完全不做重扫"当成
        特性写的,理由是"大盘上按名分页重扫要几十个慢请求")。于是缓存一旦缺失:
        `redian监听` 撞 `23008` → 梯度候选 —— **新建 `redian监听_MMDD`** → 新目录是空的。

        而**查重是按目标目录做的**(在 `target_fid` 里找同名同大小),所以"家"一换,
        之前的资源一个都认不出来 ⇒ **每个资源又存一份**。实测代价:
        盘上 **19 个 `redian监听_*`**(约每 3 天新增一个),同一个
        `高性价比人生指南-HowToLiveBetter-现代-338页.pdf` 在 `_0929` 和 `_1004` 里各一份。

        ## 为什么"查找"这次是便宜的
        用**搜索接口**(`/1/clouddrive/file/search`),一次请求就有结果 ——
        这正是本文件 `search_files` 的 docstring 记的那件事:
        `list_dir` 在大盘上要分页扫、还可能翻不到,而**搜索一次就命中**。
        ⇒ 只挂在"缓存缺失"这条冷路径上(热路径仍然零额外请求)。

        ## 为什么取"最近更新的那个"、不取同名那个
        真实情况是同名目录与一堆 `_MMDD` 兄弟**并存**(实测 `redian监听` 本身只剩 4 项、
        停在 09-13,而最近在用的是 `redian监听_1007`)。"家"的定义是
        **最近在往里写东西的那个**,所以按 `updated_at` 倒序取第一个。
        取同名那个会把后续资源全搬进一个早已不用的旧目录 —— 那等于**主动制造**下一次重复。
        """
        if not name:
            return ""
        try:
            hits = self.search_files(name, size=50)
        except Exception as exc:  # noqa: BLE001 - 搜不到就当不存在,退回"新建"(与旧行为一致)
            logger.warning("夸克按名找回目录失败(%s),将按旧逻辑新建:%s",
                           name, str(exc)[:100])
            return ""
        cands = [h for h in hits
                 if h.get("dir")
                 and str(h.get("pdir_fid") or "") == str(parent_fid)
                 and (str(h.get("file_name") or "") == name
                      or str(h.get("file_name") or "").startswith(f"{name}_"))]
        if not cands:
            return ""
        cands.sort(key=lambda h: _dir_recency_key(str(h.get("file_name") or ""), name,
                                                  h.get("updated_at")), reverse=True)
        best = cands[0]
        # ★ 节流(2026-11-04):同一原因一轮报 10 遍把真告警淹死,30 分钟一条
        import logging

        from vendor._compat import throttled_log

        throttled_log(
            logger, logging.WARNING, f"quark-adopt-cache:{name}",
            "夸克目录「%s」:缓存里没有,但盘上已有 %d 个同名/带日期兄弟 —— "
            "**沿用最近在用的「%s」,不新建**(先前每丢一次缓存就新建一个 `_MMDD`,"
            "而查重按目录做 ⇒ 同一资源在新目录里又存一份,这就是空间被重复占用的根因)",
            name, len(cands), best.get("file_name"))
        return str(best["fid"])

    def _create_with_fallback(self, parent_fid: str, name: str) -> str:
        """先**找回已有目录**;确实没有才逐个候选名创建(全部撞名才抛错)。"""
        adopted = self._adopt_existing_dir(parent_fid, name)
        if adopted:
            return adopted
        last = ""
        for cand in (name, f"{name}_{datetime.now():%m%d}",
                     f"{name}_{datetime.now():%m%d}_2", f"{name}_{datetime.now():%m%d}_3"):
            try:
                return self._mk_dir(parent_fid, cand)
            except QuarkAuthError:
                raise  # Cookie 失效不是撞名:直接上抛让调用方告警重登,别再空转候选名
            except QuarkError as exc:
                last = str(exc)
        raise QuarkError(f"夸克目录创建失败(含后缀候选均撞名): {name}; 最后错误: {last}")

    def _wait_task_fids(self, task_id: str) -> list[str]:
        if not task_id:
            return []
        for retry_index in range(10):
            if retry_index:
                time.sleep(0.5)
            resp = self._request("GET", "/1/clouddrive/task",
                                 params={"task_id": task_id, "retry_index": retry_index})
            data = resp.get("data", {})
            fids = (data.get("save_as", {}) or {}).get("save_as_top_fids", []) or []
            if fids:
                return [str(f) for f in fids]
            status = data.get("status") or data.get("task_status")
            if status in (-1, 3, 4, "fail", "failed", "error"):
                raise QuarkError(f"夸克保存任务失败: {resp.get('message') or str(resp)[:200]}")
        logger.warning("夸克保存任务未返回文件ID task_id=%s", task_id)
        return []

    def _wait_share_task(self, task_id: str) -> dict:
        for retry_index in range(12):
            if retry_index:
                time.sleep(1)
            resp = self._request("GET", "/1/clouddrive/task",
                                 params={"task_id": task_id, "retry_index": retry_index})
            if self._find_share_id(resp):
                return resp
            status = (resp.get("data", {}) or {}).get("status") or (resp.get("data", {}) or {}).get("task_status")
            if status in (-1, 3, 4, "fail", "failed", "error"):
                raise QuarkError(f"夸克创建分享任务失败: {resp.get('message') or str(resp)[:200]}")
        raise QuarkError(f"夸克创建分享任务超时 task_id={task_id}")

    @staticmethod
    def _find_share_id(data: Any) -> str:
        if isinstance(data, Mapping):
            for k in ("share_id", "sid"):
                if data.get(k) not in (None, ""):
                    return str(data[k])
            for v in data.values():
                found = QuarkTransfer._find_share_id(v)
                if found:
                    return found
        if isinstance(data, list):
            for v in data:
                found = QuarkTransfer._find_share_id(v)
                if found:
                    return found
        return ""

    def delete_files(self, fids: list, *, to_recycle: bool = True) -> dict:
        """把若干 fid 删进**回收站**(默认)或彻底删除。返回 `{"ok", "message", "count"}`。

        ⚠️⚠️ **这是破坏性能力,调用方必须先确认**。本方法**不抛业务异常**之外的错,
        但它删的是**用户网盘里的真东西** —— 所以:
          · `to_recycle=True`(默认)走 `action_type=2` = **进回收站**(可恢复);
          · 只有明确要"彻底删"时才传 `False`,那时**不可恢复**。

        ⚠️ **端点是按公开协议写的,没在真数据上试过** —— 上线前请先用
        `scripts/quark_delete_probe.py`(**它建一个临时文件夹再删它**)验证,
        别拿真资源当小白鼠。
        """
        fids = [str(f) for f in (fids or []) if str(f).strip()]
        if not fids:
            return {"ok": False, "message": "没有要删的 fid", "count": 0}
        try:
            data = self._request("POST", "/1/clouddrive/file/delete", api=QUARK_FILE_API,
                                 json={"action_type": 2 if to_recycle else 1,
                                       "filelist": fids, "exclude_fids": []})
        except (QuarkAuthError, QuarkError) as exc:
            return {"ok": False, "message": str(exc)[:160], "count": 0}
        return {"ok": True, "message": "已" + ("移入回收站" if to_recycle else "彻底删除"),
                "count": len(fids), "raw": str(data.get("data"))[:120]}

    def rename_file(self, fid: str, file_name: str, tries: int = 3) -> bool:
        """给盘里的文件/目录改名。成功返回 True,**失败只返回 False 不抛**。

        为什么必须带退避重试(2026-11-09 三组实验收敛):
          · 建目录后等 1s 改名 → `23008 file is doloading`(服务端还没就绪)
          · 建目录后等 2s 改名 → code=0,搜索读回新名在、旧名消失、fid 未变
          · 删过东西之后立刻改名 → 又是 23008(删除是异步任务,目录树处理中)
        ⇒ 23008 **不是参数错、不是重名**,是瞬时状态。所以这里重试,
          且调用方要保证改名前面没有别的写操作正在跑。

        ⚠️ 改的是**用户网盘里的真东西**,虽然是可逆操作(再改回去),但
          调用方必须自己判断"该不该改"——本方法不做任何命名判断。
        """
        name = (file_name or "").strip()
        if not fid or not name:
            return False
        last = ""
        for i in range(max(1, tries)):
            time.sleep(2 * (i + 1))
            try:
                self._request("POST", "/1/clouddrive/file/rename",
                              api=QUARK_FILE_API,
                              json={"fid": str(fid), "file_name": name[:200]})
                return True
            except (QuarkAuthError, QuarkError) as exc:
                last = str(exc)[:100]
                logger.info("夸克改名重试 %s/%s(%s):%s", i + 1, tries,
                            str(fid)[:8], last)
        logger.warning("夸克改名失败(不影响转存本身):%s → %s | %s",
                       str(fid)[:8], name[:40], last)
        return False

    def quota_info(self) -> dict:
        """**只读**查这个号的容量 → `{"ok","total","used","left","blocked","reason","member"}`。

        ★ 2026-11-24 补:此前 `pan_accounts` 注释写着"夸克没有配额接口",于是
          夸克号在池里**永远处于'不知道'状态**(按纪律当"能装下"放行)——
          实测 #7 剩 138KB 还在被当可用号,转存**失败 478 次**全是
          "容量不足",每次都要跑完整个协议栈才知道装不下。
          `/1/clouddrive/member` 一直有这个数据,只是没人调。

        `blocked` 只在**真满**(left < 1MB)时为 True:`member_status` 里
        SUPER_VIP 显示 `MONTH_SUBSCRIBE_CANCEL_IN_MEM`(已取消、期内有效),
        那不是"被封",别混进来。
        """
        try:
            d = self._request("GET", "/1/clouddrive/member").get("data") or {}
        except QuarkAuthError:
            return {"ok": False, "blocked": False, "reason": "Cookie 失效,需重新复制",
                    "total": 0, "used": 0, "left": 0, "member": ""}
        except QuarkError as exc:
            return {"ok": False, "blocked": False, "reason": f"配额接口异常:{str(exc)[:80]}",
                    "total": 0, "used": 0, "left": 0, "member": ""}
        total = int(d.get("total_capacity") or 0)
        used = int(d.get("use_capacity") or 0)
        if not total:
            return {"ok": False, "blocked": False, "reason": "配额接口没回 total_capacity",
                    "total": 0, "used": 0, "left": 0, "member": str(d.get("member_type") or "")}
        left = max(0, total - used)
        full = left < (1 << 20)          # 1MB 以内就算满,给协议头留不出余量
        return {"ok": True, "total": total, "used": used, "left": left,
                "blocked": full,
                "reason": ("空间将满(剩 %dKB)" % (left // 1024)) if full else "",
                "member": str(d.get("member_type") or "")}

    def share_meta(self, share_url: str) -> dict:
        """**只读**读一条分享链的真相 → `{"ok","share_id","title","error"}`。

        `title` 就是读者保存时看到的那个名字,夸克取的是**被分享内容的名字**
        (单目录形态下 = 目录名),不是建链时传的 `title` 参数。这一条是
        2026-11-09 查首帖盘链时才确认的:建链传的是「监听转存」,而
        `sharepage/token` 回的是「svip2026公共课【公众号：玉子学习资料】」。

        `ok=False` 有两种,调用方**必须区分**:
          · error 提到失效/不存在 → 链死了,发出去是死链;
          · 其他(网络/鉴权/限流) → 链可能还活着,只是这会儿问不到。
        区分办法留给上层:这里只把原始错误串带回去,不猜。
        """
        try:
            share_id, pwd = self._parse_share(share_url)
        except QuarkError as exc:
            return {"ok": False, "share_id": "", "title": "", "error": str(exc)[:160]}
        try:
            data = self._request("POST", "/1/clouddrive/share/sharepage/token",
                                 json={"pwd_id": share_id, "passcode": pwd})
        except (QuarkAuthError, QuarkError) as exc:
            return {"ok": False, "share_id": share_id, "title": "",
                    "error": str(exc)[:160]}
        d = data.get("data") or {}
        return {"ok": True, "share_id": share_id,
                "title": str(d.get("title") or ""), "error": ""}

    def retitle_share(self, share_url: str, file_name: str = "", *,
                      try_rename: Any = None, tries: int = 2,
                      keep_old: bool = False) -> dict:
        """把分享里的顶层目录改名,并**重建一条新链**(旧链保留到新链确认后再删)。

        为什么必须重建(2026-11-09 实测):分享的 title 是**建链那一刻的
        快照**,改目录名追溯不到已经建好的链上 —— 旧链永远显示脏名。

        顺序刻意是「先建新、再删旧」,不是「先删旧、再建新」:
          重建任何一步失败时,旧链还在(脏,但能打开),不至于把一条能用的
          资源变成死链。删旧链放最后且失败只告警。

        只对**单目录**形态生效:散文件形态下"该改哪个"没有依据,乱改会
        把一份资源拆散。返回 `{"ok","share_url","password","title","reason"}`,
        `ok=False` 时 `share_url` 是空串,**旧链仍然有效**,调用方不得替换。
        """
        bad = {"ok": False, "share_url": "", "password": "", "title": "",
               "reason": ""}
        try:
            share_id, pwd = self._parse_share(share_url)
            stoken = self._get_stoken(share_id, pwd)
        except (QuarkAuthError, QuarkError) as exc:
            return dict(bad, reason=f"读不到分享:{str(exc)[:120]}")

        top = self._list_share_files(share_id, stoken)
        if len(top) != 1 or not top[0].get("dir"):
            return dict(bad, reason=f"分享是散文件形态({len(top)} 个条目),不敢猜改哪个")
        fid = str(top[0].get("fid") or "")
        old_name = str(top[0].get("file_name") or "")

        clean = ""
        try:
            if (file_name or "").strip():
                clean = file_name.strip()
            else:
                clean = str((try_rename or (lambda x: x))(old_name) or "").strip()
        except Exception as exc:  # noqa: BLE001
            return dict(bad, reason=f"命名规则异常:{str(exc)[:100]}")
        if not clean or clean == old_name:
            return dict(bad, reason="清洗后没有变化或变空")

        if not self.rename_file(fid, clean, tries=tries):
            return dict(bad, reason="改名失败(23008 连续未就绪)")
        logger.info("存量盘链改名:%r → %r", old_name[:50], clean[:50])

        try:
            fresh = self.share_fids([fid], title="监听转存", password=pwd)
        except (QuarkAuthError, QuarkError) as exc:
            return dict(bad, reason=f"重建分享失败(旧链仍在):{str(exc)[:120]}")

        # ★ 读回确认:不确认就等于把"改名成功了"当成"链上名字变了"
        got = self.share_meta(fresh["share_url"])
        if not got.get("ok") or got.get("title") != clean:
            return dict(bad, reason=f"新链标题读回不符:{got.get('title')!r}")

        if keep_old:
            # 旧链已经在别人的文章/聊天里了 —— 删掉就是把人家的链接弄死。
            # 脏就脏着,新链负责以后。
            logger.info("保留旧分享 %s(仍在外部引用中)", share_id)
        else:
            try:
                self._request("POST", "/1/clouddrive/share/delete",
                              json={"share_ids": [share_id]})
            except (QuarkAuthError, QuarkError) as exc:
                logger.warning("旧分享删除失败(不影响新链,可手工清理 %s):%s",
                               share_id, str(exc)[:100])

        return {"ok": True, "share_url": fresh["share_url"],
                "password": str(fresh.get("password") or ""),
                "title": clean, "reason": ""}

    def keepalive(self) -> bool:
        """每日保活:轻量列根目录,让服务端滚动延长 __puus 有效期(防闲置过期)。

        认证失败抛 QuarkAuthError,由调用方告警;成功返回 True。
        """
        self._list_dir("0")
        return True

    def probe_alive(self) -> bool:
        """**只要一次请求**的验活(给体检用):列根目录**1 条**。认证失败抛 `QuarkAuthError`。

        ⚠️⚠️ **不要拿 `keepalive()` 当验活**(2026-10-25 实测):它内部是 `_list_dir("0")`,
        按 `_size=200` **逐页翻到最多 50 页** —— 本仓根目录上万条,实测跑一次 **67.5 秒**,
        而 `timeout=8.0` 一点用都没有(超时是**每个请求**的,它发了十几个)。
        体检因此被一个"验活"拖住,比不验还糟。这里只发 **1 个请求**,拿得到列表头就算通。
        """
        self._request("GET", "/1/clouddrive/file/sort", api=QUARK_FILE_API,
                      params={"pdir_fid": "0", "_page": 1, "_size": 1,
                              "_sort": "file_name:asc"})
        return True

    def _save_share_files(self, files: list[dict], share_id: str, stoken: str,
                          target_fid: str, save_dir: str = "") -> tuple[list[str], list[str]]:
        """把分享内这些条目**存进 `target_fid`** → `(新存的 fid, 复用的 fid)`。

        ⚠️ **为什么抽出来**(2026-10-08):「把宣传简介放进资源目录」走的是**同一套保存协议**,
        只是 `to_pdir_fid` 不同。同一协议写两处必飘 —— 本仓已经在 `share_fids` 上栽过一次
        (那段原来内联在 `transfer_and_share` 里,于是"文件已在盘里、只想建链"的场景只能
        把协议再抄一遍)。

        `save_dir` 只在"目标目录是我们自己 `_ensure_dir` 解析出来的"时传 ——
        用于缓存 fid 失效时清缓存重试;目标是**外部给的 fid**(如资源目录)时留空,不重试。
        """
        # 文件级去重:盘商"同一资源换条分享链再发"是常态,wechat_monitor 的链接级复用
        # (批内/历史两层)管不住这种。同名+同大小视为同一文件已存过:跳过保存、直接把
        # 已有文件并入分享——避免同资源重复占空间;大小任一侧缺失不参与匹配
        # (宁多存一份,不冒领错文件)。
        # ⚠️ **它只管"同一个目录内"** —— 目录一换就一个都认不出来,那正是
        # `_adopt_existing_dir` 要防的事(见那里的注释)。
        by_name: dict[str, list[dict]] = {}
        for e in self._list_dir(target_fid):
            if e.get("file_name"):
                by_name.setdefault(e["file_name"], []).append(e)
        fresh: list[dict] = []
        matched_ids: list[str] = []
        for f in files:
            cands = [e for e in by_name.get(f.get("file_name") or "", [])
                     if f.get("size") is not None and e.get("size") == f.get("size")]
            if cands:
                matched_ids.append(str(cands[0]["fid"]))
            else:
                fresh.append(f)
        if matched_ids and not fresh:
            logger.info("夸克文件级复用:文件均已存在,免保存直接使用(%d 个)", len(matched_ids))
        if fresh:
            payload = {"fid_list": [f["fid"] for f in fresh],
                       "fid_token_list": [f.get("share_fid_token", "") for f in fresh],
                       "to_pdir_fid": target_fid, "pwd_id": share_id, "stoken": stoken,
                       "pdir_fid": "0", "scene": "link"}
            try:
                data = self._request("POST", "/1/clouddrive/share/sharepage/save",
                                     json=payload, timeout=60.0)
            except QuarkError:
                # 复用持久化 fid 时目录可能已被用户删/移动:清缓存重建后重试一次
                norm_dir = save_dir.strip("/") or "/来自监听"
                if not save_dir or norm_dir not in self._used_store:
                    raise
                logger.warning("夸克缓存 fid 已失效(%s),重建目录后重试", norm_dir)
                self.invalidate_dir(norm_dir)
                payload["to_pdir_fid"] = self._ensure_dir(save_dir)
                data = self._request("POST", "/1/clouddrive/share/sharepage/save",
                                     json=payload, timeout=60.0)
            task_data = data.get("data", {})
            new_ids = (task_data.get("save_as", {}) or {}).get("save_as_top_fids", []) or []
            task_id = str(task_data.get("task_id") or task_data.get("taskId") or "")
            if not new_ids:
                new_ids = self._wait_task_fids(task_id)
            if not new_ids:
                names = [f.get("file_name") for f in fresh if f.get("file_name")]
                new_ids = [e["fid"] for e in self._list_dir(target_fid)
                           if e.get("file_name") in names]
            if not new_ids and not matched_ids:
                raise QuarkError(f"夸克保存任务未返回新文件 ID task_id={task_id or '空'}")
        else:
            new_ids = []
        return ([str(x) for x in new_ids], matched_ids)

    def resolve_named_dir(self, name: str) -> str:
        """按名字找回**我们盘里**的目录(**只找不建**)。找不到返回 `""`。

        ⚠️ 用搜索而不是 `_ensure_dir`:后者找不到会**建一个新的** ——
        简介目录要是没了,我们要的是"跳过并报警",不是悄悄建个空目录然后往里复制空气。
        """
        last = str(name or "").strip().strip("/").split("/")[-1]
        if not last:
            return ""
        try:
            for h in self.search_files(last, size=20):
                if h.get("dir") and str(h.get("file_name") or "") == last:
                    return str(h["fid"])
        except Exception as exc:  # noqa: BLE001 - 搜不到就当没有,交给调用方决定
            logger.warning("按名查找目录失败(%s):%s", last, str(exc)[:100])
        return ""

    @staticmethod
    def _collision_re(name: str) -> re.Pattern[str]:
        """匹配「这个名字」以及夸克在**同名冲突**时自动改出来的 `名字(1).扩展名`。

        ⚠️ 为什么必须有它(2026-10-13,盘上取到实证):真实目录里存在
        **`简介(1).doc` 与 `简介.doc` 并列** —— 目标目录里已有同名但**不同大小**的文件时,
        夸克**不覆盖**,而是把新复制的那份改名成 `名字(1).扩展名`。
        而我们的落地判据是「**(名字, 大小) 都在**」⇒ 改名之后**永远匹配不上** ⇒
        轮询到超时抛错 ⇒ **简介静默放不进去**(表现只是"少了个文件",没有任何报错)。
        """
        stem, dot, ext = str(name).rpartition(".")
        if not dot:
            stem, ext = str(name), ""
        tail = re.escape(f".{ext}") if ext else ""
        return re.compile(rf"^{re.escape(stem)}(?:\(\d+\))?{tail}$")

    def copy_into(self, src_items: list[dict], target_fid: str,
                  *, timeout: float = 25.0) -> list[str]:
        """把**自己盘里**的条目复制进 `target_fid` → 落地(或复用)的 fid 列表。

        ★ 用途:把**宣传简介**放进刚转存好的资源目录(2026-10-08)。

        ⚠️⚠️ **为什么不走"保存自己建的分享"**(那条路我先试了,当场就撞墙):
        夸克对**自己的分享**一律回 **`41017 用户禁止转存自己的分享`** —— 换参数、换目录都没用。
        而简介本来就在我们盘里 ⇒ **复制**比转存更直接:不动分享、不受这条限制、无需提取码。

        ⚠️ 复制是**异步任务**(只返回 `task_id`),而 `_wait_task_fids` 解析不出这个响应形状
        (实测返回 `[]`)⇒ 这里**按目标目录轮询**等文件出现,
        判据是「**名字+大小都在**」而不是「收到了 200」—— 后者是本仓最贵的假成功。
        """
        existing = self._list_dir(target_fid)
        fresh: list[dict] = []
        matched_ids: list[str] = []
        for it in src_items:
            # ⚠️ 名字要按 `_collision_re` 认(含夸克加的 `(N)`)—— 否则上次因冲突被改名的那份
            #    认不出来,每次都重新复制一遍,简介自己就变成了新的空间占用。
            pat = self._collision_re(str(it.get("file_name") or ""))
            cands = [e for e in existing
                     if e.get("file_name") and pat.match(str(e["file_name"]))
                     and it.get("size") is not None and e.get("size") == it.get("size")]
            if cands:
                matched_ids.append(str(cands[0]["fid"]))
            else:
                fresh.append(it)
        if not fresh:
            logger.info("宣传简介:资源目录里已有同款,**免复制**(%d 个)", len(matched_ids))
            return matched_ids
        self._request("POST", "/1/clouddrive/file/copy", api=QUARK_FILE_API,
                      json={"filelist": [str(f["fid"]) for f in fresh],
                            "to_pdir_fid": target_fid, "exclude_fids": []})
        names = {str(f.get("file_name") or "") for f in fresh if f.get("file_name")}
        # ⚠️ 落地判据必须**名字+大小一起认**(2026-10-08,测试当场抓到的):
        # 只按名字匹配的话,目录里**同名但不同大小**的旧文件会被当成"新复制的落地了" ——
        # 后果两条,都很坏:① 那个旧文件会被错误地并进分享清单;
        # ② 复制其实没落地却判成落地 ⇒ 又一个"看起来成功"。
        # 而 `fresh` 的定义就是"目标里没有同名同大小的" ⇒ 用 (名字,大小) 匹配天然排除了旧条目。
        # ★ 名字这一侧放宽成 `_collision_re`(兼容夸克自动改名的 `名字(1).ext`),**大小这一侧不放宽**。
        want = [(self._collision_re(str(f.get("file_name") or "")), f.get("size"))
                for f in fresh]
        landed: list[str] = []
        deadline = time.time() + timeout
        while True:
            landed = [str(e["fid"]) for e in self._list_dir(target_fid)
                      if any(e.get("size") == size and pat.match(str(e.get("file_name") or ""))
                             for pat, size in want)]
            if landed or time.time() >= deadline:
                break
            time.sleep(1.5)
        if not landed:
            # 异步任务"发出去了"不等于"落地了" —— 这里必须抛,别让上层以为放好了
            raise QuarkError(f"夸克复制任务未在 {timeout:.0f} 秒内落地:{sorted(names)}")
        return landed + matched_ids

    def transfer_and_share(self, share_url: str, save_dir: str = "/来自监听",
                           password: str = "", expire_days: int = 0,
                           intro_dir: str = "",
                           name_filter: Any = None) -> dict:
        """转存分享到自己网盘 → **放进宣传简介** → 创建二次分享。

        返回 `{share_url, password, files, intro}`。

        ⚠️ **简介必须夹在"保存"与"建链"之间**(2026-10-08):先建链再放简介,
        链子快照的就是没有简介的那份 —— 对方保存下来永远看不到它。

        `intro_dir` = 我们盘里那个装着简介的目录名(如 `/监听宣传`),留空 = 不做。

        `name_filter`(2026-11-09) = `(原名) -> 新名` 的回调。转存的是**别人的
        目录**时,目录名常夹着对方的公众号(如「xxx【公众号：某某资料】」),
        而我们分享出去的链,夸克接口返回的 title 正是这个目录名 —— 读者存下来
        看到的是同行的号,等于替同行导流。传入 filter 就在**建链之前**把顶层
        目录改干净。只对"整个分享就是一个目录"的形态生效(散文件不猜怎么改)。
        filter 抛异常/返回空/返回原名 → 一律不改,不影响转存。
        """
        share_id, pwd = self._parse_share(share_url)
        stoken = self._get_stoken(share_id, pwd)
        files = self._list_share_files(share_id, stoken)
        if not files:
            raise QuarkError("分享内无可转存文件")

        target_fid = self._ensure_dir(save_dir)
        new_ids, matched_ids = self._save_share_files(files, share_id, stoken,
                                                      target_fid, save_dir=save_dir)
        # 分享清单 = 新存文件 + 已存在的同名同大小文件(部分命中时资源完整)
        share_ids = [str(x) for x in (list(new_ids) + matched_ids)]
        if not share_ids:
            raise QuarkError("无可分享文件(保存未返回且目录无匹配)")

        # 资源本身就是**一个目录** ⇒ 简介放进它**里面**(对方整包保存时自动带走,
        # 也不会在自己盘里平铺出一堆 简介.doc)。这个判断在简介与改名两处都要用,
        # 所以提前算一次。
        single_dir = (len(files) == 1 and bool(files[0].get("dir"))
                      and len(new_ids) == 1)

        # ★ 先把目录名洗干净,再建链(2026-11-09):分享的 title 是目录名的快照,
        #   建完链再改就晚了 —— 链上挂的还是同行的公众号。
        if name_filter is not None and single_dir:
            old_name = str(files[0].get("file_name") or "")
            try:
                new_name = str(name_filter(old_name) or "").strip()
            except Exception as exc:  # noqa: BLE001 - 命名规则坏了也不许毁转存
                logger.warning("目录名清洗回调异常(保持原名):%s", str(exc)[:120])
                new_name = ""
            if new_name and new_name != old_name:
                if self.rename_file(str(new_ids[0]), new_name):
                    logger.info("转存目录已改名:%r → %r", old_name[:40], new_name[:40])
                    files = [dict(files[0], file_name=new_name)]
                # 改名失败继续用原名建链(不阻断),但盘里仍是脏名字,日志已记

        intro_ids: list[str] = []
        intro_names: list[str] = []
        if intro_dir:
            try:
                src = self.resolve_named_dir(intro_dir)
                # ★ 取的是该目录里的**全部文件**(不是某个固定名字):放几个就带几个。
                #   用户口径(2026-10-13)「下次需要自动把里面两个文件都挪进去」——
                #   所以这里**绝不能**按名字/扩展名白名单过滤,否则他换一次名字就静默少带一个。
                #   (把简介名写死在代码里的代价,见 `quark_dup.PROTECT_NAMES` 那段。)
                promos = [x for x in self._list_dir(src) if not x.get("dir")] if src else []
                if not src:
                    logger.warning("宣传简介目录在盘里找不到,本轮跳过:%s", intro_dir)
                elif not promos:
                    logger.warning("宣传简介目录是空的,本轮跳过:%s", intro_dir)
                else:
                    intro_names = [str(x.get("file_name") or "") for x in promos]
                    logger.info("宣传简介目录 %s 命中 %d 个文件,全部随资源走:%s",
                                intro_dir, len(promos), intro_names)
                    # 资源是**一个目录** ⇒ 简介放进它里面(判断已在上方提前算好)
                    if single_dir:
                        intro_ids = self.copy_into(promos, str(new_ids[0]))
                    else:
                        # 资源是**散文件** ⇒ 简介只能与它并列,那就**并进分享清单**,
                        # 否则并列在我们自己的目录里,对方根本拿不到。
                        intro_ids = self.copy_into(promos, target_fid)
                        share_ids.extend(intro_ids)
                    logger.info("宣传简介已放入资源(%s/%s 个条目):%s",
                                len(intro_ids), len(promos), intro_names)
            except Exception as exc:  # noqa: BLE001 - 简介失败**不该毁掉整次转存**
                logger.warning("宣传简介放入失败(转存本身不受影响):%s", str(exc)[:160])

        _share = self.share_fids(share_ids, title="监听转存", password=password,
                                 expire_days=expire_days)
        new_url, out_password = _share["share_url"], _share["password"]
        logger.info("夸克转存+分享完成: %s 个文件(含复用 %s 个、简介 %s 个)→ %s",
                    len(share_ids), len(matched_ids), len(intro_ids), new_url)
        return {"share_url": new_url, "password": out_password, "files": len(share_ids),
                "intro": len(intro_ids),
                # ★ 2026-10-13:带出来的简介**文件名**(给人看的:确认"两个都在"),
                #   与 `intro` 那个计数互补 —— 只有计数时,"带了 1 个但带错了哪个"看不出来。
                "intro_names": intro_names,
                # ★ 新增(2026-10-10):转存回来的**真实文件名**。纯协议那条入口拿不到
                #    UI 卡片上的资源名,只能靠它来落 `DiscoveredPanLink.title`。
                #    往返回值里**加键是向后兼容的**,老调用方不受影响。
                "names": [str(f.get("file_name") or "") for f in files]}

    @staticmethod
    def _find_first(data: Any, keys: set[str]) -> Any:
        if isinstance(data, Mapping):
            for k in keys:
                if data.get(k) not in (None, ""):
                    return data[k]
            for v in data.values():
                found = QuarkTransfer._find_first(v, keys)
                if found not in (None, ""):
                    return found
        if isinstance(data, list):
            for v in data:
                found = QuarkTransfer._find_first(v, keys)
                if found not in (None, ""):
                    return found
        return None

