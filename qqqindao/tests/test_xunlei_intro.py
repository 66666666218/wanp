"""迅雷简介目录的查找 —— **必须翻页**（2026-10-20）。

## 为什么单独一组测试

这是本项目最"安静"的一次事故：

    `_intro_file_ids`（redian）只请求**第一页**（`limit=200`，不看 `next_page_token`）。
    迅雷盘根一直在涨资源，排序又是"数字前缀在前、中文在后"，于是
    「监控简介」被挤到第 600 条左右 —— 永远落在第一页之外。

表现：**迅雷整圈素材 100% 建链失败**，日志只有一行
`⚠️ 建链失败 xxx: 简介取不到`，看着像凭据坏了（历史上真凶就是凭据/环境变量）。
实际目录好好地在第 3 页。

代价：一轮凭空少 5 条素材（三盘 15 → 10），而每轮目标是 10 个 ⇒
成功率从 10/10 掉到 5/10，连续 6 轮。丢的还都是**最愿意收我们帖的频道**的机会。

所以这里钉住三件事：
    1. 目录在第 N 页也要能找到；
    2. 只列**文件**，不把子目录当简介；
    3. 翻到底没有就返回空表（不抛、不死循环）。
"""

from __future__ import annotations

from qqdrive.services import xunlei as xl


class _Resp:
    """`requests.get` 的最小替身：只保留 `params`，供假 `_json` 读取。"""

    def __init__(self, params):
        self.params = params
        self.status_code = 200


class _FakeXt:
    """假的 redian 迅雷模块：按 `parent_id` / `page_token` 分页吐数据。"""

    _API = "https://fake/api"

    def __init__(self, root_pages: list[list[dict]], folders: dict[str, list[dict]]):
        self.root_pages = root_pages
        self.folders = folders
        self.root_requests = 0

    def _json(self, resp: _Resp) -> dict:
        p = resp.params
        pid = str(p.get("parent_id") or "")
        if pid:
            return {"files": self.folders.get(pid, [])}
        self.root_requests += 1
        page = int(p.get("page_token") or 0)
        nxt = str(page + 1) if page + 1 < len(self.root_pages) else ""
        return {"files": self.root_pages[page], "next_page_token": nxt}


def _install(monkeypatch, fake: _FakeXt) -> None:
    monkeypatch.setattr(xl.requests, "get",
                        lambda url, **kw: _Resp(kw.get("params") or {}))


def _folder(name: str, fid: str) -> dict:
    return {"kind": "drive#folder", "name": name, "id": fid}


def test_intro_dir_is_found_beyond_the_first_page(monkeypatch):
    """★ 简介目录被新资源挤到第 3 页时，仍然必须找到它。

    这是 2026-10-20 的真实形状：盘根 8000+ 条，目录在第 600 条附近。
    """
    pages = [
        [_folder(f"资源{i}", f"r{i}") for i in range(200)],
        [_folder(f"资源{i}", f"r{i}") for i in range(200, 400)],
        [_folder("监控简介", "INTRO")],           # ← 第 3 页
    ]
    fake = _FakeXt(pages, {"INTRO": [
        {"kind": "drive#file", "name": "简介.doc", "id": "F1"},
        {"kind": "drive#file", "name": "热点监控.jpg", "id": "F2"},
    ]})
    _install(monkeypatch, fake)

    ids = xl._paged_intro_ids(fake, {}, "监控简介")

    assert ids == ["F1", "F2"], "第 3 页的目录也要找得到，且只取文件"
    assert fake.root_requests == 3, "要一页一页翻到命中为止"


def test_intro_lookup_lists_files_only(monkeypatch):
    """目录里的**子文件夹**不是简介 —— 并进分享会多出一个空目录。"""
    pages = [[_folder("监控简介", "INTRO")]]
    fake = _FakeXt(pages, {"INTRO": [
        {"kind": "drive#folder", "name": "不是简介", "id": "D1"},
        {"kind": "drive#file", "name": "简介.doc", "id": "F1"},
    ]})
    _install(monkeypatch, fake)

    assert xl._paged_intro_ids(fake, {}, "监控简介") == ["F1"]


def test_intro_lookup_returns_empty_when_absent(monkeypatch):
    """整个盘都没有这个目录 ⇒ 空表（不抛），上层据此「不建链」。

    ⚠️ 空表必须是真的"没有"，不能是"没翻到" —— 两者对上游的意义完全相反。
    """
    pages = [[_folder(f"资源{i}", f"r{i}") for i in range(200)],
             [_folder(f"别的{i}", f"x{i}") for i in range(50)]]
    fake = _FakeXt(pages, {})
    _install(monkeypatch, fake)

    assert xl._paged_intro_ids(fake, {}, "监控简介") == []
    assert fake.root_requests == 2, "翻到没有 next_page_token 就停，别死循环"


def test_intro_lookup_blank_name_is_noop(monkeypatch):
    """`PAN_INTRO_XUNLEI_DIR` 留空 ⇒ 一次请求都不发（历史坑，见 .env 注释）。"""
    fake = _FakeXt([[_folder("监控简介", "INTRO")]], {})
    _install(monkeypatch, fake)

    assert xl._paged_intro_ids(fake, {}, "   ") == []
    assert fake.root_requests == 0
