"""mp 后台建草稿模块测试(全离线, 不发任何真实请求)。"""
import pytest

from publishers import mp_create_fields, mp_draft
from publishers.mp_draft import DraftResult
from publishers.mp_session import MPAccount


# ---------------- 字段模板 ----------------
def test_template_is_complete_and_ordered():
    """模板必须是从真实抓包照抄的完整字段集, 不能退化成只有 title/content。"""
    tpl = mp_create_fields.TEMPLATE
    assert len(tpl) >= 100, f"字段太少({len(tpl)}), 说明模板丢了字段 —— 微信会判参数错误"
    keys = [k for k, _ in tpl]
    assert len(keys) == len(set(keys)), "字段名有重复"
    assert "title0" in keys and "content0" in keys, "老下标形态的字段名, 别写成 title/content"


def test_template_has_no_publish_fields():
    """铁律: 只建草稿, 模板里绝不能出现群发/发布字段。"""
    joined = " ".join(k for k, _ in mp_create_fields.TEMPLATE).lower()
    for bad in ("freepublish", "masssend", "sendall", "群发"):
        assert bad not in joined, f"模板里出现了发布字段 {bad}"


def test_build_form_overrides_per_request_fields():
    a = MPAccount(token="tk_123", bizuin="456")
    form = dict(mp_draft.build_form(a, "标题X", "<p>正文X</p>", "摘要X", "作者X"))
    assert form["token"] == "tk_123", "token 必须来自账号, 不能用模板里的空值"
    assert form["title0"] == "标题X"
    assert form["content0"] == "<p>正文X</p>"
    assert form["digest0"] == "摘要X"
    assert form["author0"] == "作者X"
    # 新建必须是空 AppMsgId, 否则会覆盖别的草稿
    assert form["AppMsgId"] == ""
    # 每篇都要重新生成, 复用会导致服务端判重复
    assert form["random"] and form["random"] != mp_create_fields.DEFAULTS["random"]
    # 派生字段必须被清空, 否则会把上一篇的旧数据带进新稿
    assert form["compose_info0"] == '{"list":[]}'
    assert '"img_list":[]' in form["copyright_img_list0"]


def test_build_form_cover_optional():
    a = MPAccount(token="t")
    f1 = dict(mp_draft.build_form(a, "t", "<p>c</p>"))
    assert f1["cdn_url0"] == "" and f1["show_cover_pic0"] == "0"
    f2 = dict(mp_draft.build_form(a, "t", "<p>c</p>", cover_url="https://x/y.jpg"))
    assert f2["cdn_url0"] == "https://x/y.jpg"
    assert f2["show_cover_pic0"] == "1"


def test_fingerprint_is_per_account(monkeypatch):
    """指纹必须按号派生: 多号共用一个等于主动暴露"这些号在同一台设备"。"""
    fa = mp_draft._fingerprint(MPAccount(token="t", bizuin="111"))
    fb = mp_draft._fingerprint(MPAccount(token="t", bizuin="222"))
    assert fa != fb, "不同号不能共用同一个指纹"
    assert len(fa) == 32 and all(ch in "0123456789abcdef" for ch in fa)
    # 同一个号必须稳定(换 token/重新登录不该变), 否则看起来像天天换设备
    assert fa == mp_draft._fingerprint(MPAccount(token="another", bizuin="111"))
    # 允许用环境变量强制指定
    monkeypatch.setenv("MP_FINGERPRINT", "f" * 32)
    assert mp_draft._fingerprint(MPAccount(bizuin="111")) == "f" * 32


def test_build_form_uses_account_fingerprint():
    a = MPAccount(token="t", bizuin="999")
    form = dict(mp_draft.build_form(a, "标题", "<p>正文</p>"))
    assert form["fingerprint"] == mp_draft._fingerprint(a)
    assert form["fingerprint"] != mp_create_fields.DEFAULTS["fingerprint"], \
        "模板里不该留死指纹, 必须按号重算"


