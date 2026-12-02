"""看板数据层（`qqdrive.webui.data`）的回归测试。

重点钉两件**已经踩过**的事：
  ① `rounds()` 必须按阶段切分 —— 采集阶段的 `✅ 频道名: 新帖 N` 和发帖成功
     长得一样，按"含 ✅ 就算发帖"统计会把 8 条发帖数成 16 条。
  ② 手动补跑的日报不能写进 `data/daily/YYYY-MM-DD.md` —— 那是计划任务
     按天单文件写的，手动一跑就把当天正式日报覆盖了。
"""

from __future__ import annotations

import pathlib

import pytest

from qqdrive.models.entities import Channel
from qqdrive.store.repository import JOIN_SOURCE_SYNC, Store
from qqdrive.webui import data as D


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """把 DB 与日报目录都指到 tmp，绝不碰真数据。"""
    monkeypatch.setenv("DB_PATH", str(tmp_path / "t.db"))
    monkeypatch.setenv("DAILY_REPORT_DIR", str(tmp_path / "daily"))
    (tmp_path / "daily").mkdir(parents=True, exist_ok=True)
    return tmp_path


LOG = """\
=== WARN sign service not listening ===

===== run at 2026-10-17 09:00:07 =====
=== [退役] ===
   [退役] G1/1  存活率 0%（0/11）
   [退役] G2/2  存活率 0%（0/10）
=== [采集] ===
   ✅ 古诗词交流: 新帖 40
   ✅ 奶酪单词: 新帖 40
   ✅ 徐州工业职业技术学院闲置: 新帖 40
=== [投放] ===
   🔁 撞限流，已切换 QQ 号（第 1 次），等 30s 后换号重试
   ✅ [二号] 10月13日漫剧上新  → B_c04d
   ✅ [三号] 木偶王国  → B_df4d
   ⛔ ChannelError: 当前暂无权限
   ✅ [主号] 伪装直男  → B_4978
   🔑 全部 3 个号都不在该频道内 ⇒ 未拉黑

===== run at 2026-10-17 12:00:06 =====
=== [退役] ===
   [退役] G3/3  存活率 0%（0/9）
=== [采集] ===
   ✅ 某个频道: 新帖 12
"""


def _write_log(root: pathlib.Path, text: str) -> pathlib.Path:
    p = root / "daily" / "run.log"
    p.write_text(text, encoding="utf-8")
    return p


def test_rounds_counts_only_publish_stage(env) -> None:
    """采集阶段的 ✅ 不能被算成发帖（实测把 8 条数成 16 条）。"""
    _write_log(env, LOG)

    rs = D.rounds(10)

    assert len(rs) == 2
    latest, older = rs[0], rs[1]
    assert latest["started_at"] == "2026-10-17 12:00:06"
    assert latest["ok"] == 0, "12:00 那轮只跑到采集，不能有发帖数"
    assert latest["retired"] == 1

    assert older["ok"] == 3, "只有投放阶段的三条 ✅ 才算发帖"
    assert older["by_account"] == {"二号": 1, "三号": 1, "主号": 1}
    assert older["rate_limited"] == 1
    assert older["blocked"] == 1
    assert older["not_joined"] == 1
    assert older["retired"] == 2


def test_rounds_is_newest_first_and_limited(env) -> None:
    _write_log(env, LOG)
    assert [r["started_at"] for r in D.rounds(1)] == ["2026-10-17 12:00:06"]


def test_rounds_without_log_is_empty(env) -> None:
    assert D.rounds(5) == []


def test_tail_log_is_incremental(env) -> None:
    p = _write_log(env, "a\nb\n")

    first = D.tail_log(-1)
    assert "a" in first["text"] and "b" in first["text"]
    assert first["next"] == p.stat().st_size, "next 必须等于真实字节位置"
    assert "\r" not in first["text"], "CRLF 要归一化，否则页面会出现方块"

    with p.open("a", encoding="utf-8") as f:
        f.write("c\n")

    second = D.tail_log(first["next"])
    assert second["text"] == "c\n", "续读只该拿到新增部分"


