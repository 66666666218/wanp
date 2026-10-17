"""百度网盘渠道 —— 复用 `D:\\code\\redian` 的既有客户端，不重写。

## 为什么复用

百度的三个坑 redian 都趟平了（见 `app/services/baidupan_transfer.py` 头部注释）：
**双 UA**（转存用旧版 Mac Chrome 77，建分享用 NetdiskUA）、
`bdstoken` 有**两套**（分享页抠出来的只能用于转存，盘内操作必须用本盘的）、
以及登录态失效被塞在 `errno=-6` 里、要单列成 `BaiduPanAuthError`。

## 为什么还要加 `share_paths`

redian 只有 `transfer_and_share()`（转存他人分享 → 建链）。
而需求方口径是「**先发网盘里已有的资料**」—— 存量直发**不转存**，
只需要对盘内已有路径建链。所以这里**继承**它的客户端补一个方法，
不改 redian 的代码（它是另一个在跑的项目）。

## 多账号

`BaiduPanClient` 的 `cookie` 是**构造参数**，所以多账号天然可行 ——
每个号一个实例，各建各的链。**这也是选它而不是自己写的原因之一**。
"""

from __future__ import annotations

import hashlib
import json
import sys
import time
from pathlib import Path
from typing import Any

import httpx

#: ⚠️ redian 根目录**不再在本模块写死** —— 统一走
#: `qqdrive.services.xunlei.redian_root()`（支持 `REDIAN_ROOT` 环境变量覆盖）。

_PAN_API = "https://pan.baidu.com"
#: 分片上传走 PCS（**另一个域名**）
_PCS_HOST = "https://d.pcs.baidu.com"
#: 网页版 UA —— 上传/建分享这套接口是按 web 版鉴权的
_WEB_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
           "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
#: 建分享必须用 NetdiskUA —— redian 实测：换 UA 就不认
_NETDISK_UA = ("netdisk;P2SP;2.2.51.6;netdisk;11.0.0.0;PC;PC-Windows;"
               "6.2.9200;WindowsBaiduYunGuanJia")


class BaiduError(RuntimeError):
    """百度渠道错误。"""


class BaiduUnavailable(BaiduError):
    """百度不可用（未配置凭据 / redian 不可导入）——**不是"没找到资源"**。**"""


class BaiduAuthError(BaiduError):
    """登录态失效（BDUSS 过期）—— 重粘 cookie 就能好，**不是死链**。"""


def _load_client_class() -> Any:
    """导入 redian 的 `BaiduPanClient`（失败时给出可诊断的原因）。"""
    from qqdrive.services.xunlei import _inject_redian_env, redian_root  # 复用注入逻辑
    root = redian_root()
    if not root.exists():
        raise BaiduUnavailable(
            f"redian 项目不在 {root} —— 百度凭据是从它那里读的；"
            f"换机器请设环境变量 REDIAN_ROOT 指向那份项目")
    _inject_redian_env()
    p = str(root)
    if p not in sys.path:
        sys.path.insert(0, p)
    try:
        from app.services.baidupan_transfer import BaiduPanClient  # type: ignore
    except Exception as exc:  # noqa: BLE001
        raise BaiduUnavailable(
            f"导入 redian.baidu 失败: {type(exc).__name__}: {exc}") from exc
    return BaiduPanClient