# ---------------- 请求形态 ----------------
def test_create_uses_multipart(monkeypatch):
    """★ 最贵的一条教训: 必须是 multipart。urlencoded 服务端一个字段都收不到。"""
    a = MPAccount(token="t", bizuin="1")
    seen = {}

    class FakeResp:
        status_code = 200
        text = '{"base_resp":{"ret":0},"appMsgId":123456}'

    class FakeSess:
        def post(self, url, **kw):
            seen["url"] = url
            seen["kw"] = kw
            return FakeResp()

    monkeypatch.setattr(mp_draft, "_check_alive", lambda acct: None)
    monkeypatch.setattr(mp_draft, "session_from", lambda acct: FakeSess())
    r = mp_draft.create_draft(a, "标题", "<p>正文</p>")
    assert r.ok and r.media_id == "123456" and r.via == "http"
    # files= 里放 (None, v) 是强制 multipart 的写法
    files = seen["kw"]["files"]
    assert files["title0"] == (None, "标题")
    assert "data" not in seen["kw"], "不能再用 urlencoded 的 data="
    assert seen["kw"]["params"]["sub"] == "create"
    assert seen["kw"]["params"]["type"] == "77"


def test_no_publish_endpoint_anywhere():
    """任何发起请求的地方都不得出现发布/群发端点。"""
    src = open("publishers/mp_draft.py", encoding="utf-8").read().lower()
    for bad in ("freepublish", "masssend", "sendall"):
        assert bad not in src, f"代码里出现了发布端点 {bad}"


def test_oversize_title_blocked_locally(monkeypatch):
    """超长标题要在本地拦下, 不浪费一次真实请求。"""
    a = MPAccount(token="t", bizuin="1")
    monkeypatch.setattr(mp_draft, "_check_alive", lambda acct: None)
    called = {"n": 0}
    monkeypatch.setattr(mp_draft, "create_draft_http",
                        lambda *x, **k: called.__setitem__("n", 1))
    r = mp_draft.create_draft(a, "标" * 70, "<p>x</p>")
    assert r.ok is False and r.step == "参数"
    assert called["n"] == 0, "本地就该拦下, 不该发请求"


# ---------------- 兜底与错误处理 ----------------
def test_falls_back_to_browser_when_http_fails(monkeypatch):
    a = MPAccount(token="t", bizuin="1")
    monkeypatch.setattr(mp_draft, "_check_alive", lambda acct: None)
    monkeypatch.setattr(mp_draft, "create_draft_http",
                        lambda *x, **k: DraftResult(ok=False, step="接口返回",
                                                    error="ret=200002"))
    monkeypatch.setattr(mp_draft, "create_draft_browser",
                        lambda *x, **k: DraftResult(ok=True, media_id="999", via="browser"))
    r = mp_draft.create_draft(a, "标题", "<p>正文</p>")
    assert r.ok and r.via == "browser" and r.media_id == "999"


def test_both_paths_fail_reports_both(monkeypatch):
    a = MPAccount(token="t", bizuin="1")
    monkeypatch.setattr(mp_draft, "_check_alive", lambda acct: None)
    monkeypatch.setattr(mp_draft, "_dump_debug", lambda *x, **k: None)
    monkeypatch.setattr(mp_draft, "create_draft_http",
                        lambda *x, **k: DraftResult(ok=False, step="接口返回",
                                                    error="ret=200002"))
    monkeypatch.setattr(mp_draft, "create_draft_browser",
                        lambda *x, **k: DraftResult(ok=False, step="浏览器保存",
                                                    error="未收到保存响应"))
    r = mp_draft.create_draft(a, "标题", "<p>正文</p>")
    assert r.ok is False
    assert "http" in r.error and "browser" in r.error, "两条路的错误都要带回来才排得动"
    assert "multipart" in (r.hint or "") or "200002" in (r.hint or "")


def test_allow_browser_false_skips_fallback(monkeypatch):
    a = MPAccount(token="t", bizuin="1")
    monkeypatch.setattr(mp_draft, "_check_alive", lambda acct: None)
    monkeypatch.setattr(mp_draft, "create_draft_http",
                        lambda *x, **k: DraftResult(ok=False, step="接口返回",
                                                    error="ret=200040"))
    monkeypatch.setattr(mp_draft, "create_draft_browser",
                        lambda *x, **k: pytest.fail("不该走浏览器"))
    r = mp_draft.create_draft(a, "标题", "<p>正文</p>", allow_browser=False)
    assert r.ok is False


def test_safe_json_variants():
    assert mp_draft._safe_json('{"a":1}') == {"a": 1}
    assert mp_draft._safe_json('{"a":') is None
    assert mp_draft._safe_json('JSON.parse({"a":1});') == {"a": 1}
    assert mp_draft._safe_json("") is None


