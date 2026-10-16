"""网盘资源目录的「去引流 + 加简介」通用清理器（Layer 2）。

不绑定任何具体网盘：调用方传一个满足 `PanCleanClient` 协议的适配器
（夸克 / 百度 / 迅雷各一个），本模块只做**判定 + 编排**：

    * 列出目录条目 → 用 `promo.py` 判引流
    * 强模式且非受保护 → 删除（dry_run 时只记录不执行）
    * 我们的简介未在场 → 复制进目录（dry_run 时只记录不执行）

⚠️ 这是**唯一会动盘上文件**的能力，默认 `dry_run=True`：先出清单、人工确认，
再翻 `PUBLISH_CLEAN_DRYRUN=false` 真正执行。

⚠️ 各适配器负责把盘自己的条目形状**归一化**成 `{fid, file_name, size, dir}`：
    · `fid` 是该盘的条目标识（夸克 fid / 百度 path / 迅雷 id），也是删除/复制的入参；
    · `dir` = 是否为目录（目录永不参与删除判据）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol

from qqdrive.core.config import _env_str
from qqdrive.services.promo import PROTECT_NAMES, find_promo_items


class PanCleanClient(Protocol):
    """一个网盘目录的清理适配器（删 / 拷 / 列 / 取简介）。"""

    #: 我们的简介条目（{fid, file_name, size}），由适配器按配置目录现取。
    @property
    def intro_items(self) -> list[dict[str, Any]]: ...

    def list_dir(self, fid: str) -> list[dict[str, Any]]: ...

    def delete_files(self, ids: list[str], *, dry_run: bool) -> int:
        """删除给定 id（fid 或 path）。dry_run=True 时返回 0、不执行。

        ⚠️ **失败必须抛**，不要吞成返回 0 —— 静默的 0 在日志里是
        "已删除 0 个"，分不清是"没删成"还是"本来就没有"（2026-10-16 血的教训）。
        """

    def copy_into(self, src_items: list[dict[str, Any]], dest: str, *,
                  dry_run: bool) -> list[str]:
        """把源条目复制进 dest。dry_run=True 时返回源 id 列表、不执行。

        ⚠️ 同上：失败必须抛。另外**不支持盘内复制的盘**见 `copy_supported`。
        """

    #: 该盘支不支持「往目录里复制文件」。百度**不支持**（`opera=copy`
    #: 路由不可用，2026-10-10 redian 实测 6 种参数形态全 errno=2），
    #: 它的简介走另一条路：**建链时并进分享**（`share/pset` 多路径）。
    #: 不设 / True = 支持（夸克、迅雷）。
    copy_supported: bool

    #: `copy_supported=False` 时给人看的原因（进日志）。
    copy_note: str


@dataclass
class CleanIntroReport:
    """一次 `clean_and_intro` 的结果（dry-run 也填，方便人工核对）。"""
    dir_fid: str
    dry_run: bool = True
    deleted: list[str] = field(default_factory=list)           # 已删/将删 的 id
    deleted_names: list[str] = field(default_factory=list)
    copied: list[str] = field(default_factory=list)            # 已拷/将拷 的源 id
    copied_names: list[str] = field(default_factory=list)
    actions: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {"dir_fid": self.dir_fid, "dry_run": self.dry_run,
                "deleted": self.deleted, "deleted_names": self.deleted_names,
                "copied": self.copied, "copied_names": self.copied_names,
                "actions": self.actions}


def _id_of(item: dict[str, Any]) -> str:
    return str(item.get("fid") or item.get("path") or item.get("id") or "")


def _name_of(item: dict[str, Any]) -> str:
    return str(item.get("file_name") or item.get("name") or "")


def clean_and_intro(dir_fid: str, *, client: PanCleanClient,
                    protected: set[str] | None = None,
                    dry_run: bool = True,
                    log: Any = None) -> CleanIntroReport:
    """清理一个资源目录里的引流并把简介放进去。

    Args:
        dir_fid: 目标目录标识（夸克 fid / 百度 path / 迅雷 id）。
        client: 满足 `PanCleanClient` 的适配器。
        protected: 受保护文件名集合（除兜底 `PROTECT_NAMES` 外，调用方应传入
            我们简介的文件名，确保它们永不进删除名单）。
        dry_run: True（默认）= 只记录、不执行任何破坏性操作。

    ⚠️ 列目录 / 删 / 拷 任意一步炸了，都**只记进 actions、不抛** ——
    清理是发布的前置美化，不能因为它翻车就让整条资源发不出去。
    """
    log = log or (lambda _m: None)
    rep = CleanIntroReport(dir_fid=dir_fid, dry_run=dry_run)
    prot = set(PROTECT_NAMES) | (protected or set())
    intro_items = list(client.intro_items)
    prot |= {_name_of(i) for i in intro_items}

    try:
        items = client.list_dir(dir_fid)
    except Exception as exc:                       # noqa: BLE001
        rep.actions.append(f"⚠️ 列目录失败，跳过清理: {str(exc)[:80]}")
        return rep

    # --- 1) 删引流：强模式且不在受保护名单里 ---
    promo = find_promo_items(items, protected=prot)
    strong = promo["strong"]
    if strong:
        fids = [_id_of(i) for i in strong]
        names = [_name_of(i) for i in strong]
        if dry_run:
            rep.actions.append(f"[dry-run] 将删除 {len(fids)} 个引流文件: {names}")
            rep.deleted = fids
            rep.deleted_names = names
        else:
            try:
                n = client.delete_files(fids, dry_run=False)
                rep.deleted = fids[:n]
                rep.deleted_names = names[:n]
                rep.actions.append(f"已删除 {n} 个引流文件: {names[:n]}")
            except Exception as exc:               # noqa: BLE001
                rep.actions.append(f"⚠️ 删除引流失败: {str(exc)[:80]}")
    else:
        rep.actions.append("无强模式引流文件")

    # --- 2) 写简介：目录里还没有（按文件名判重，避免一轮一个 简介(N).doc）---
    if not intro_items:
        rep.actions.append("未配置简介目录，跳过写入")
    else:
        present = {_name_of(i) for i in items}
        need = [it for it in intro_items if _name_of(it) not in present]
        if not need:
            rep.actions.append("简介已在目录内，免复制")
        elif not getattr(client, "copy_supported", True):
            # 该盘没有盘内复制原语（百度）—— 不硬调一个注定失败的接口，
            # 把原因写清楚，简介由建链时并进分享（见 BaiduOwnSource.pool）。
            rep.actions.append(
                f"简介不入目录（{getattr(client, 'copy_note', '该盘不支持盘内复制')}），"
                f"改由建链时并进分享")
        elif dry_run:
            rep.actions.append(f"[dry-run] 将复制 {len(need)} 个简介文件进目录")
            rep.copied = [_id_of(i) for i in need]
            rep.copied_names = [_name_of(i) for i in need]
        else:
            try:
                landed = client.copy_into(need, dir_fid, dry_run=False)
                rep.copied = landed
                rep.copied_names = [_name_of(i) for i in need]
                rep.actions.append(f"已复制 {len(landed)} 个简介文件")
            except Exception as exc:               # noqa: BLE001
                rep.actions.append(f"⚠️ 复制简介失败: {str(exc)[:80]}")
    return rep


# --------------------------------------------------------------------------
# 适配器：夸克
# --------------------------------------------------------------------------

class QuarkCleanClient:
    """夸克盘的 `PanCleanClient` 适配器。"""

    def __init__(self, quark: Any, intro_dir: str = "") -> None:
        self._q = quark
        self._intro_dir = (intro_dir or "").strip()
        self._intro_cache: list[dict[str, Any]] | None = None

    @property
    def intro_items(self) -> list[dict[str, Any]]:
        if self._intro_cache is None:
            self._intro_cache = self._resolve_intro()
        return self._intro_cache

    def _resolve_intro(self) -> list[dict[str, Any]]:
        if not self._intro_dir:
            return []
        try:
            hits = self._q.search(self._intro_dir, size=20)
        except Exception:                          # noqa: BLE001
            return []
        fid = ""
        for h in hits:
            if h.get("file_type") == 0 and str(h.get("file_name") or "") == self._intro_dir:
                fid = str(h.get("fid") or "")
                break
        if not fid:
            return []
        try:
            files = self._q.list_dir(fid)
        except Exception:                          # noqa: BLE001
            return []
        return [{"fid": str(f.get("fid")), "file_name": str(f.get("file_name") or ""),
                 "size": int(f.get("size") or 0)}
                for f in files if f.get("file_type") != 0]

    def list_dir(self, fid: str) -> list[dict[str, Any]]:
        raw = self._q.list_dir(fid)
        return [{"fid": str(i.get("fid")), "file_name": str(i.get("file_name") or ""),
                 "size": int(i.get("size") or 0), "dir": i.get("file_type") == 0}
                for i in raw]

    def delete_files(self, ids: list[str], *, dry_run: bool) -> int:
        if dry_run or not ids:
            return 0
        return self._q.delete_files(ids)

    def copy_into(self, src_items: list[dict[str, Any]], dest: str, *,
                  dry_run: bool) -> list[str]:
        if dry_run or not src_items:
            return [_id_of(i) for i in src_items]
        return self._q.copy_into(src_items, dest)


# --------------------------------------------------------------------------
# 适配器：百度（盘内按 *路径* 操作，fid 实为 path）
# --------------------------------------------------------------------------

class BaiduCleanClient:
    """百度盘的 `PanCleanClient` 适配器（list/copy/delete 委托给 redian 客户端）。"""

    #: 百度**没有**可用的盘内复制原语：`/api/filemanager?opera=copy`
    #: 路由不可用（2026-10-10 redian 实测：6 种参数形态一律 `errno=2`，
    #: 且同一接口 `opera=list` 同样 `errno=2` ⇒ 是路由问题不是参数问题；
    #: 自转存也被百度挡：`errno=2 文件已存在`）。
    #: ⇒ 简介走 redian 同款另一条路：**建链时并进分享**（`share/pset`
    #: 多路径，2026-10-16 混合 path_list 实测通过：资源目录 + 4 个简介文件
    #: 建链成功，分享页元数据确认 5 项全在内）。见 `BaiduOwnSource.pool`。
    copy_supported = False
    copy_note = "百度盘内复制路由不可用（errno=2，2026-10-10 实测）"

    def __init__(self, baidu: Any, intro_dir: str = "") -> None:
        self._b = baidu
        self._intro_dir = (intro_dir or "").strip()
        self._intro_cache: list[dict[str, Any]] | None = None

    @property
    def intro_dir_path(self) -> str:
        """简介目录的**绝对路径**（解析失败返回空）。

        给取材层用：简介目录本身和它里面的文件都**不是资源**
        （`监控简介` 能通过 `looks_like_resource`，百度还会下探出简介文件）。
        """
        return self._resolve_intro_path()

    @property
    def intro_items(self) -> list[dict[str, Any]]:
        if self._intro_cache is None:
            self._intro_cache = self._resolve_intro()
        return self._intro_cache

    def _resolve_intro_path(self) -> str:
        """把配置里的目录**名**解析成百度要的**绝对路径**。

        ⚠️ 百度 `list_dir` 只认绝对路径（`/监控简介`），不认裸目录名 ——
        而 `.env` 的口径是「盘内目录名，不是路径」（与夸克/迅雷一致）。
        不解析的话 `list_dir("监控简介")` 会失败 → 返回空 → 简介静默丢失
        （实测 2026-10-15：三盘里只有百度解析为空，就是栽在这）。
        已配绝对路径（以 `/` 开头）则原样返回，兼容手工写法。
        """
        name = self._intro_dir
        if name.startswith("/"):
            return name
        try:
            root = self._b.list_dir("/")
        except Exception:                          # noqa: BLE001
            return ""
        for it in root:
            if not it.get("isdir"):
                continue
            if str(it.get("server_filename") or it.get("name") or "") == name:
                return str(it.get("path") or "")
        return ""

    def _resolve_intro(self) -> list[dict[str, Any]]:
        if not self._intro_dir:
            return []
        path = self._resolve_intro_path()
        if not path:
            return []
        try:
            files = self._b.list_dir(path)
        except Exception:                          # noqa: BLE001
            return []
        return [{"fid": str(f.get("path") or ""),
                 "file_name": str(f.get("server_filename") or f.get("name") or ""),
                 "size": int(f.get("size") or 0)}
                for f in files if not f.get("isdir")]

    def list_dir(self, fid: str) -> list[dict[str, Any]]:
        # fid 实为目录 path
        raw = self._b.list_dir(fid)
        return [{"fid": str(i.get("path") or ""),
                 "file_name": str(i.get("server_filename") or i.get("name") or ""),
                 "size": int(i.get("size") or 0), "dir": bool(i.get("isdir"))}
                for i in raw]

    def delete_files(self, ids: list[str], *, dry_run: bool) -> int:
        if dry_run or not ids:
            return 0
        # ⚠️ 不吞异常：删失败必须往上抛，让 clean_and_intro 记「⚠️ 删除引流失败」。
        #    原来这里 catch 后 return 0，日志只显示"已删除 0 个"——
        #    分不清是没删成还是本来就没有（2026-10-16 修）。
        return self._b._base.delete_paths(ids)   # noqa: SLF001

    def copy_into(self, src_items: list[dict[str, Any]], dest: str, *,
                  dry_run: bool) -> list[str]:
        if dry_run or not src_items:
            return [_id_of(i) for i in src_items]
        # 百度走不到这里（copy_supported=False，clean_and_intro 会跳过）；
        # 真被调到就让底层错飞出来，不假装成功。
        src_paths = [_id_of(i) for i in src_items]
        self._b._base.copy_into(dest, src_paths)  # noqa: SLF001
        return src_paths


# --------------------------------------------------------------------------
# 适配器：迅雷（复制 + 删除都有原语；删除默认仍保持关闭，见下）
# --------------------------------------------------------------------------

class XunleiCleanClient:
    """迅雷盘的 `PanCleanClient` 适配器。

    ⚠️ 2026-10-16 更正：迅雷**有**可用的删除原语 ——
    `DELETE /drive/v1/files/{id}`（见 `xunlei.delete_file`，从 redian `trash_files`
    移植并实测跑通）。此前"没有删除原语"的判断是错的：当时裸调撞 `captcha_invalid`
    就误以为接口不存在，真因只是没走 captcha 自愈。

    但**本适配器仍把「删引流」保持为跳过**（`delete_files` 返回 0）：
    原语只是"能删"，而"该不该删"是需要单独评审的口径（误删代价不可逆）。
    要启用时把 `delete_files` 接到 `xunlei.delete_many` 即可，**别顺手开**。

    简介复制复用 qqqindao 已有的 `xunlei._copy_into`（已按需求方口径实现）。
    """

    def __init__(self, intro_dir: str = "") -> None:
        self._intro_dir = (intro_dir or "").strip()
        self._intro_cache: list[dict[str, Any]] | None = None

    @property
    def intro_items(self) -> list[dict[str, Any]]:
        if self._intro_cache is None:
            self._intro_cache = self._resolve_intro()
        return self._intro_cache

    def _resolve_intro(self) -> list[dict[str, Any]]:
        # 简介 id 列表由 xunlei._intro_ids() 现取（已修复为读环境变量）。
        from qqdrive.services import xunlei as xl
        ids = xl._intro_ids()                       # noqa: SLF001
        # ⚠️ 必须拿**真实文件名**：`clean_and_intro` 是按名字判重的，
        #    用 `简介(<id>)` 这种占位名永远匹配不上目录里的真实文件 ⇒
        #    每轮都以为"简介还没进目录" ⇒ **一轮复制一份**，目录里堆满副本。
        names: dict[str, str] = {}
        try:
            xt = xl._load()
            h = xt._drive_headers(xt._fresh_cred(xl._cred()))   # noqa: SLF001
            names = xl._name_map(h)                             # noqa: SLF001
        except Exception:                                       # noqa: BLE001
            names = {}                                  # 取不到就退回占位名，不致命
        return [{"fid": str(i), "file_name": names.get(str(i), f"简介({i})"),
                 "size": 0}
                for i in ids]

    def list_dir(self, fid: str) -> list[dict[str, Any]]:
        from qqdrive.services import xunlei as xl
        items = xl._list_with(xl._drive_headers(xl._fresh_cred(xl._cred())), fid)  # noqa: SLF001
        return [{"fid": str(i.get("id") or ""),
                 "file_name": str(i.get("name") or ""),
                 "size": int(i.get("size") or 0),
                 "dir": str(i.get("kind")) == "drive#folder"}
                for i in items]

    def delete_files(self, ids: list[str], *, dry_run: bool) -> int:
        # 原语已有（xunlei.delete_many），但"该不该删"是单独的口径决策 ⇒ 保持跳过。
        # 启用方式：return len(xl.delete_many(list(ids))["deleted"]) —— 见类注释。
        return 0

    def copy_into(self, src_items: list[dict[str, Any]], dest: str, *,
                  dry_run: bool) -> list[str]:
        if dry_run or not src_items:
            return [_id_of(i) for i in src_items]
        from qqdrive.services import xunlei as xl
        ids = [_id_of(i) for i in src_items]
        ok, note = xl._copy_into(ids, dest)        # noqa: SLF001
        # ⚠️ 失败必须抛且**带上 note**：原来 `return []` 静默吞掉，
        #    日志只显示"已复制 0 个简介文件"，看不出是批量复制撞了验证码
        #    还是别的（2026-10-16 修）。
        if not ok:
            raise RuntimeError(f"迅雷批量复制简介失败: {note or '未知原因'}")
        return ids


def make_clean_client(pan: str, *, quark=None, baidu=None, intro_dir: str = ""):
    """按网盘类型造一个 `PanCleanClient`。

    ⚠️ 简介目录名统一从环境变量读（见各 `PAN_INTRO_<PAN>_DIR`），
    不再依赖不存在的 `config.settings.get_settings()`。
    """
    if pan == "quark":
        return QuarkCleanClient(quark, intro_dir or _env_str("PAN_INTRO_QUARK_DIR", ""))
    if pan == "baidu":
        return BaiduCleanClient(baidu, intro_dir or _env_str("PAN_INTRO_BAIDU_DIR", ""))
    if pan == "xunlei":
        return XunleiCleanClient(intro_dir or _env_str("PAN_INTRO_XUNLEI_DIR", ""))
    raise ValueError(f"不支持的网盘类型: {pan}")