def test_tail_log_drops_half_written_line(env) -> None:
    p = _write_log(env, "完整一行\n半")
    out = D.tail_log(0)
    assert "半" not in out["text"], "半行留到下次读，免得页面出现断句"
    raw = p.read_bytes()
    assert out["next"] == raw.rfind(b"\n") + 1, "消费到最后一个换行为止（含 \\r）"
    assert out["next"] < len(raw), "半行那几个字节不能被吞掉"


def test_report_separates_manual_from_auto(env) -> None:
    (env / "daily" / "2026-10-17.md").write_text("# 自动轮\n", encoding="utf-8")
    m = env / "daily" / "manual"
    m.mkdir()
    (m / "2026-10-17_123000.md").write_text("# 手动补跑\n", encoding="utf-8")

    default = D.latest_report()
    assert default["kind"] == "auto", "默认显示计划任务的日报"
    assert "自动轮" in default["markdown"]
    assert len(default["files"]) == 2

    picked = D.latest_report("manual:2026-10-17_123000")
    assert picked["kind"] == "manual"
    assert "手动补跑" in picked["markdown"]


def test_overview_survives_empty_db(env) -> None:
    """库是空的也要返回结构完整的 JSON —— 看板打不开比数字难看严重得多。"""
    d = D.overview()
    for key in ("today", "all", "pool", "blocklist", "targets", "corpus"):
        assert key in d
    assert d["today"]["ok"] == 0
    assert d["pool"]["publishable"] == 0


def test_overview_scopes_to_today(env) -> None:
    s = Store(str(env / "t.db"))
    try:
        now = int(__import__("time").time())
        s.mark_target_ok("G1", "C1")
        for ts, alive in ((now, 1), (now - 3 * 86400, 0)):
            s._conn.execute(  # noqa: SLF001
                "INSERT INTO publish_record (guild_id,channel_id,resource_key,"
                "resource_name,feed_id,published_at,dedupe_key) VALUES (?,?,?,?,?,?,?)",
                ("G1", "C1", f"k{ts}", "r", f"B_{ts}", ts, ""))
            s._conn.execute(  # noqa: SLF001
                "INSERT INTO publish_survival (guild_id,channel_id,resource_key,"
                "feed_id,alive,checked_at) VALUES (?,?,?,?,?,?)",
                ("G1", "C1", f"k{ts}", f"B_{ts}", alive, now))
        s._conn.commit()
    finally:
        s.close()

    d = D.overview()
    assert d["today"]["ok"] == 1, "只数今天的"
    assert d["today"]["total"] == 1
    assert d["all"]["total"] == 2


def test_set_source_moves_channel_out_of_pool(env) -> None:
    s = Store(str(env / "t.db"))
    try:
        s.upsert_channel(Channel(guild_id="G1", name="相亲交友群", joined=True))
    finally:
        s.close()
    assert D.overview()["pool"]["publishable"] == 1

    assert D.set_source("G1", JOIN_SOURCE_SYNC) is True

    assert D.overview()["pool"]["publishable"] == 0
    assert D.overview()["pool"]["joined"] == 1, "仍算已加入，只是不投放"


def test_set_source_rejects_garbage(env) -> None:
    with pytest.raises(ValueError):
        D.set_source("G1", "whatever")