def test_known_error_codes_are_explained():
    # 关键错误码必须给得出"下一步做什么", 不能只给个 ret 数字
    for ret in (-6, 200003, 45166, 412, 640002, -8):
        assert mp_draft._err_text(ret) != f"ret={ret}"
        assert mp_draft._ret_hint(ret), f"ret={ret} 缺下一步提示"
    # 这两个是这次踩到的, 提示里必须指向"字段模板/请求形态"
    for ret in (200002, 200040):
        assert mp_draft._err_text(ret) != f"ret={ret}"
        assert mp_draft._ret_hint(ret)


def test_precheck_catches_oversize():
    assert mp_draft._precheck("短标题", "短摘要") == ""
    assert "64" in mp_draft._precheck("标" * 70, "")
    assert "120" in mp_draft._precheck("t", "摘" * 130)


def test_create_draft_rejects_empty_input_without_network():
    a = MPAccount(name="空号")
    r = mp_draft.create_draft(a, title="", content_html="")
    assert r.ok is False and r.step == "参数"


def test_create_draft_stops_early_when_not_logged_in():
    a = MPAccount(name="未登录", bizuin="1", token="t")
    r = mp_draft.create_draft(a, title="标题", content_html="<p>x</p>")
    assert r.ok is False
    assert r.step == "登录态", f"应在登录态就拦住, 实际停在 {r.step}"
    assert "mplogin" in (r.hint or ""), "提示里要给出重新登录命令"


def test_draft_result_bool():
    assert bool(DraftResult(ok=True, media_id="x")) is True
    assert bool(DraftResult(ok=False)) is False


# ---------------- 后台真实计数 ----------------
def test_draft_stats_reads_real_counts(monkeypatch):
    """草稿/群发/图片数来自 filepage 的 page_info.file_cnt。

    ★ 为什么重要: 官方 API 那边 `draft_box_size()` 只对配了 AppSecret 的号有效,
      走 mp 后台的号一直读不到数 —— 实测号B 后台有 132 篇, `check` 却什么都不显示,
      还叠一句"上限 100 条", 让人误判"快满了要清"。这个函数就是补这个盲。
    """
    acct = MPAccount(id=2, name="号B", token="tk", bizuin="456",
                     cookies={"slave_sid": "x"})

    class _S:
        def get(self, *a, **kw):
            class _R:
                text = ('{"base_resp":{"ret":0},"page_info":{"file_cnt":'
                        '{"draft_count":132,"raw_draft_count":130,'
                        '"app_msg_sent_cnt":85,"img_cnt":159,"app_msg_cnt":0}}}')
            return _R()

    monkeypatch.setattr(mp_draft, "_check_alive", lambda a: None)
    monkeypatch.setattr(mp_draft, "session_from", lambda a: _S())
    st = mp_draft.draft_stats(acct)
    assert st["ok"] is True
    assert (st["draft"], st["sent"], st["img"]) == (132, 85, 159)


def test_draft_stats_returns_error_instead_of_raising(monkeypatch):
    """读不到就返回 ok=False, 不许抛 —— 体检命令不能因为一个号读失败就中断。"""
    acct = MPAccount(id=2, name="号B", token="tk", bizuin="456",
                     cookies={"slave_sid": "x"})
    monkeypatch.setattr(mp_draft, "_check_alive", lambda a: None)
    monkeypatch.setattr(mp_draft, "session_from",
                        lambda a: (_ for _ in ()).throw(RuntimeError("boom")))
    st = mp_draft.draft_stats(acct)
    assert st["ok"] is False
    assert "boom" in st["error"]


def test_draft_stats_reports_dead_login(monkeypatch):
    """登录态过期时给明确原因, 不要去请求。"""
    acct = MPAccount(id=2, name="号B", token="tk", bizuin="456")
    monkeypatch.setattr(mp_draft, "_check_alive", lambda a: "cookie 已过期")
    st = mp_draft.draft_stats(acct)
    assert st == {"ok": False, "error": "cookie 已过期"}


# ---------------- 已下线的传图端点 ----------------
def test_upload_image_reports_dead_endpoint(monkeypatch):
    """`uploadimg2img` 已 404, 报错必须说清是"端点下线", 不是"响应不是 json"。

    ★ 之前这里只报"响应不是 json" —— 那是 404 的 HTML 错误页, 看起来像解析 bug,
      实际上是微信把接口下线了。报错口径错了, 排障方向就全错。
    """
    acct = MPAccount(id=2, name="号B", token="tk", bizuin="456",
                     cookies={"slave_sid": "x"})

    class _R:
        status_code = 404
        text = "<html>Not Found</html>"

    class _S:
        def post(self, *a, **kw):
            return _R()

    monkeypatch.setattr(mp_draft, "_check_alive", lambda a: None)
    monkeypatch.setattr(mp_draft, "session_from", lambda a: _S())
    r = mp_draft.upload_image(acct, b"\xff\xd8\xff\xd9", "a.jpg")
    assert r.ok is False
    assert r.step == "端点下线"
    assert "404" in r.error
    assert r.hint and "官方 API" in r.hint


