"""迅雷渠道适配器 —— **复用 `D:\\code\\redian` 的既有实现，不重写**。

## 为什么不自己实现

迅雷这条链有三块硬骨头，redian 都已经趟平了：

| 块 | 难点 |
| --- | --- |
| 凭据 | 扫码登录（Playwright 读 localStorage）+ **`refresh_token` 兑一次就轮换** |
| 签名 | `captcha_sign` 是 10 轮盐 MD5 迭代，`client_id` 参与计算 |
| captcha | 与 `client_id`/`device_id` **三者绑定**，混用必失败 |

而 **refresh_token 只能有一个消费者** —— 自己再存一份就会把 redian 踢下线。
所以这里**直接调用 redian 的函数**，共用它那一套凭据记账。

## 需求方口径

> 「先用里面已有的资源，发出去的资源也都需要带着简介」

对应本模块的两条主路径：

1. `find_existing(name)` —— **先在盘里找**，找到就 `share_existing()` 开链，
   不转存（该盘已用 29.7/30.1 TB，转存大概率空间不足）
2. `share_existing(..., with_intro=True)` —— 建链时**把简介复制进素材目录**

## 简介的正确做法（需求方口径 2026-10-12）

> 「简介复制进去就可以了资料」

redian 原来的做法是**把简介文件 id 并进 `file_ids`**（分享清单里多一个散文件）。
需求方要的是**复制进素材目录**：转存的人打开分享，看到的是
「一个目录，里面既是资源、也躺着简介」，而不是「一个目录 + 一个散落的 doc」。

所以本模块的主路径是：

    _batch_copy(intro_ids → 素材目录)  →  share_files([素材目录])

⚠️ 两条纪律不变：
    · **建链是快照** —— 简介必须在 `share_files` 之前就位，建完再补补不进去；
    · **复制是写操作，可能失败** —— 失败时**回退成"并进分享清单"**，
      而不是"这次就不带简介了"（后者的语义是静默降级，本仓的母题）。
"""

from __future__ import annotations

import os
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import requests

from qqdrive.core.config import _env_str

#: redian 项目根（同机）的**默认值**。
#:
#: ⚠️ 别在这里写死就完事：`D:/code/redian` 只在开发机上成立，
#: 换一台机器（或用绿色版 exe）必然读不到凭据 —— 那是「网盘层突然全不可用」
#: 最常见的原因。用环境变量 `REDIAN_ROOT` 覆盖，别改代码。
DEFAULT_REDIAN_ROOT = Path("D:/code/redian")


def redian_root() -> Path:
    """当前生效的 redian 根目录（`REDIAN_ROOT` 环境变量优先）。"""
    raw = (os.environ.get("REDIAN_ROOT") or "").strip()
    return Path(raw) if raw else DEFAULT_REDIAN_ROOT


#: 向后兼容：老代码/文档里用到这个名字时仍能取到**默认值**。
#: 新代码一律用 `redian_root()`（常量在 import 时就定死了，改了环境变量也不生效）。
REDIAN_ROOT = DEFAULT_REDIAN_ROOT

#: 列出全部文件的缓存时长（秒）—— 目录结构不会频繁变
_CACHE_TTL = 300


class XunleiError(RuntimeError):
    """迅雷渠道错误。"""


class XunleiUnavailable(XunleiError):
    """迅雷不可用（未配置凭据 / redian 不可导入）——**不是"没找到资源"**。"""


_load_error: str = ""
_xt: Any = None


def _inject_redian_env() -> None:
    """把 redian 的 `.env` 注入本进程环境变量。

    ⚠️ **必须做**：redian 用 pydantic 读 `.env`，而它**按当前工作目录找文件** ——
    我们从 qqguild 目录跑时读不到它的配置，`DATABASE_URL` 会落到默认值，
    于是 `_credentials()` 连不上库（实测报 `Can't connect to MySQL server on 'mysql'`）。
    已有环境变量不覆盖。
    """
    root = redian_root()
    env_path = root / ".env"
    if not env_path.exists():
        return
    for raw in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        # ⚠️ redian 的 `.env` 用的是**相对路径**（`sqlite:///./data/platform.db`），
        #    只在 CWD 为 redian 根目录时成立。我们不在那个目录，必须改写成绝对路径 ——
        #    否则会落到 settings 的默认值（MySQL @ mysql:3306），连不上（实测报
        #    `Can't connect to MySQL server on 'mysql'` / `no such table: users`）。
        if k == "DATABASE_URL" and "sqlite:///./" in v:
            v = v.replace("sqlite:///./", f"sqlite:///{root.as_posix()}/")
        if k and k not in os.environ:
            os.environ[k] = v