class BaiduOwnClient:
    """我方百度盘的**存量直发**客户端：列目录 + 对已有路径建分享链。

    ⚠️ 与 redian 的 `transfer_and_share` 的区别：这里**不转存**。
    转存要空间，建链不要 —— 与夸克侧 `QuarkOwnSource` 同一条理由。
    """

    def __init__(self, cookie: str, *, timeout: float = 30.0) -> None:
        if not (cookie or "").strip():
            raise BaiduUnavailable("百度 cookie 为空（需要 BDUSS，有 STOKEN 更稳）")
        base = _load_client_class()
        self._cookie = str(cookie).strip()
        self._base = base(cookie=self._cookie, timeout=timeout)
        self._web = httpx.Client(
            timeout=timeout, follow_redirects=True,
            headers={"User-Agent": _WEB_UA, "Cookie": self._cookie,
                     "Referer": "https://pan.baidu.com/disk/main"})

    def _bdstoken(self) -> str:
        """取网页版 `bdstoken`（`precreate` / `create` 都要它）。"""
        r = self._web.get(f"{_PAN_API}/api/gettemplatevariable",
                          params={"clienttype": "0", "app_id": "250528", "web": "1",
                                  "fields": '["bdstoken"]'})
        j = r.json()
        token = str((j.get("result") or {}).get("bdstoken") or "")
        if not token:
            raise BaiduError(f"取 bdstoken 失败: {r.text[:120]}")
        return token

    def upload_file(self, local_path: str | Path, *, dir_path: str = "/",
                    file_name: str | None = None,
                    timeout: float = 180.0) -> dict[str, Any]:
        """上传本地文件到百度盘指定目录（网页版接口）。

        流程（逆向百度网盘网页版 + 2026-10-15 实测跑通）::

            gettemplatevariable(bdstoken) → precreate → superfile2 分片 → create

        ⚠️ 三个要点：
          1. **分片上传在另一个域名** `d.pcs.baidu.com`（不是 `pan.baidu.com`）。
          2. `precreate`/`create` 用 **form 编码**（不是 JSON），且必须带 `bdstoken`。
          3. 本实现是**单分片**：`partseq=0`。百度单分片上限 4MB —— 超过要自己切块，
             当前只服务简介图这类小文件（几 MB 以内）。
        """
        p = Path(local_path)
        if not p.is_file():
            raise BaiduError(f"要上传的文件不存在: {p}")
        data = p.read_bytes()
        size = len(data)
        if size > 4 * 1024 * 1024:
            raise BaiduError(f"单分片上限 4MB，当前 {size} 字节，需先实现分块上传")
        name = file_name or p.name
        md5 = hashlib.md5(data).hexdigest()
        remote = dir_path.rstrip("/") + "/" + name

        token = self._bdstoken()
        q = {"clienttype": "0", "app_id": "250528", "web": "1", "bdstoken": token}
        form = {"path": remote, "size": str(size), "isdir": "0", "autoinit": "1",
                "rtype": "1", "block_list": json.dumps([md5])}

        pre = self._web.post(f"{_PAN_API}/api/precreate", params=q, data=form)
        pj = pre.json()
        if pj.get("errno") not in (0, None) or not pj.get("uploadid"):
            raise BaiduError(f"precreate 失败 errno={pj.get('errno')}: {pre.text[:120]}")
        uploadid = str(pj["uploadid"])

        # 若 precreate 回执里 block_list 为空 ⇒ 秒传命中，跳过分片
        need_parts = pj.get("block_list") or [0]
        if 0 in need_parts or not need_parts:
            up = self._web.post(f"{_PCS_HOST}/rest/2.0/pcs/superfile2",
                                params={"method": "upload", "app_id": "250528",
                                        "channel": "chunlei", "clienttype": "0",
                                        "web": "1", "path": remote,
                                        "uploadid": uploadid, "partseq": "0"},
                                files={"file": ("blob", data, "application/octet-stream")},
                                timeout=timeout)
            if up.status_code != 200:
                raise BaiduError(f"分片上传失败 HTTP {up.status_code}: {up.text[:120]}")

        cr = self._web.post(f"{_PAN_API}/api/create", params=q, data={
            "path": remote, "size": str(size), "isdir": "0",
            "block_list": json.dumps([md5]), "uploadid": uploadid, "rtype": "1"})
        cj = cr.json()
        if cj.get("errno") not in (0, None):
            raise BaiduError(f"create 失败 errno={cj.get('errno')}: {cr.text[:120]}")
        return {"fs_id": cj.get("fs_id"), "path": str(cj.get("path") or remote),
                "file_name": str(cj.get("server_filename") or name),
                "size": int(cj.get("size") or size)}

    # ---- 盘内 ----

    def list_dir(self, dir_path: str = "/") -> list[dict[str, Any]]:
        try:
            return self._base.list_dir(dir_path)
        except Exception as exc:  # noqa: BLE001
            if type(exc).__name__ == "BaiduPanAuthError":
                raise BaiduAuthError(str(exc)) from exc
            raise BaiduError(f"列目录失败 {dir_path}: {exc}") from exc

    def quota(self) -> dict[str, Any]:
        """容量信息（用于判断这个号**还能不能转存**）。"""
        try:
            r = self._base._browser().get(  # noqa: SLF001 —— 复用它的会话与 UA
                f"{_PAN_API}/api/quota", params={"checkfree": "1", "checkexpire": "1"},
                timeout=self._base.timeout)
            j = r.json()
            if j.get("errno") != 0:
                raise BaiduError(f"查容量失败 errno={j.get('errno')}")
            return {"total": int(j.get("total") or 0), "used": int(j.get("used") or 0),
                    "free": int(j.get("total") or 0) - int(j.get("used") or 0)}
        except BaiduError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise BaiduError(f"查容量失败: {exc}") from exc

    # ---- 建链 ----

    def share_paths(self, paths: list[str], *, pwd: str = "8888",
                    period: int = 7) -> tuple[str, str]:
        """对**盘内已有路径**建分享链。返回 `(share_url, password)`。

        ⚠️ 协议要点（redian 实测，照搬）：
        · 用 **NetdiskUA**，不是浏览器 UA；
        · `path_list` 是 JSON **字符串**，可以列多个路径；
        · `share_type=9` / `schannel=4`；
        · 建完偶发未就绪，**要重试**（redian 重试 2 次、间隔递增）。

        ⚠️ 简介纪律不变：简介必须在**建链这一步**就并进 `path_list`，
        建完再补补不进去（分享是快照）。
        """
        import requests

        if not paths:
            raise BaiduError("share_paths 需要至少一个路径")
        try:
            session = self._base._browser()  # noqa: SLF001
            ck_hdr = "; ".join(f"{c.name}={c.value}" for c in session.cookies)
        except Exception as exc:  # noqa: BLE001
            raise BaiduError(f"取会话失败: {exc}") from exc

        last = ""
        for attempt in range(3):
            try:
                r = requests.post(
                    f"{_PAN_API}/share/pset",
                    data={"path_list": json.dumps(list(paths)), "schannel": "4",
                          "channel_list": "[]", "period": str(period),
                          "pwd": pwd, "share_type": "9"},
                    headers={"User-Agent": _NETDISK_UA,
                             "Content-Type": "application/x-www-form-urlencoded",
                             "Cookie": ck_hdr},
                    timeout=self._base.timeout)
                d = r.json()
            except ValueError as exc:
                last = f"响应不是 JSON: {exc}"
                time.sleep(2 * (attempt + 1))
                continue
            if d.get("errno") == 0:
                link = d.get("link") or d.get("shorturl") or ""
                if link:
                    return link, pwd
                last = "建链成功但没返回 link"
            else:
                last = f"errno={d.get('errno')} {str(d.get('show_msg') or '')[:40]}"
                # 登录态失效要单列 —— 它和"链建不出来"完全是两回事
                why = str(d.get("show_msg") or "")
                if any(w in why for w in ("账户已过期", "重新登陆", "重新登录",
                                          "登录失效", "未登录", "请先登录", "登录已过期")):
                    raise BaiduAuthError(f"百度网盘登录态失效（{why.strip()[:40]}）")
            time.sleep(2 * (attempt + 1))
        raise BaiduError(f"创建分享失败({last})")

    def close(self) -> None:
        try:
            self._base._session.close()  # noqa: SLF001
        except Exception:  # noqa: BLE001
            pass
        try:
            self._web.close()
        except Exception:  # noqa: BLE001
            pass


def available(cookie: str = "") -> tuple[bool, str]:
    """百度渠道是否可用。返回 (可用, 原因)。"""
    try:
        _load_client_class()
    except BaiduUnavailable as exc:
        return False, str(exc)
    if not (cookie or "").strip():
        return False, "未配置百度 cookie（config/accounts.json 的 baidu 段）"
    return True, "ok"