# ---------------- 更新草稿 / 封面 ----------------
def test_build_form_carries_appmsgid_for_update():
    a = MPAccount(token="t", bizuin="1")
    form = dict(mp_draft.build_form(a, "标题", "<p>正文</p>", appmsgid="999"))
    assert form["AppMsgId"] == "999"


def test_update_draft_uses_sub_update_and_appmsgid(monkeypatch):
    a = MPAccount(token="t", bizuin="1")
    got = {}

    def fake_submit(acct, form, sub="create", timeout=90):
        got["sub"] = sub
        got["form"] = dict(form)
        return DraftResult(ok=True, media_id="123")

    monkeypatch.setattr(mp_draft, "_submit_form", fake_submit)
    r = mp_draft.update_draft_http(a, "123", "标题", "<p>正文</p>",
                                   cover_url="https://cover")
    assert r.ok
    assert got["sub"] == "update"
    assert got["form"]["AppMsgId"] == "123"
    assert got["form"]["cdn_url0"] == "https://cover"


def test_list_draft_covers_paginates(monkeypatch):
    """列表接口单页最多 50 条，必须翻页；否则第 51 篇以后永远查不到。"""
    class Resp:
        def __init__(self, data):
            self.text = __import__("json").dumps(data)

    class FakeSession:
        def __init__(self):
            self.begins = []

        def get(self, url, params=None, timeout=None, **kw):
            begin = int(params["begin"])
            self.begins.append(begin)
            start = begin
            n = 50 if begin == 0 else 1
            items = [{"app_id": 100000000 + i, "img_url": ""}
                     for i in range(start, start + n)]
            return Resp({"app_msg_info": {"item": items}})

    fake = FakeSession()
    monkeypatch.setattr(mp_draft, "session_from", lambda a: fake)
    covers = mp_draft.list_draft_covers(MPAccount(token="t", bizuin="1"), count=200)
    assert len(covers) == 51
    assert fake.begins == [0, 50]


def test_list_draft_ids_paginates_and_reports_complete(monkeypatch):
    """翻到底才返回 complete=True；不足一页的那次就是最后一页。"""
    class Resp:
        def __init__(self, data):
            self.text = __import__("json").dumps(data)

    class FakeSession:
        def __init__(self, pages):
            self.pages, self.begins = pages, []

        def get(self, url, params=None, timeout=None, **kw):
            begin = int(params["begin"])
            self.begins.append(begin)
            items = [{"app_id": 100000000 + i} for i in self.pages.get(begin, [])]
            return Resp({"app_msg_info": {"item": items}})

    fake = FakeSession({0: range(50), 50: range(50, 70)})
    monkeypatch.setattr(mp_draft, "session_from", lambda a: fake)
    ids, complete = mp_draft.list_draft_ids(MPAccount(token="t", bizuin="1"))
    assert complete is True and len(ids) == 70
    assert fake.begins == [0, 50]


def test_list_draft_ids_stops_at_limit_without_claiming_complete(monkeypatch):
    """到上限还没翻到底 → complete=False，调用方不能据此认定某篇已删。"""
    class Resp:
        def __init__(self, data):
            self.text = __import__("json").dumps(data)

    class FakeSession:
        def get(self, url, params=None, timeout=None, **kw):
            begin = int(params["begin"])
            items = [{"app_id": 100000000 + i} for i in range(begin, begin + 50)]
            return Resp({"app_msg_info": {"item": items}})

    monkeypatch.setattr(mp_draft, "session_from", lambda a: FakeSession())
    ids, complete = mp_draft.list_draft_ids(
        MPAccount(token="t", bizuin="1"), limit=100)
    assert complete is False and len(ids) == 100