def _load() -> Any:
    """导入 redian 的 xunlei_transfer（失败时给出可诊断的原因）。"""
    global _xt, _load_error
    if _xt is not None:
        return _xt
    root = redian_root()
    if not root.exists():
        _load_error = (f"redian 项目不在 {root} —— 迅雷/百度凭据是从它那里读的；"
                       f"换机器请设环境变量 REDIAN_ROOT 指向那份项目")
        raise XunleiUnavailable(_load_error)
    _inject_redian_env()
    p = str(root)
    if p not in sys.path:
        sys.path.insert(0, p)
    # ⚠️ **必须临时切到 redian 目录再导入**：它的 pydantic 设置按 CWD 找 `.env`，
    #    在别处导入会读不到配置（实测落到 SQLite 兜底 → `no such table: users`）。
    #    导入完成即切回，避免影响本项目的相对路径（我们的 DB 是相对路径）。
    try:
        from app.services import xunlei_transfer as xt  # type: ignore
    except Exception as exc:  # noqa: BLE001
        _load_error = f"导入 redian.xunlei_transfer 失败: {type(exc).__name__}: {exc}"
        raise XunleiUnavailable(_load_error) from exc
    _xt = xt
    return xt


#: 当前生效的账号凭据（多账号时由 `using_account` 临时设置）
_active_cred: dict | None = None


def _cred() -> dict:
    """取当前账号的凭据：优先用 `using_account` 指定的，否则退回 redian 那一份。"""
    if _active_cred:
        return _active_cred
    return _load()._credentials()           # noqa: SLF001 —— 复用它的凭据读取


@contextmanager
def using_account(cred: dict | None, *, on_rotate: Any = None):
    """在块内让所有迅雷调用都走**这个账号**的凭据。

    ⚠️ 为什么必须接管写回：迅雷的 token 端点**会轮换 `refresh_token`**，
    redian 的 `_save_credentials()` 把它写回库里**第一个启用用户** ——
    多账号时会把 B 号的新 token 写到 A 号头上（**A 号从此失效**）。
    所以这里临时换成我们自己的写回（落到对应账号），出块即恢复。
    """
    global _active_cred
    if not cred:
        yield
        return
    xt = _load()
    orig_save = xt._save_credentials        # noqa: SLF001
    orig_cred = _active_cred
    def _save(patch: dict) -> None:
        if on_rotate:
            on_rotate(patch)
        # 内存里的当前凭据也要跟着更新，否则本次进程后续请求还在用旧 token
        for k, v in (patch or {}).items():
            if v:
                cred[k] = v
    xt._save_credentials = _save             # noqa: SLF001
    _active_cred = cred
    try:
        yield
    finally:
        xt._save_credentials = orig_save     # noqa: SLF001
        _active_cred = orig_cred


def available() -> tuple[bool, str]:
    """迅雷渠道是否可用。返回 (可用, 原因)。"""
    try:
        _load()
    except XunleiUnavailable as exc:
        return False, str(exc)
    try:
        if not _cred():
            return False, "迅雷凭据未配置（需先扫码登录）"
    except Exception as exc:  # noqa: BLE001
        return False, f"读取凭据失败: {exc}"
    return True, "ok"


def verify() -> dict[str, Any]:
    """连通性 + 配额。"""
    return _load().verify()


def quota() -> dict[str, Any]:
    return _load().quota_info()


# --- 盘内检索（"先用里面已有的资源"）---

_cache: tuple[float, list[dict[str, Any]]] = (0.0, [])


