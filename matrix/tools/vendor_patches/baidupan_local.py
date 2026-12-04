"""vendor/baidupan_transfer.py 的追加补丁:本仓新增的模块级帮手 + BaiduPanClient 门面。

★ 2026-10-25 从旧 pyc 反汇编 + 旧会话记录逐字还原,固化为追加补丁。
  (2026-10-25 教训:这批代码原是手打追加,一次重抽把它洗掉 ⇒ 冒烟当场 AttributeError。)

为什么走追加补丁而不是抽取替换规则:规则串里再嵌三连引号的 docstring 是转义地狱
(实测把抽取脚本的字符串边界搞坏了)。本文件是**合法 Python**,可单独 pyflakes,
抽取脚本在规则跑完后原样追加到 vendor/baidupan_transfer.py 尾部;
方法在文件尾部**挂载**到类上(import 时执行,调用点无感)。

清单(全部为本仓新增,上游没有):
  - `_is_dir_flag`         isdir 字符串陷阱("0" 是真值!)
  - `_share_list_error`    share/list 错误码翻译(-21/105/-9 => 分享已失效)
  - `quota_info`           配额门(SVIP 过期超额 => 整个账号的写能力被锁)
  - `BaiduPanClient._share_list_root`  列分享根(root=1)
  - `BaiduPanClient._share_list`       列分享内子目录(分页跟到列完)
  - `BaiduPanClient.walk_share`        递归展开分享里的文件(判重的锚)
  - `BaiduPanClient.list_share_files`  只看分享里有什么(只读门面)
"""
from .baidupan_transfer import PAN_API, BaiduPanClient, BaiduPanError


def _is_dir_flag(v) -> bool:
    """`isdir` 判真。★ 百度 `share/list` 回的是**字符串** `"0"`/`"1"`,
而 `bool("0")` 是 `True` —— 直接 `bool()` 会把每个文件都当目录,
递归下来一个文件都收不到(而且是静默的:不报错,清单为空)。
    """
    if isinstance(v, str):
        return v.strip().lower() in ("1", "true", "yes")
    return bool(v)


def _share_list_error(errno, dir_path: str = "") -> str:
    """`share/list` 的错误码翻译成**下游认得出**的措辞。

    ★ 2026-10-19 实测(#36):分享已过期时 `share/list` 回 `errno=-21`,
      原样抛出去是"列分享根失败(errno=-21)" —— 里面没有"失效"二字,
      下游 `is_dead_link` 认不出 ⇒ 记 `failed` ⇒ 每轮重试一条永远做不成的链。
      这与 `_verify` 的 `105` 是同一族:"同一个数字/措辞,上游知道含义,
      下游不知道" ⇒ 判词接不到信号(第 5 条纪律)。
    """
    if errno in (-21, 105, -9):
        return f"分享已失效(errno={errno}):分享已过期或不存在,重试无意义"
    return f"列分享目录失败(errno={errno} {dir_path})"


def quota_info(cookie: str, timeout: float = 30.0) -> dict:
    """★ 本仓新增(2026-10-19):查百度盘配额。**转存前必须先看这个**。

    为什么:2026-10-19 实测 POST /pipeline/bridge 连打两条**0 字节目录**的分享,
    全部回 errno=-32 剩余空间不足。查 /api/quota 才看清真相:
    total=5.10TB used=4.74TB expire=true —— SVIP **已过期**,
    空间降级到 2TB 后账号处于**超额**状态,百度一律拒绝转存(哪怕目标只有 0 字节)。
    => 这不是"这条链坏了",是**整个账号的写能力被锁**。不知道这件事的后果:
    队列里每条链都被记一次 failed,试满 pan_retry_max 次后转 skipped ——
    等续费之后,那些其实完好的链**已经被系统自己判死了**。

    返回 {"ok","total","used","left","expire","blocked","reason"};
    blocked=True 表示"现在别转存"。
    """
    from .baidupan_transfer import PAN_API as _PAN_API, BaiduPanClient as _C

    try:
        c = _C(cookie=cookie)
        j = c._browser().get(f"{_PAN_API}/api/quota",
                             params={"checkfree": 1, "checkexpire": 1},
                             timeout=timeout).json()
        if j.get("errno") not in (0, None):
            return {"ok": False, "blocked": False,
                    "reason": f"查配额失败(errno={j.get('errno')})"}
        total = int(j.get("total") or 0)
        used = int(j.get("used") or 0)
        expire = bool(j.get("expire"))
        left = max(0, total - used)

        _FREE_QUOTA = 2199023255552              # 2 TiB:SVIP 过期后的实际额度
        over_after_expire = expire and used > _FREE_QUOTA
        really_full = left < 536870912           # 剩 <512MiB,约等于空间将满
        blocked = over_after_expire or really_full
        if over_after_expire:
            reason = (f"SVIP 已过期且已用 {used / 1099511627776:.2f}TB "
                      f"超过免费额度 2TB(剩 {left / 1099511627776:.2f}TB)"
                      "—— 百度会拒绝一切转存(errno=-32)")
        elif really_full:
            reason = f"空间将满(剩 {left / 1073741824:.0f}MB)"
        else:
            reason = ""
        return {"ok": True, "total": total, "used": used, "left": left,
                "expire": expire, "blocked": blocked, "reason": reason}
    except Exception as exc:  # noqa: BLE001 - 探针失败 = "不知道",不许当盘满
        return {"ok": False, "blocked": False,
                "reason": f"查配额失败:{type(exc).__name__}: {str(exc)[:160]}"}


# ---------------------------------------------------------------------------
# BaiduPanClient 门面(定义在模块级、挂载到类上 —— 补丁文件进不了类体)
# ---------------------------------------------------------------------------