def test_concurrent_first_open_does_not_raise(tmp_path) -> None:
    """首次建库不许被并发打崩（2026-10-17 踩过）。

    `PRAGMA journal_mode=WAL` 切日志模式要短暂独占，撞上另一个连接的
    `executescript(SCHEMA)` 就会抛 `attempt to write a readonly database`
    （看着像权限问题，其实是日志模式切换竞态）。实测 4 线程首建空库 12/12 必现。

    运营台每个请求都新开一个 `Store`，首屏几个面板又是并行拉的 ——
    不加锁就是"第一次打开页面报错、刷新一下又好了"。
    """
    import threading

    db = tmp_path / "race.db"
    errs: list[str] = []

    def open_it() -> None:
        try:
            Store(str(db)).close()
        except Exception as exc:  # noqa: BLE001
            errs.append(f"{type(exc).__name__}: {exc}")

    threads = [threading.Thread(target=open_it) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errs, errs


def test_concurrent_first_open_does_not_raise(tmp_path) -> None:
    """首次建库不许被并发打崩（2026-10-17 踩过）。

    `PRAGMA journal_mode=WAL` 切日志模式要短暂独占，撞上另一个连接的
    `executescript(SCHEMA)` 就会抛 `attempt to write a readonly database`
    （看着像权限问题，其实是日志模式切换竞态）。实测 4 线程首建空库 12/12 必现。

    运营台每个请求都新开一个 `Store`，首屏几个面板又是并行拉的 ——
    不加锁就是"第一次打开页面报错、刷新一下又好了"。
    """
    import threading

    db = tmp_path / "race.db"
    errs: list[str] = []

    def open_it() -> None:
        try:
            Store(str(db)).close()
        except Exception as exc:  # noqa: BLE001
            errs.append(f"{type(exc).__name__}: {exc}")

    threads = [threading.Thread(target=open_it) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errs, errs


def test_static_path_refuses_traversal() -> None:
    """`/static/..%2f..%2f.env` 之类的穿越必须挡住。

    打赏码是页面里唯一的外部文件，加静态路由时就顺手把这条钉死 ——
    放跑一个就是 `.env`（含各盘 cookie / 发帖 token）被人读走。
    """
    from qqdrive.webui import server as S

    base = S.D.static_dir().resolve()
    for bad in ("../../.env", "..\\..\\.env", "/etc/passwd", "", ".env",
                "sub/reward.jpg", "..././index.html"):
        p = S._static_path(bad)
        # 要么直接拒绝，要么被压成 static 目录里的文件名（`sub/reward.jpg`
        # 就是后者：basename 后仍是 static 内的文件，越不出去就算安全）
        assert p is None or p.resolve().parent == base, f"{bad!r} -> {p}"

    assert S._static_path("index.html") is not None
    assert S._static_path("reward.jpg") is not None, "打赏码没进 static/"


def test_round_runner_rejects_concurrent_start() -> None:
    """同一时刻只许跑一轮（第二个「开始」要被拒，而不是排队起两轮）。

    护栏的意义和计划任务那边一致（`MultipleInstancesPolicy=IgnoreNew`）：
    两轮并发 = 同一批频道被重复发帖 = 限流 + 重复内容。

    ⚠️ 原来这条**只有** `tools/ui_test2.py` 一个真机断言盖着，而那个断言
    依赖"第一轮还没跑完"这个**时序**：只跑 retire 的一轮在干净机器上可能
    几十毫秒就结束，于是第二枪合法地拿到 200，被判成"并发没拦住"。
    护栏本身是对的，测试在测速度 —— 所以这里补一条**确定性**的。
    """
    import asyncio
    import threading
    import time

    from qqdrive.webui.runner import RoundRunner

    gate = threading.Event()

    class Slow(RoundRunner):
        async def _go(self, **kw):  # type: ignore[override]
            while not gate.is_set():
                await asyncio.sleep(0.02)

    r = Slow()
    ok1, _ = r.start(dry_run=True, targets=0, stages={"retire"})
    assert ok1 is True, "第一轮应该能起"

    ok2, why = r.start(dry_run=True, targets=0, stages={"retire"})
    assert ok2 is False, "第二轮必须被拒"
    assert "已经有一轮" in why

    gate.set()
    for _ in range(200):
        if not r.status()["running"]:
            break
        time.sleep(0.02)
    assert r.status()["running"] is False, "跑完要把 running 放回去"

    # 放回去之后必须还能起下一轮（别把状态卡死）
    ok3, _ = r.start(dry_run=True, targets=0, stages={"retire"})
    assert ok3 is True
    for _ in range(200):
        if not r.status()["running"]:
            break
        time.sleep(0.02)


# ---------- 卡密授权接口（2026-11-20 补）----------
#
# 三个路由此前**零测试**：`/api/license`（读状态）、`/api/license/activate`、
# `/api/license/heartbeat`。它们是发版后用户唯一能自助激活的入口，
# 走真 HTTP 打一遍，而不是只测管理器（接口拼错/字段名对不上只有这层能抓到）。


@pytest.fixture()
def ui_server(monkeypatch):
    """起一个真的本机 HTTP 服务（端口 0 让系统挑），退出时干净关掉。"""
    import threading

    from qqdrive.webui import server as S

    srv = S._Server(("127.0.0.1", 0), S.Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}", S
    finally:
        srv.shutdown()
        srv.server_close()


def _call(base: str, S, path: str, body: dict | None = None):
    """带 CSRF 令牌发一个请求（写接口不带头会被 403，这正是要顺带验的）。"""
    import json as _json
    import urllib.error
    import urllib.request

    data = None if body is None else _json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        base + path, data=data,
        headers={"X-QQ-Token": S._TOKEN,
                 "Content-Type": "application/json"},
        method="POST" if data is not None else "GET")
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, _json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return e.code, _json.loads(e.read().decode("utf-8"))


class _FakeLic:
    """只实现接口用到的那几个方法，行为可注入。"""

    def __init__(self, *, state="active", act=(True, "激活成功"),
                 hb=(True, "ok")):
        self._state, self._act, self._hb = state, act, hb
        self.started = 0
        self.activate_calls: list[str] = []

    def status(self):
        return {"state": self._state, "product": "wanp", "machine": "m" * 32}

    def activate(self, card):  # noqa: ANN001
        self.activate_calls.append(card)
        return self._act

    def heartbeat(self, *, force=False):  # noqa: ANN001
        assert force is True, "看板上的『立即续期』必须是强制的"
        return self._hb

    def start_background(self):
        self.started += 1
        return None


def test_license_status_route(env, ui_server, monkeypatch) -> None:
    base, S = ui_server
    fake = _FakeLic(state="active")
    monkeypatch.setattr(S, "_LICENSE", fake)

    code, body = _call(base, S, "/api/license")
    assert code == 200
    assert body["ok"] is True
    assert body["data"]["state"] == "active"
    assert body["data"]["product"] == "wanp"


def test_license_disabled_reports_off(env, ui_server, monkeypatch) -> None:
    """LICENSE_ENFORCE=0（build_from_config 返回 None）时状态要明说『未启用』，
    而不是报错 —— 前端据此隐藏激活卡片。"""
    base, S = ui_server
    monkeypatch.setattr(S, "_LICENSE", None)
    monkeypatch.setattr(S, "_license_mgr", lambda: None)

    code, body = _call(base, S, "/api/license")
    assert code == 200
    assert body["data"]["state"] == "off"
    assert "未启用" in body["data"]["note"]


def test_license_activate_requires_csrf(env, ui_server, monkeypatch) -> None:
    """没有 X-QQ-Token 的跨站 POST 必须被挡（本机 CSRF 是这条链的唯一门禁）。"""
    import json as _json
    import urllib.error
    import urllib.request

    base, S = ui_server
    fake = _FakeLic()
    monkeypatch.setattr(S, "_LICENSE", fake)

    req = urllib.request.Request(
        base + "/api/license/activate",
        data=_json.dumps({"card": "X"}).encode(),
        headers={"Content-Type": "application/json"}, method="POST")
    with pytest.raises(urllib.error.HTTPError) as ei:
        urllib.request.urlopen(req, timeout=5)
    assert ei.value.code == 403
    assert fake.activate_calls == [], "被挡下来的请求绝不能真的去激活"


def test_license_activate_ok_and_rejected(env, ui_server, monkeypatch) -> None:
    base, S = ui_server
    fake = _FakeLic(act=(True, "激活成功，到期 2027-01-01"))
    monkeypatch.setattr(S, "_LICENSE", fake)

    code, body = _call(base, S, "/api/license/activate", {"card": "  ABC-123  "})
    assert code == 200 and body["ok"] is True
    assert fake.activate_calls == ["  ABC-123  "], "原文透传，由管理器自己 strip"

    fake._act = (False, "卡密不存在")
    code, body = _call(base, S, "/api/license/activate", {"card": "BAD"})
    assert code == 400 and body["ok"] is False
    assert body["message"] == "卡密不存在"


def test_license_heartbeat_route(env, ui_server, monkeypatch) -> None:
    base, S = ui_server
    fake = _FakeLic(hb=(True, "ok"))
    monkeypatch.setattr(S, "_LICENSE", fake)

    code, body = _call(base, S, "/api/license/heartbeat", {})
    assert code == 200 and body["ok"] is True


def test_license_mgr_is_singleton_under_concurrency(monkeypatch) -> None:
    """首屏多请求并发打进来，只能装配出**一个** LicenseManager。

    ⚠️ 不加锁时每个线程各建一个：多出来的实例带着各自的内存状态写同一个
    data/license.json，可能把 last_ok_server_ts 写回退 ⇒ 服务器判签名时间
    倒流 ⇒ 授权失效。这里用「构建时故意慢」把竞态放大到必然发生。
    """
    import threading
    import time

    from qqdrive.webui import server as S

    built: list[object] = []

    class SlowLic(_FakeLic):
        pass

    def slow_build(_cfg):  # noqa: ANN001
        time.sleep(0.05)          # 给其它线程撞进临界区的窗口
        obj = SlowLic()
        built.append(obj)
        return obj

    monkeypatch.setattr(S, "_LICENSE", None)
    monkeypatch.setattr("qqdrive.core.config.load_config", lambda: object())
    monkeypatch.setattr("qqdrive.services.license.build_from_config", slow_build)

    got: list[object] = []
    ts = [threading.Thread(target=lambda: got.append(S._license_mgr()))
          for _ in range(8)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()

    assert len(built) == 1, f"应只构建一次，实际 {len(built)} 次"
    assert len({id(g) for g in got}) == 1, "所有线程必须拿到同一个实例"
    assert built[0].started == 1, "心跳线程只能起一次"


# ---------- 前端资源拆分（2026-11-20）----------
#
# index.html 原本 1326 行（CSS/JS 全内嵌），拆成 index.html + app.css + app.js。
# 两个**必须钉死**的点：
#   ① app.js 里的 `__CSRF_TOKEN__` 由服务端替换成真令牌 —— 拆错的话页面
#      能加载但**所有写操作 403**，而且报错只有"刷新页面重试"，极难定位；
#   ② 资源 URL 带版本号 —— 否则浏览器缓存旧 JS，改了代码没反应。


def test_frontend_is_split_and_assets_serve(env, ui_server) -> None:
    base, S = ui_server
    import urllib.request

    with urllib.request.urlopen(base + "/", timeout=5) as r:
        assert r.status == 200
        html = r.read().decode("utf-8")

    assert "/static/app.css?v=" in html, "样式必须外链"
    assert "/static/app.js?v=" in html, "脚本必须外链"
    assert "<style>" not in html, "不应再有内联样式块"
    assert "__CSRF_TOKEN__" not in html, "令牌不该出现在 HTML 里了"
    assert "__ASSET_VER__" not in html, "版本号占位符必须被替换"

    import re as _re
    ver = _re.search(r"app\.js\?v=([0-9a-f]+)", html).group(1)

    with urllib.request.urlopen(f"{base}/static/app.css?v={ver}", timeout=5) as r:
        css = r.read().decode("utf-8")
    assert ":root{" in css and len(css) > 5000

    with urllib.request.urlopen(f"{base}/static/app.js?v={ver}", timeout=5) as r:
        js = r.read().decode("utf-8")
    assert "__CSRF_TOKEN__" not in js, "令牌必须注入到 app.js"
    assert f'const TOKEN = "{S._TOKEN}"' in js
    assert "function boot(" in js or "boot();" in js


def test_static_serves_only_flat_files(env, ui_server) -> None:
    """静态目录只能取平铺文件 —— 路径穿越必须挡死（配置里有各盘 cookie）。

    ⚠️ `_static_path` 用 `basename` 防穿越，这条测试守住它别被"支持子目录"
    之类的重构悄悄打开。
    """
    base, S = ui_server
    import urllib.error
    import urllib.request

    for bad in ("/static/../.env", "/static/..%2f.env", "/static/../../pyproject.toml"):
        with pytest.raises(urllib.error.HTTPError) as ei:
            urllib.request.urlopen(base + bad, timeout=5)
        assert ei.value.code == 404, f"{bad} 应该 404"