def list_all(force: bool = False) -> list[dict[str, Any]]:
    """列出盘里**全部**文件（带 5 分钟缓存）。"""
    global _cache
    ts, data = _cache
    if not force and data and (time.time() - ts) < _CACHE_TTL:
        return data
    xt = _load()
    try:
        items = xt.list_all_files("", cred=_cred()) or []
    except Exception as exc:  # noqa: BLE001
        raise XunleiError(f"列盘失败: {type(exc).__name__}: {exc}") from exc
    _cache = (time.time(), items)
    return items


def find_existing(name: str, *, force: bool = False) -> dict[str, Any] | None:
    """按资源名在迅雷盘里找**已有**的条目。

    ⚠️ **必须搜深池**（`search_pool`），不能只搜根目录 ——
    实测根目录只有 9 个目录、0 个散文件，**真素材全在「最全文件」/「7️⃣9️⃣资源✨」的子目录里**。
    只搜根的话，除了那 9 个名字以外**什么都找不到**（实测踩过：
    「高性价比人生指南pdf」明明在盘里，却报"盘里没有"）。

    匹配口径与夸克那边一致：包含关系 + 目录优先 + 长度接近。
    """
    want = (name or "").strip()
    if len(want) < 2:
        return None
    items = search_pool(force=force)
    best, best_score = None, -1
    for it in items:
        fn = str(it.get("name") or "").strip()
        if not fn:
            continue
        if want not in fn and fn not in want:
            continue
        is_dir = str(it.get("kind")) == "drive#folder"
        # 名字含目标 + 目录优先 + 长度接近
        score = 50 + (30 if is_dir else 0) - abs(len(fn) - len(want))
        if score > best_score:
            best_score, best = score, it
    return best


#: 素材根目录 —— 红点把转存来的东西都放这两个下面
RESOURCE_ROOTS = ("最全文件", "7️⃣9️⃣资源✨")

_pool_cache: tuple[float, list[dict[str, Any]]] = (0.0, [])


def search_pool(force: bool = False) -> list[dict[str, Any]]:
    """**可搜索的条目池** = 根目录 + 各素材根目录的子项（5 分钟缓存）。

    比 `list_all()`（只有根）深一层，正好覆盖真素材所在的位置。
    """
    global _pool_cache
    ts, data = _pool_cache
    if not force and data and (time.time() - ts) < _CACHE_TTL:
        return data
    pool: list[dict[str, Any]] = list(list_all(force=force))
    for root in RESOURCE_ROOTS:
        hit = _find_in(list_all(force=force), root)
        if not hit:
            continue
        for it in list_dir(str(hit.get("id"))):
            it = dict(it)
            it["_from"] = root
            pool.append(it)
    _pool_cache = (time.time(), pool)
    return pool


def _find_in(items: list[dict[str, Any]], name: str) -> dict[str, Any] | None:
    """在给定清单里按名字精确/包含匹配一个条目。"""
    for it in items:
        if str(it.get("name") or "").strip() == name:
            return it
    for it in items:
        if name in str(it.get("name") or ""):
            return it
    return None


def list_dir(parent_id: str = "") -> list[dict[str, Any]]:
    """列某个目录的**直接子项**（翻页；`""` = 根）。

    ⚠️ 必须用 redian 的 `list_all_files`（翻页）而不是 `list_files`（只一页）——
    实测根目录原始 200 条里 197 条是**回收站残留**，单页只能看到 4 条活的，
    剩下 5 条永远看不见（红点源码里把这个坑写得很清楚）。
    """
    xt = _load()
    try:
        return xt.list_all_files(parent_id or "", cred=_cred()) or []
    except Exception as exc:  # noqa: BLE001
        raise XunleiError(f"列目录失败: {type(exc).__name__}: {exc}") from exc


def list_candidates(limit: int = 30, *, deep: bool = True) -> list[dict[str, Any]]:
    """列出盘里**可用作发布素材**的条目。

    Args:
        deep: True（默认）= 取 `search_pool()`（根 + 素材根的子项）。
            实测根目录只有 9 个目录、0 个散文件，而**真素材全在子目录里**
            （「最全文件」60+ 项）—— 只列根等于没得选。
    """
    if deep:
        pool = [x for x in search_pool() if x.get("_from")]
        if pool:
            return pool[:limit]
    roots = [x for x in list_all() if str(x.get("kind")) == "drive#folder"]
    return roots[:limit]