def _share_list_root(self, shareid: str, uk: str,
                     bdstoken: str) -> list[dict]:
    """列**分享根**(`root=1`)。与 `_share_list` 是两条不同路由,别合并:
    带 `root=1` 时 `dir` 会被忽略,带 `dir` 时 `root=1` 又会回显自己。"""
    r = self._browser().get(
        f"{PAN_API}/share/list",
        params={"shareid": shareid, "uk": uk, "root": 1, "page": 1,
                "num": 200, "order": "other", "desc": 0, "showempty": 0,
                "web": 1, "bdstoken": bdstoken, "channel": "chunlei",
                "clienttype": 0},
        timeout=self.timeout)
    try:
        j = r.json()
    except ValueError as exc:
        raise BaiduPanError(f"列分享根失败:HTTP {r.status_code}") from exc
    if j.get("errno") not in (0, None):
        raise BaiduPanError(_share_list_error(j.get("errno"), "分享根"))
    return list(j.get("list") or [])


def _share_list(self, shareid: str, uk: str, bdstoken: str,
                dir_path: str, page_size: int = 100) -> list[dict]:
    """列**分享内**某个目录(分页跟到列完)。

    ⚠️ `dir_path` 必须是条目的**绝对完整路径**(`item["path"]`,形如
    `/考研加油/2025考研英语`)。用相对路径 `/2025考研英语` 会回 `errno=2` ——
    而 `errno=2` 长得像"没权限",实际只是路径形态不对(与 `mkdir` 那个
    `errno=2 转存路径不存在` 同一族陷阱:同一个数字,两种含义)。
    ⚠️ **不许传 `root=1`**:那个参数的含义是"列分享根",一旦带上,
    `dir` 会被忽略并原样回显当前目录 —— 递归会变成死循环。
    """
    out: list[dict] = []
    page = 1
    while page <= 50:
        r = self._browser().get(
            f"{PAN_API}/share/list",
            params={"shareid": shareid, "uk": uk, "dir": dir_path,
                    "page": page, "num": page_size, "order": "other",
                    "desc": 0, "showempty": 0, "web": 1,
                    "bdstoken": bdstoken, "channel": "chunlei",
                    "clienttype": 0},
            timeout=self.timeout)
        try:
            j = r.json()
        except ValueError as exc:
            raise BaiduPanError(f"列分享目录失败:HTTP {r.status_code}") from exc
        if j.get("errno") not in (0, None):
            raise BaiduPanError(_share_list_error(j.get("errno"), dir_path))
        items = list(j.get("list") or [])
        out.extend(items)
        if len(items) < page_size:
            break
        page += 1
    return out


def walk_share(self, share_url: str, password: str = "", *,
               depth: int = 3, max_items: int = 2000) -> list[dict]:
    """★ 本仓新增门面(2026-10-19):**递归展开分享里的文件**,只读不转存。

    为什么必须递归(实测数据):`https://pan.baidu.com/s/1peVKsc…` 顶层只有
    **一个目录** `2025考研英语`,`size=0`。只读顶层得到的清单里没有一个
    文件名 ⇒ `resource_key` 是个空指纹 ⇒ 判重**永远比不中**,
    后果是"每次都重转一份自己早就有的资源"——正好是这套判重想省掉的开销。

    `root=1`(列分享根)与 `root=0`+绝对 path(列子目录)的差别见 `_share_list`。

    返回**只含文件**的条目(`server_filename`/`size`/`md5`/`fs_id`/`path`),
    目录不返回:指纹只算文件(见 `pan_library.resource_key`)。
    """
    surl = share_url.split("/s/1")[1] if "/s/1" in share_url else share_url
    surl = surl.split("?")[0].strip("/")
    self._verify(surl, password)
    uk, shareid, bdstoken, _top = self._share_meta(surl)
    # 起点用 `root=1` 而不是页面里的 `file_list`:只有 API 返回的条目带 `path`,
    # 而递归下钻**必须**用绝对 path(页面 file_list 没有这个字段)。
    root_items = self._share_list_root(shareid, uk, bdstoken)
    files: list[dict] = []
    queue: list[tuple[dict, int]] = [(it, 0) for it in root_items]
    visited: set[str] = set()
    while queue and len(files) < max_items:
        it, lv = queue.pop(0)
        name = str(it.get("server_filename") or "").strip()
        if not name:
            continue
        if not _is_dir_flag(it.get("isdir")):
            files.append(it)
            continue
        path = str(it.get("path") or "")
        if not path or lv >= depth or path in visited:
            continue
        visited.add(path)
        for child in self._share_list(shareid, uk, bdstoken, path):
            queue.append((child, lv + 1))
    return files[:max_items]


def list_share_files(self, share_url: str, password: str = "") -> list[dict]:
    """★ 本仓新增门面(2026-10-19):**只看分享里有什么,不转存**。

    为什么需要它:判重必须先知道"这条链里装的到底是不是我已经有的那份"。
    没有这个门面就只能"先转存再发现重复",而转存是**不可撤销的开销**
    (占我盘空间 + 一次平台侧风控暴露)。

    口径与 `transfer_and_share` 完全一致(同一份 `_share_meta`),
    只是止步于解析,不发 transfer 请求。
    返回 `[{server_filename, size, isdir, fs_id, md5}]`。
    """
    surl = share_url.split("/s/1")[1] if "/s/1" in share_url else share_url
    self._verify(surl, password)
    _uk, _shareid, _bdstoken, files = self._share_meta(surl)
    return files


# 挂载到类上(import 时执行;方法体引用 self,与类体内定义等价)
BaiduPanClient._share_list_root = _share_list_root
BaiduPanClient._share_list = _share_list
BaiduPanClient.walk_share = walk_share
BaiduPanClient.list_share_files = list_share_files