def test_list_draft_ids_stops_when_page_adds_nothing(monkeypatch):
    """平台重复返回同一页时立刻停，别无限空转。"""
    class Resp:
        def __init__(self, data):
            self.text = __import__("json").dumps(data)

    class FakeSession:
        def __init__(self):
            self.calls = 0

        def get(self, url, params=None, timeout=None, **kw):
            self.calls += 1
            items = [{"app_id": 100000000 + i} for i in range(50)]  # 每页都同样 50 条
            return Resp({"app_msg_info": {"item": items}})

    fake = FakeSession()
    monkeypatch.setattr(mp_draft, "session_from", lambda a: fake)
    ids, complete = mp_draft.list_draft_ids(MPAccount(token="t", bizuin="1"), limit=500)
    assert complete is False and len(ids) == 50
    assert fake.calls == 2, "第二次没有新条目就停"


# ---------------- 建稿后封面兜底（2026-10-27 实盘事故） ----------------
def test_browser_fallback_patches_cover(monkeypatch):
    """HTTP 失败退到浏览器时，浏览器路线不认 cover_url —— 必须事后补写。

    实测事故：草稿 100000163 / 100000147 建的都成功，封面却是空的，
    因为 create_draft_browser 的签名里根本没有 cover_url。
    """
    a = MPAccount(token="t", bizuin="1")
    monkeypatch.setattr(mp_draft, "_check_alive", lambda acct: None)
    monkeypatch.setattr(mp_draft, "create_draft_http",
                        lambda *x, **k: DraftResult(ok=False, step="接口返回",
                                                    error="ret=200002"))
    monkeypatch.setattr(mp_draft, "create_draft_browser",
                        lambda *x, **k: DraftResult(ok=True, media_id="999",
                                                    via="browser"))
    calls = []

    def fake_update(acct, mid, title, html, digest="", author="", cover_url=""):
        calls.append((mid, cover_url))
        return DraftResult(ok=True, media_id=mid)

    monkeypatch.setattr(mp_draft, "update_draft_http", fake_update)
    monkeypatch.setattr(mp_draft, "_draft_cover_state",
                        lambda *x, **k: True)
    r = mp_draft.create_draft(a, "标题", "<p>正文</p>", cover_url="https://cover")
    assert r.ok and r.via == "browser"
    assert calls == [("999", "https://cover")], "浏览器建稿后必须用同一封面补写"


def test_http_create_cover_missing_is_repaired(monkeypatch):
    """HTTP 建稿 ret=0 也可能没落上封面（坏 URL），复查为空要补写。"""
    a = MPAccount(token="t", bizuin="1")
    monkeypatch.setattr(mp_draft, "_check_alive", lambda acct: None)
    monkeypatch.setattr(mp_draft, "create_draft_http",
                        lambda *x, **k: DraftResult(ok=True, media_id="123",
                                                    via="http"))
    calls = []

    def fake_update(acct, mid, title, html, digest="", author="", cover_url=""):
        calls.append(cover_url)
        return DraftResult(ok=True, media_id=mid)

    states = iter([False, True])
    monkeypatch.setattr(mp_draft, "update_draft_http", fake_update)
    monkeypatch.setattr(mp_draft, "_draft_cover_state",
                        lambda *x, **k: next(states))
    r = mp_draft.create_draft(a, "标题", "<p>正文</p>", cover_url="https://cover")
    assert r.ok
    assert calls == ["https://cover"]


def test_no_cover_url_makes_no_extra_requests(monkeypatch):
    """没给封面时不做任何额外读/写（老行为，测试也跑得快）。"""
    a = MPAccount(token="t", bizuin="1")
    monkeypatch.setattr(mp_draft, "_check_alive", lambda acct: None)
    monkeypatch.setattr(mp_draft, "create_draft_http",
                        lambda *x, **k: DraftResult(ok=True, media_id="123",
                                                    via="http"))
    monkeypatch.setattr(mp_draft, "_draft_cover_state",
                        lambda *x, **k: pytest.fail("没封面不该去读封面"))
    monkeypatch.setattr(mp_draft, "update_draft_http",
                        lambda *x, **k: pytest.fail("没封面不该回写"))
    assert mp_draft.create_draft(a, "标题", "<p>正文</p>").ok


def test_fingerprint_prefers_account_fingerprint(monkeypatch):
    """从号续/浏览器导入的指纹要优先用，保证和登录上下文一致。"""
    monkeypatch.delenv("MP_FINGERPRINT", raising=False)
    a = mp_draft.MPAccount(token="t", bizuin="111", fingerprint="f" * 32)
    assert mp_draft._fingerprint(a) == "f" * 32