# --- 建链（带简介）---

def is_folder(file_id: str) -> bool:
    """这个 id 是不是目录。

    ⚠️ **查 `search_pool()` 不是 `list_all()`** —— 后者只有根目录，
    深池里的素材（「最全文件」下的那些）一律查不到，会被误判成"不是目录"，
    于是"复制进目录"永远走不到（实测踩过：目录也走了并链回退）。
    """
    for it in search_pool():
        if str(it.get("id")) == file_id:
            return str(it.get("kind")) == "drive#folder"
    return False


def _copy_into(intro_ids: list[str], folder_id: str) -> tuple[bool, str]:
    """把简介**复制进**素材目录。返回 (成功, 说明)。

    ⚠️ **必须整段包在 `_with_captcha_retry` 里**：captcha 与 `client_id`/`device_id`
    三者绑定且**会过期**，裸调 `_drive_headers(cred)` 过一会儿就报 `验证码无效`。
    redian 自己的 `share_files` / `list_all_files` 都包了，我们这几个补充接口也得包 ——
    否则表现是"用了几个小时后建链突然全失败"。

    ⚠️ **幂等**：目录里已经有同名文件就不再复制。
    迅雷的 `batchCopy` 撞名会生成 `简介(1).doc` —— 我们是**多轮投放**，
    同一目录会被反复分享，不挡的话简介会一轮一个副本堆起来。

    ⚠️ 复制是**写操作**，失败不能让整次建链垮掉 —— 由调用方回退。
    """
    xt = _load()
    try:
        cred = _cred()

        def _once() -> str:
            h = xt._drive_headers(xt._fresh_cred(cred))   # noqa: SLF001
            have = {str(x.get("name") or "") for x in _list_with(h, folder_id)}
            names = _name_map(h)
            # ⚠️ 比的是**文件名**不是 id —— `_list_with` 列回来的是目录里的文件名，
            #    拿 id 去比永远不命中，幂等就成了摆设。
            todo = [i for i in intro_ids if names.get(i, "") not in have]
            if not todo:
                return "已存在，跳过"
            xt._batch_copy(h, todo, folder_id)      # noqa: SLF001
            return ""

        return True, xt._with_captcha_retry(_once, cred)   # noqa: SLF001
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}"


def upload_file(local_path: str, *, parent_id: str, file_name: str | None = None,
                timeout: float = 120.0) -> dict[str, Any]:
    """上传本地文件到迅雷盘指定目录（**幂等**：同名已在目录里就跳过）。

    流程（2026-10-15 逆向 + 实测跑通）::

        1) ``POST /drive/v1/files`` body 带 ``upload_type: 2``（=UPLOAD_TYPE_FORM）
           → 返回 OSS 表单凭证 ``form.multi_parts`` + 新文件资源 ``file.id``
        2) ``POST {form.url}``（multipart/form-data：字段就是 multi_parts，外加 ``file``）→ 204

    ⚠️ 两个必须记住的点：
      · ``upload_type`` 必须是**整数** ``2``。传字符串一律报 ``upload type error``；
        ``1`` 是"按 URL 建"（会追着要 ``url``）、``4``/``5`` 直接 invalid。
      · 第二步**不要**带 drive 的鉴权头（``_drive_headers`` 那套），
        OSS 只认表单里的 ``Signature`` / ``policy``；带错了反而签名不匹配。
      · 与其它写操作一样包在 ``_with_captcha_retry`` 里 —— 裸调 drive headers
        过一会儿会撞 `验证码无效`。
    """
    import mimetypes

    import requests

    p = Path(local_path)
    if not p.is_file():
        raise XunleiError(f"要上传的文件不存在: {p}")
    data = p.read_bytes()
    size = len(data)
    name = file_name or p.name
    mime = mimetypes.guess_type(name)[0] or "application/octet-stream"

    xt = _load()
    cred = _cred()

    def _once() -> dict[str, Any]:
        h = xt._drive_headers(xt._fresh_cred(cred))          # noqa: SLF001
        for f in _list_with(h, parent_id):                   # 幂等：同名不重传
            if str(f.get("name") or "") == name:
                return {"id": str(f.get("id") or ""), "name": name,
                        "size": size, "skipped": True}
        r = requests.post(f"{xt._API}/drive/v1/files", headers=h, timeout=25, json={
            "name": name, "parent_id": parent_id, "size": size,
            "kind": "drive#file", "upload_type": 2})
        # ⚠️ **必须用 `xt._json(r)` 而不是 `r.json()`**：redian 的 `_json` 会把
        #    `captcha_invalid` 转成 `_CaptchaExpired` 抛出来，`_with_captcha_retry`
        #    才能接住、重铸 captcha、重跑一次。裸 `r.json()` 拿到的是一坨
        #    `{'error': 'captcha_invalid'}` 的 dict，外层只看到"建文件失败"，
        #    自愈**永远不会触发**（2026-10-16 实测：captcha 过期后上传一直失败，
        #    表面上像是"迅雷上传废了"）。
        j = xt._json(r)
        form = j.get("form") or {}
        mp = dict(form.get("multi_parts") or {})
        url = str(form.get("url") or "").rstrip("/")
        if not url or not mp:
            raise XunleiError(f"建文件失败: {str(j)[:160]}")
        up = requests.post(url, data=mp, files={"file": (name, data, mime)},
                           timeout=timeout)
        if up.status_code not in (200, 201, 204):
            raise XunleiError(f"表单上传失败 HTTP {up.status_code}: {up.text[:120]}")
        return {"id": str(((j.get("file") or {}).get("id")) or ""), "name": name,
                "size": size, "skipped": False}

    result = xt._with_captcha_retry(_once, cred)             # noqa: SLF001
    return dict(result or {})


# --- 删除（回收站）---

def _delete_with(h: dict, file_id: str, timeout: float = 30.0) -> None:
    """用**已有 headers** 删一个文件（内部用，避免为每个 id 重复签发凭据）。"""
    import requests
    xt = _load()
    r = requests.delete(f"{xt._API}/drive/v1/files/{file_id}", headers=h, timeout=timeout)
    if r.status_code in (200, 204):
        return
    body = r.text[:200]
    # ⚠️ 先过 `xt._json`：它把 `captcha_invalid` 转成 `_CaptchaExpired` 抛出来，
    #    `_with_captcha_retry` 才能续签重试。**这里是捕获前的唯一机会** ——
    #    少了这行，captcha 一过期删除就永久失败（2026-10-16 实测撞到）。
    xt._json(r)                                              # noqa: SLF001
    # ⚠️ 不存在**视作成功**：`_with_captcha_retry` 是把整个 `_once` 重跑一遍的，
    #    上一轮已经删掉的 id 会被再删一次 —— 若这里抛错，重试就永远卡在
    #    "已删掉的那个"上，明明成功也报失败。
    if r.status_code == 404 or "file_not_found" in body:
        return
    raise XunleiError(f"删除失败 HTTP {r.status_code}: {body}")


def delete_file(file_id: str, *, timeout: float = 30.0) -> dict[str, Any]:
    """把迅雷盘里的一个文件**移入回收站**（不是彻底删除）。

    原语（2026-10-16 从 redian 的 `trash_files` 移植，本仓实测跑通）::

        DELETE {_API}/drive/v1/files/{file_id}   → 成功回 ``{}``

    ⚠️ 三个真的踩过的坑：

      · **`/drive/v1/files/trash` 不是删除接口** —— `POST` 回 501、`DELETE` 回
        ``file_not_found``；正解是**路径里带 id** 的 ``DELETE /drive/v1/files/{id}``。
      · **没有批量接口** —— 只能逐个删，所以本函数只收一个 id（批量见 `delete_many`）。
      · **必须包 `_with_captcha_retry`** —— 裸调必撞 ``captcha_invalid``（error_code=9）。
        这曾经被误读成"迅雷没有可用的删除原语"，于是「去引流」长期降级为跳过 ——
        真因只是没走 captcha 自愈。

    ⚠️ 顺带记住：`upload_file` 是**幂等**的（同名直接 ``skipped``），所以
    "换简介图"必须**先删后传** —— 不删的话新图根本进不去，而调用方以为传成功了。
    """
    xt = _load()
    cred = _cred()

    def _once() -> dict[str, Any]:
        h = xt._drive_headers(xt._fresh_cred(cred))          # noqa: SLF001
        _delete_with(h, file_id, timeout)
        return {"id": file_id, "deleted": True}

    return dict(xt._with_captcha_retry(_once, cred) or {})   # noqa: SLF001


def delete_many(file_ids: list[str], *, gap: float = 0.0) -> dict[str, Any]:
    """逐个删除（迅雷没有批量删除）。**不抛异常**，把失败列出来。

    返回 ``{"deleted": [...], "failed": [{"id": ..., "error": ...}]}``。
    """
    deleted: list[str] = []
    failed: list[dict[str, str]] = []
    for i, fid in enumerate(file_ids):
        try:
            delete_file(fid)
            deleted.append(fid)
        except Exception as exc:  # noqa: BLE001
            failed.append({"id": fid, "error": f"{type(exc).__name__}: {exc}"})
        if gap and i < len(file_ids) - 1:
            time.sleep(gap)
    return {"deleted": deleted, "failed": failed}


def delete_by_name(name: str, *, parent_id: str) -> dict[str, Any]:
    """删掉目录里**所有**叫 ``name`` 的文件（同一个凭据会话里先列后删）。

    换简介图用这个最省事：目录里可能因为历史原因同时躺着新图和旧图
    （百度那边就发生过"同名被自动改名"，一份变两份），一次清干净再传。
    返回 ``{"name": ..., "deleted": [id, ...]}``。
    """
    xt = _load()
    cred = _cred()
    removed: list[str] = []

    def _once() -> list[str]:
        h = xt._drive_headers(xt._fresh_cred(cred))          # noqa: SLF001
        ids = [str(f.get("id") or "") for f in _list_with(h, parent_id)
               if str(f.get("name") or "") == name and f.get("id")]
        for fid in ids:
            _delete_with(h, fid)
            removed.append(fid)
        return ids

    xt._with_captcha_retry(_once, cred)                      # noqa: SLF001
    return {"name": name, "deleted": removed}


def _list_with(h: dict, folder_id: str) -> list[dict[str, Any]]:
    """用**已有 headers** 列目录（避免为一次存在性检查重新签发凭据）。"""
    import requests
    xt = _load()
    try:
        d = xt._json(requests.get(f"{xt._API}/drive/v1/files", headers=h, timeout=30,
                                  params={"parent_id": folder_id, "limit": "200"}))
    except Exception:  # noqa: BLE001
        return []
    return [f for f in (d.get("files") or []) if not f.get("trashed")]


def _intro_dir(h: dict) -> str:
    """简介目录的 id（找不到返回空）。

    ⚠️ **先查 `list_all()`（已翻页）再直连** —— 直接 `_list_with(h, "")` 只发一页，
    根目录原始 200 条里 197 条是回收站残留，简介目录**未必落在第一页里**。
    """
    name = _intro_dir_name()
    if not name:
        return ""
    for x in list_all():
        if str(x.get("kind")) == "drive#folder" and \
                str(x.get("name") or "").strip() == name:
            return str(x.get("id") or "")
    for x in _list_with(h, ""):
        if str(x.get("kind")) == "drive#folder" and \
                str(x.get("name") or "").strip() == name:
            return str(x.get("id") or "")
    return ""


def _intro_dir_name() -> str:
    """配置里的简介目录名（读不到返回空）。

    ⚠️ 原实现读 `config.settings.get_settings()` —— 但 qqqindao 仓库**没有**这个模块
    （没有 `config/settings.py`），导致简介功能**静默失效**（永远返回空 → 不带简介）。
    改为读环境变量 `PAN_INTRO_XUNLEI_DIR`，与其他盘的口径一致。
    """
    try:
        return _env_str("PAN_INTRO_XUNLEI_DIR", "").strip()
    except Exception:  # noqa: BLE001
        return ""


def _name_map(h: dict) -> dict[str, str]:
    """简介目录内：id → 文件名（只为幂等判重服务）。"""
    did = _intro_dir(h)
    if not did:
        return {}
    return {str(y["id"]): str(y.get("name") or "")
            for y in _list_with(h, did) if y.get("id")}


def share_existing(file_ids: list[str], *, with_intro: bool = True,
                   copy_intro: bool = True, expire_days: str = "7") -> dict[str, Any]:
    """把盘里已有的条目 + 简介，建成本方分享链。

    Args:
        copy_intro: True（默认，需求方口径）= 把简介**复制进**素材目录再分享目录；
            False 或复制失败 = **回退**为把简介并进分享清单。
            ⚠️ 两种情况都**带上了简介**，区别只是它在分享里的位置 ——
            "复制失败就不带简介"是静默降级，不做。
    """
    xt = _load()
    ids = list(file_ids)
    steps: list[str] = [f"素材 {len(ids)} 项"]
    if with_intro:
        intro_ids = _intro_ids()
        if not intro_ids:
            # ⚠️ **不建链，直接失败**。需求方口径是「发出去的资源也都需要带着简介」——
            #    取不到简介还把帖子发出去，等于**静默地发了条不合规的帖子**，
            #    发出去就收不回来了。宁可少发一条。（本仓母题：别让"没做到"和"做到了"长得一样。）
            steps.append("⛔ 简介取不到（目录不存在 / 凭据故障）—— 按口径不带简介不发")
            return {"status": "failed",
                    "message": "简介取不到，本次不建链（需求方口径：发布的资源必须带简介）",
                    "share_url": "", "steps": steps}
        if copy_intro and len(ids) == 1 and is_folder(ids[0]):
            ok, note = _copy_into(intro_ids, ids[0])
            if ok:
                steps.append(f"简介 {len(intro_ids)} 个文件在素材目录内"
                             + (f"（{note}）" if note else "（已复制）"))
            else:
                ids.extend(intro_ids)
                steps.append(f"⚠️ 简介复制失败（{note}），回退为并进分享清单")
        else:
            ids.extend(intro_ids)
            steps.append(f"并进简介 {len(intro_ids)} 个文件"
                         "（素材不是单个目录，无处可复制）")
    if not ids:
        return {"status": "failed", "message": "没有可分享的条目", "share_url": ""}
    try:
        out = xt.share_files(ids, expiration_days=expire_days, cred=_cred())
    except Exception as exc:  # noqa: BLE001
        return {"status": "failed",
                "message": f"{type(exc).__name__}: {exc}", "share_url": ""}
    out = dict(out or {})
    out["steps"] = steps
    return out


#: 找简介目录时最多翻几页（每页 200 条 ⇒ 6 万条目）。
#: 实测 2026-10-20 盘根有 8000+ 条、「监控简介」在第 600 条左右 —— 40 页够用，
#: 留 80 页的余量；真翻到底（没有 `next_page_token`）会提前退出，不会白跑。
_INTRO_MAX_PAGES = 80


def _paged_intro_ids(xt: Any, h: dict[str, Any], intro_dir: str) -> list[str]:
    """在盘根目录**翻页**找 ``intro_dir``，再列出里面的文件 id。

    ⚠️ 为什么必须自己实现：redian 的 `_intro_file_ids` 只请求**第一页**
    （`limit=200`，不看 `next_page_token`）。迅雷盘根一直在涨资源，
    而目录排序是"数字前缀在前、中文在后"——2026-10-19 起「监控简介」
    被挤到**第 600 条左右**，于是它永远落在第一页之外：

        `_intro_file_ids` → [] → `bring_and_share` 判"简介取不到" → 不建链

    症状极隐蔽：**迅雷整圈素材 100% 建链失败**（10-20 那轮 89 个全挂），
    日志只写"简介取不到"，看着像凭据坏了，实际目录好好地在第 3 页。
    代价是一轮凭空少 5 条素材（三盘 15 → 10），投放成功率从 10/10 掉到 5/10。

    找不到返回空表（不抛）—— 与 `_intro_file_ids` 的约定一致。
    """
    want = (intro_dir or "").strip().strip("/")
    if not want:
        return []
    token = ""
    for _page in range(_INTRO_MAX_PAGES):
        params: dict[str, str] = {"parent_id": "", "limit": "200"}
        if token:
            params["page_token"] = token
        try:
            top = xt._json(requests.get(f"{xt._API}/drive/v1/files", headers=h,  # noqa: SLF001
                                        timeout=60, params=params))
        except Exception:  # noqa: BLE001
            return []
        files = top.get("files") or []
        for x in files:
            if str(x.get("kind")) != "drive#folder":
                continue
            if str(x.get("name") or "").strip() != want:
                continue
            try:
                inner = xt._json(requests.get(          # noqa: SLF001
                    f"{xt._API}/drive/v1/files", headers=h, timeout=60,
                    params={"parent_id": str(x.get("id")), "limit": "200"}))
            except Exception:  # noqa: BLE001
                return []
            return [str(y["id"]) for y in (inner.get("files") or [])
                    if str(y.get("kind")) != "drive#folder" and y.get("id")]
        token = str(top.get("next_page_token") or "")
        if not token or not files:
            break
    return []


def _intro_ids() -> list[str]:
    """取简介目录里的文件 id（拿不到返回空，不抛）。

    ⚠️ **不能裸调 `_drive_headers`**：captcha 会过期，裸调报 `验证码无效` 后
    `_intro_file_ids` 会**吞掉异常返回空表** —— 上层看到的是
    "简介目录没找到，本次不带简介"，于是**每一条帖子都静默地丢了简介**
    而没人知道。包一层 `_with_captcha_retry` 才能真的区分
    "简介目录不存在"和"这次是环境故障"。

    ⚠️ 2026-10-20：改走 `_paged_intro_ids`（翻页）。`_intro_file_ids` 只看第一页，
    简介目录一旦被新资源挤出前 200 条就永远找不到 —— 见那个函数的说明。
    """
    xt = _load()
    try:
        intro_dir = _env_str("PAN_INTRO_XUNLEI_DIR", "").strip()
    except Exception:  # noqa: BLE001
        intro_dir = ""
    if not intro_dir:
        return []
    try:
        cred = _cred()

        def _once() -> list[str]:
            h = xt._drive_headers(xt._fresh_cred(cred))    # noqa: SLF001
            return _paged_intro_ids(xt, h, intro_dir)

        return xt._with_captcha_retry(_once, cred)     # noqa: SLF001
    except Exception:  # noqa: BLE001
        return []


@dataclass(slots=True)
class XunleiShareResult:
    """一次迅雷建链的结果。"""

    ok: bool
    share_url: str = ""
    code: str = ""
    resource: str = ""
    reused: bool = True
    reason: str = ""
    steps: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "share_url": self.share_url, "code": self.code,
                "resource": self.resource, "reused": self.reused,
                "reason": self.reason, "steps": self.steps}


def share_item(item: dict[str, Any], *, with_intro: bool = True) -> XunleiShareResult:
    """给一个**已经定位到**的条目建链。

    与 `bring_and_share` 的区别：**不再按名重新匹配**。
    批量投放时素材是从 `list_candidates()` 里逐条拿的，若再按名回搜一遍，
    `find_existing` 的"包含 + 长度接近"可能命中**另一个**条目 ——
    于是就出现"列出来的是 A，分享出去的却是 B"。
    """
    res = XunleiShareResult(ok=False, resource=str(item.get("name") or ""))
    if not item.get("id"):
        res.reason = "条目没有 id"
        return res
    res.steps.append(f"命中「{item.get('name')}」")
    out = share_existing([str(item.get("id"))], with_intro=with_intro)
    res.steps.extend(out.get("steps") or [])
    if out.get("status") == "ok" and out.get("share_url"):
        res.ok = True
        res.share_url = str(out["share_url"])
        res.code = str(out.get("code") or "")
    else:
        res.reason = str(out.get("message") or "建链失败")
    return res


def bring_and_share(resource_name: str, *, with_intro: bool = True) -> XunleiShareResult:
    """给一个资源名 → 在迅雷盘里找到它 → 建我方分享链。

    **不转存** —— 需求方明确"先用里面已有的资源"（该盘只剩 0.4 TB）。
    """
    res = XunleiShareResult(ok=False, resource=resource_name)
    ok, why = available()
    if not ok:
        res.reason = why
        return res
    hit = find_existing(resource_name)
    if not hit:
        res.reason = f"盘里没有「{resource_name}」"
        res.steps.append("未找到，未转存（本渠道按需求方口径只用已有资源）")
        return res
    return share_item(hit, with_intro=with_intro)
