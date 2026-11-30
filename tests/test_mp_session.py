"""自研 mp 投放层的登录态模块测试(全离线, 不联网)。"""
import time

import pytest

from publishers import mp_session, mp_store
from publishers.mp_session import MPAccount, MPLoginError


@pytest.fixture(autouse=True)
def _fixed_key(monkeypatch):
    """固定加密密钥: 既保证确定性, 也避免测试往 .env 里自动写 key。"""
    from cryptography.fernet import Fernet

    import config.settings as cs
    monkeypatch.setattr(cs.settings, "mp_enc_key", Fernet.generate_key().decode())
    mp_session.reset_key_cache()
    yield
    mp_session.reset_key_cache()


@pytest.fixture
def tmpdb(tmp_path, monkeypatch):
    """指向临时库, 不碰项目库。"""
    import config.settings as cs
    p = str(tmp_path / "mp_test.db")
    monkeypatch.setattr(cs.settings, "db_path", p)
    return p


# ---------- 加密 roundtrip ----------
def test_encrypt_decrypt_roundtrip():
    obj = {"cookies": {"data_ticket": "abc123", "slave_user": "xyz"}}
    blob = mp_session._encrypt(obj)
    assert isinstance(blob, str)
    assert "abc123" not in blob, "cookie 不能明文落盘"
    assert blob.startswith("gAAAAA"), f"应走 Fernet 加密, 实际: {blob[:12]}"
    assert mp_session._decrypt(blob) == obj


def test_decrypt_garbage_returns_none():
    assert mp_session._decrypt("") is None
    assert mp_session._decrypt("!!!not-a-token!!!") is None


def test_key_is_cached_across_calls():
    a = mp_session._encrypt({"x": 1})
    b = mp_session._encrypt({"x": 1})
    assert mp_session._decrypt(a) == {"x": 1}
    assert mp_session._decrypt(b) == {"x": 1}


# ---------- probe 不联网时的表现 ----------
def test_probe_without_cookies():
    ok, msg = mp_session.probe(MPAccount(name="空号"))
    assert ok is False
    assert "扫码" in msg


def test_relogin_hint_mentions_command():
    a = MPAccount(name="我的号", bizuin="123")
    hint = mp_session.relogin_hint(a)
    assert "mplogin" in hint and "我的号" in hint


# ---------- cookie 导入 ----------
@pytest.mark.parametrize("raw,expect", [
    ("a=1; b=2", {"a": "1", "b": "2"}),
    ("a=1\nb=2\n", {"a": "1", "b": "2"}),
    ('{"a":"1","b":"2"}', {"a": "1", "b": "2"}),
    ("a=1; b=", {"a": "1"}),          # 空值丢弃
    ("garbage", {}),
    ("", {}),
])
def test_parse_cookie_formats(raw, expect):
    assert mp_session.parse_cookie(raw) == expect


def test_mask_cookie_never_leaks_full_value():
    c = {"data_ticket": "SECRET-VALUE-1234", "bizuin": "999999"}
    m = mp_session.mask_cookie(c)
    assert "SECRET-VALUE-1234" not in m, "日志里不能出现完整 cookie 值"
    assert m.startswith("data_ticket=SECR")


def test_import_cookie_rejects_garbage_without_network():
    with pytest.raises(MPLoginError) as ei:
        mp_session.import_cookie("完全不是 cookie", log=lambda *a: None)
    assert ei.value.step == "解析cookie"


def test_keepalive_without_cookies():
    ok, msg, changed = mp_session.keepalive(MPAccount(name="空"))
    assert ok is False and changed is False
    assert "扫码" in msg or "导入" in msg


# ---------- token 提取 ----------
@pytest.mark.parametrize("text,expect", [
    ('{"redirect_url":"https://mp.weixin.qq.com/cgi-bin/home?t=home/index&lang=zh_CN&token=1234567890"}',
     "1234567890"),
    ('redirect_url = "https://mp.weixin.qq.com/home?token=987654321"', "987654321"),
    ('nothing', ""),
])
def test_token_from_redirect(text, expect):
    assert mp_session.token_from_redirect(text) == expect


# ---------- 根目录页取 token(2026-10-22 修复的核心) ----------
class _FakeResp:
    def __init__(self, text="", status_code=200, url=""):
        self.text, self.status_code, self.url = text, status_code, url


class _FakeSession:
    """按 URL 特征返回预置响应的假 session(带 params 拼 URL, 模拟 requests)。"""

    def __init__(self, root_text="", appmsg_text=""):
        self.root_text, self.appmsg_text = root_text, appmsg_text
        self.requested = []

    def get(self, url, **kw):
        params = kw.get("params") or {}
        full = url
        if params:
            from urllib.parse import urlencode
            full = url + ("&" if "?" in url else "?") + urlencode(params)
        self.requested.append(full)
        if "/cgi-bin/" in full:
            return _FakeResp(self.appmsg_text, url=full)
        return _FakeResp(self.root_text, url=full)


ROOT_HTML = ('<script>window.wx = {uin: "3686452923"};</script>'
             'commonData = {data: {t: "1468566317" || "0", '
             'user_info: {nick_name: "干嘛呢8289"}}};'
             '<a href="/cgi-bin/home?token=1468566317">')


def test_fetch_root_token_from_common_data():
    """根目录页的 token=1468566317 必须被抠出来。"""
    s = _FakeSession(root_text=ROOT_HTML)
    assert mp_session.fetch_root_token(s) == "1468566317"


def test_fetch_root_token_absent_when_logged_out():
    """登录页没有 token(扫码页), 应返回空串而不是瞎编。"""
    s = _FakeSession(root_text="<html>请扫码登录 qrcode</html>")
    assert mp_session.fetch_root_token(s) == ""


def test_fetch_root_token_network_error_returns_empty():
    class _Boom:
        def get(self, url, **kw):
            raise ConnectionError("boom")

    assert mp_session.fetch_root_token(_Boom()) == ""


def test_extract_token_prefers_root_page():
    """extract_token 第一源就是根目录页 —— 老代码漏了它才导入必失败。"""
    s = _FakeSession(root_text=ROOT_HTML)
    assert mp_session.extract_token(s) == "1468566317"
    assert s.requested and s.requested[0].endswith("mp.weixin.qq.com/")


def test_extract_token_falls_back_to_cgi_probes():
    """根页没有 token 时(极端老会话), 仍走 cgi-bin 页面正则兜底。"""
    probe_html = ('<html><script>location.href='
                  '"/cgi-bin/home?t=home/index&lang=zh_CN&token=7777777777"'
                  '</script></html>')
    s = _FakeSession(root_text="<html>no token here</html>",
                     appmsg_text=probe_html)
    assert mp_session.extract_token(s) == "7777777777"


# ---------- "请重新登录"页识别(防 probe 假阳性) ----------
RELOGIN_HTML = ('<html><body><h2>请重新<a id="jumpUrl" href='
                '"/cgi-bin/loginpage?url=%2Fcgi-bin%2Fhome">登录</a></h2>'
                '<script>var ret="200040";</script></body></html>')


def test_looks_logged_out_catches_csrf_page():
    """不带 token 打 /cgi-bin/* 会拿到 ret=200040 的"请重新登录"页 ——
    老代码只查 action=login 会漏判, 导致过期 cookie 被 probe 放过。"""
    assert mp_session._looks_logged_out(RELOGIN_HTML) is True


def test_looks_logged_out_false_on_real_page():
    real = ('<html><script>window.wx={uin:"3686452923"}</script>'
            '<div class="nickname">干嘛呢8289</div></html>')
    assert mp_session._looks_logged_out(real) is False


def test_probe_passes_with_root_token():
    """有根页 token 且后台页正常 => probe 有效(回归: 导入新号的场景)。"""
    acct = MPAccount(name="号C", bizuin="3686452923",
                     cookies={"slave_sid": "x", "data_ticket": "y"})
    s = _FakeSession(root_text=ROOT_HTML,
                     appmsg_text='<html>appmsg list ok</html>')
    import unittest.mock as mock
    with mock.patch.object(mp_session, "session_from", lambda a: s):
        ok, msg = mp_session.probe(acct)
    assert ok is True, msg
    # 关键: 打 appmsg 时必须带上 token 参数(CSRF 校验)
    assert any("token=1468566317" in u for u in s.requested), \
        f"请求没带 token: {s.requested}"


def test_probe_fails_when_root_has_no_token():
    """根页没有 token => 直接判失效, 不再被假页面骗过。"""
    acct = MPAccount(name="死号", cookies={"slave_sid": "x"})
    s = _FakeSession(root_text="<html>扫码登录</html>")
    import unittest.mock as mock
    with mock.patch.object(mp_session, "session_from", lambda a: s):
        ok, msg = mp_session.probe(acct)
    assert ok is False
    assert "token" in msg


# ---------- 通用错误页识别(2026-11-27 实测的第三种失效形态) ----------
ERRORPAGE_HTML = ('<link href="https://res.wx.qq.com/mpres/zh_CN/htmledition/'
                  'js/layout/error.79944737.css" rel="stylesheet">'
                  '<!DOCTYPE html><html><head></head><body>'
                  '<div class="weui-desktop-dialog">'
                  '<p class="weui-desktop-dialog__desc">登录超时， 请重新登录</p>'
                  '</div></body></html>')


def test_looks_error_page_catches_timeout_page():
    """cookie 全过期后 list 接口返回 HTTP 200 + error.css + "登录超时"页,
    既不是登录页也不是 200003 JSON —— 必须单独识别。"""
    assert mp_session._looks_error_page(ERRORPAGE_HTML) is True


def test_looks_error_page_false_on_normal_page():
    real = ('<html><script>window.wx={uin:"3686452923"}</script>'
            '<div class="nickname">干嘛呢8289</div></html>')
    assert mp_session._looks_error_page(real) is False


def test_probe_fails_on_error_page_even_with_token():
    """回归 2026-11-27: 三个号 probe 全部假阳性放行, 到建草稿才报 200003。
    错误页形态必须直接判死。"""
    acct = MPAccount(name="死号B", bizuin="3686452923",
                     cookies={"slave_sid": "x", "data_ticket": "y"})
    s = _FakeSession(root_text=ROOT_HTML, appmsg_text=ERRORPAGE_HTML)
    import unittest.mock as mock
    with mock.patch.object(mp_session, "session_from", lambda a: s):
        ok, msg = mp_session.probe(acct)
    assert ok is False
    assert "重新扫码" in msg


# ---------- 自动续期: token 轮换 + 4 天滚动窗口 ----------
class _Cookie:
    def __init__(self, name, value, expires=None):
        self.name, self.value, self.expires = name, value, expires


class _RenewSession:
    """续期测试桩: 根页给 token, home 页正常, 带可轮换的 cookie。"""

    def __init__(self, root_token, cookies=None):
        self.root_token = root_token
        self.cookies = list(cookies or [])
        self.visited = []

    def get(self, url, **kw):
        self.visited.append(url)
        if "/cgi-bin/" in url:
            return _FakeResp("<html>home ok</html>", url=url)
        return _FakeResp(f'<script>token={self.root_token}</script>', url=url)


def test_refresh_token_updates_account_when_rotated():
    acct = MPAccount(name="号X", cookies={"slave_sid": "x"}, token="111111111")
    s = _RenewSession("222222222")
    token, changed = mp_session.refresh_token(acct, s)
    assert token == "222222222" and changed is True
    assert acct.token == "222222222", "存库 token 必须刷掉, 否则建草稿会 412"


def test_refresh_token_no_change_when_stable():
    acct = MPAccount(name="号X", cookies={"slave_sid": "x"}, token="111111111")
    s = _RenewSession("111111111")
    token, changed = mp_session.refresh_token(acct, s)
    assert token == "111111111" and changed is False


def test_refresh_token_keeps_old_when_root_has_none():
    acct = MPAccount(name="号X", cookies={"slave_sid": "x"}, token="111111111")
    s = _RenewSession("")
    token, changed = mp_session.refresh_token(acct, s)
    assert token == "111111111" and changed is False


def test_keepalive_reports_sliding_window_days():
    """续期成功时要报出剩余天数(4 天滚动窗口的可观测性)。"""
    import time as _t
    acct = MPAccount(name="号Y", cookies={"slave_sid": "sid", "data_ticket": "t"},
                     token="111111111")
    s = _RenewSession("111111111", cookies=[
        _Cookie("data_ticket", "t", _t.time() + 3.5 * 86400),
        _Cookie("slave_sid", "sid", _t.time() + 3.5 * 86400),
    ])
    import unittest.mock as mock
    with mock.patch.object(mp_session, "session_from", lambda a: s):
        ok, msg, changed = mp_session.keepalive(acct)
    assert ok is True, msg
    assert "会话剩余 3.5 天" in msg
    assert changed is False, "cookie 值没变就不该触发落库"


def test_keepalive_token_rotation_marks_changed_for_save():
    """token 轮换也算 changed, 调用方才会落库。"""
    acct = MPAccount(name="号Z", cookies={"slave_sid": "x"}, token="111111111")
    s = _RenewSession("999999999")
    import unittest.mock as mock
    with mock.patch.object(mp_session, "session_from", lambda a: s):
        ok, msg, changed = mp_session.keepalive(acct)
    assert ok is True and changed is True
    assert "token 已轮换" in msg


def test_keepalive_detects_dead_session():
    acct = MPAccount(name="死号", cookies={"slave_sid": "x"})
    s = _FakeSession(root_text=ROOT_HTML, appmsg_text=RELOGIN_HTML)
    import unittest.mock as mock
    with mock.patch.object(mp_session, "session_from", lambda a: s):
        ok, msg, changed = mp_session.keepalive(acct)
    assert ok is False
    assert "失效" in msg and changed is False


# ---------- 存储 roundtrip ----------
def test_store_save_and_reload(tmpdb):
    a = MPAccount(name="测试号", bizuin="777", nickname="昵称A",
                  cookies={"data_ticket": "T0ken"}, token="99887")
    a.updated_at = time.time()
    aid = mp_store.save(a)
    assert aid > 0

    got = mp_store.get(aid)
    assert got is not None and got.bizuin == "777"
    assert got.cookies == {"data_ticket": "T0ken"}, "cookie 应原样解回"
    assert got.token == "99887"

    # 同一 bizuin 再存 = 覆盖, 不堆行
    a.cookies = {"data_ticket": "NEW"}
    mp_store.save(a)
    rows = mp_store.list_all()
    assert len(rows) == 1 and rows[0].cookies["data_ticket"] == "NEW"


def test_store_delete_and_default(tmpdb):
    a = MPAccount(name="号1", bizuin="1", cookies={"a": "b"}, token="t")
    i1 = mp_store.save(a)
    b = MPAccount(name="号2", bizuin="2", cookies={"c": "d"}, token="t")
    i2 = mp_store.save(b)

    mp_store.set_default(i2)
    d = mp_store.default()
    assert d is not None and d.bizuin == "2"

    assert mp_store.delete(i1) is True
    assert mp_store.delete(i1) is False
    assert len(mp_store.list_all()) == 1


# ---------- 错误可读性 ----------
def test_login_error_message_is_actionable():
    e = MPLoginError("startlogin", "ret=-1", "需人工抓包对齐")
    s = str(e)
    assert "startlogin" in s and "ret=-1" in s and "需人工抓包对齐" in s


# ---------- 密钥来源: 别重复往 .env 追加 ----------

def _fake_root(tmp_path, monkeypatch, content: str):
    """把 _project_root 指到临时目录, 并写一份 .env。"""
    (tmp_path / ".env").write_text(content, encoding="utf-8")
    monkeypatch.setattr(mp_session, "_project_root", lambda: tmp_path)
    return tmp_path / ".env"


def test_key_falls_back_to_env_file_when_settings_empty(tmp_path, monkeypatch):
    """settings 没读到 key 时, 要从 .env 文本里捞, 而不是生成新的。

    ★ 这是踩过的坑: 生成新 key 会让已存的 cookie 全部解不开, 两个号得重新扫码。
    """
    from cryptography.fernet import Fernet

    import config.settings as cs
    good = Fernet.generate_key().decode()
    envf = _fake_root(tmp_path, monkeypatch,
                      f"WX_APPID=x\nMP_ENC_KEY={good}\n")
    monkeypatch.setattr(cs.settings, "mp_enc_key", "")
    mp_session.reset_key_cache()

    got = mp_session._load_or_make_key()

    assert got == good.encode(), "应当复用 .env 里已有的 key"
    text = envf.read_text(encoding="utf-8")
    assert text.count("MP_ENC_KEY=") == 1, "不该追加第二条 MP_ENC_KEY"


def test_key_takes_last_occurrence_and_never_duplicates(tmp_path, monkeypatch):
    """一个 .env 里有重复 MP_ENC_KEY 时, 取最后一条(与 python-dotenv 一致)。"""
    from cryptography.fernet import Fernet

    import config.settings as cs
    a, b = Fernet.generate_key().decode(), Fernet.generate_key().decode()
    envf = _fake_root(tmp_path, monkeypatch,
                      f"MP_ENC_KEY={a}\n\nMP_ENC_KEY={b}\n")
    monkeypatch.setattr(cs.settings, "mp_enc_key", "")
    mp_session.reset_key_cache()

    assert mp_session._load_or_make_key() == b.encode()
    assert envf.read_text(encoding="utf-8").count("MP_ENC_KEY=") == 2, \
        "已有 key 时不该再追加"


def test_key_generated_only_when_env_truly_has_none(tmp_path, monkeypatch):
    """.env 里一条都没有时才生成, 且只写一条。"""
    import config.settings as cs
    envf = _fake_root(tmp_path, monkeypatch, "WX_APPID=x\n")
    monkeypatch.setattr(cs.settings, "mp_enc_key", "")
    mp_session.reset_key_cache()

    got = mp_session._load_or_make_key()

    assert len(got) > 0
    text = envf.read_text(encoding="utf-8")
    assert text.count("MP_ENC_KEY=") == 1
    # 生成的 key 能正常加解密
    blob = mp_session._encrypt({"cookies": {"k": "v"}})
    assert mp_session._decrypt(blob) == {"cookies": {"k": "v"}}


def test_sess_applies_proxy_and_ua_headers(monkeypatch):
    """mp 后台请求必须能走固定代理，并带与 UA 一致的 sec-ch-ua。"""
    from config.settings import settings

    monkeypatch.setattr(settings, "mp_proxy", "socks5://u:p@127.0.0.1:1080")
    monkeypatch.setattr(
        mp_session, "UA",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36")
    s = mp_session._sess()
    assert s.proxies["http"] == "socks5://u:p@127.0.0.1:1080"
    assert s.proxies["https"] == "socks5://u:p@127.0.0.1:1080"
    assert "Chrome/140" in s.headers["User-Agent"]
    assert '"140"' in s.headers["sec-ch-ua"]
    assert s.headers["sec-ch-ua-platform"] == '"Windows"'


def test_chromium_proxy_normalizes_socks5h():
    """Chromium 不认 socks5h://，启动浏览器时必须转成 socks5://。

    ★ 2026-11-30 实测：Playwright 内置 Chromium **不支持带账号密码的 socks5**，
    直接抛 `Browser does not support socks5 proxy authentication`。同一端口
    同时接受 HTTP CONNECT，所以带认证时改 `http://`；不带认证仍保持 socks5。
    """
    from publishers.mp_session import chromium_proxy

    assert chromium_proxy("socks5h://u:p@host.example:1080") == {
        "server": "http://host.example:1080", "username": "u", "password": "p"}
    assert chromium_proxy("socks5h://host.example:1080")["server"] == "socks5://host.example:1080"
    assert chromium_proxy("socks5://host:1080")["server"] == "socks5://host:1080"
    assert chromium_proxy("socks5://host:1080", has_auth=True)["server"] == "http://host:1080"
    assert chromium_proxy("http://host:8080")["server"] == "http://host:8080"
    assert chromium_proxy("") is None


def test_browser_profile_is_stable_and_distinct():
    """每个号要有自己稳定的浏览器身份，避免多号同指纹。"""
    from publishers import mp_session

    a = mp_session.browser_profile("biz-1")
    assert a == mp_session.browser_profile("biz-1")
    bs = [mp_session.browser_profile(f"biz-{i}") for i in range(8)]
    combos = {(x["ua"], tuple(x["viewport"].values())) for x in bs}
    assert len(combos) >= 3
    assert all(x["locale"] == "zh-CN" and x["timezone_id"] == "Asia/Shanghai"
               for x in bs)


def test_browser_profile_assigns_proxy_from_pool(monkeypatch):
    from config.settings import settings
    from core import db as core_db
    from publishers import mp_session

    # 只测 MP_PROXY_POOL 回退；真实库里可能已有号续导入的代理，
    # 不隔离的话池表优先，断言会落到真实代理上。
    monkeypatch.setattr(core_db, "list_proxies", lambda *a, **k: [])
    monkeypatch.setattr(settings, "mp_proxy_pool",
                        "socks5://p1:1,socks5://p2:2")
    p = mp_session.browser_profile("biz-1")
    assert p["proxy"] in {"socks5://p1:1", "socks5://p2:2"}


def test_session_from_applies_account_identity(monkeypatch):
    """HTTP 请求必须用账号自己的 UA/代理（和登录浏览器一致）。"""
    from config.settings import settings
    from publishers import mp_session

    monkeypatch.setattr(settings, "mp_proxy", "")
    ua = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/139.0.0.0 Safari/537.36")
    acct = mp_session.MPAccount(name="号X", ua=ua,
                                proxy="socks5://u:p@1.2.3.4:1080",
                                cookies={"a": "b"})
    s = mp_session.session_from(acct)
    assert s.headers["User-Agent"] == ua
    assert s.proxies["https"] == "socks5://u:p@1.2.3.4:1080"
    assert '"139"' in s.headers["sec-ch-ua"]


def test_key_persists_to_home_when_frozen(tmp_path, monkeypatch):
    """打包后 _project_root 是临时解包目录，key 必须写 GZH_HOME。"""
    import config.settings as cs

    home = tmp_path / "home"
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.setattr(cs, "HOME", home)
    monkeypatch.setattr(mp_session.sys, "frozen", True, raising=False)
    monkeypatch.setattr(cs.settings, "mp_enc_key", "")
    monkeypatch.setattr(mp_session, "_project_root", lambda: project)
    mp_session.reset_key_cache()

    k1 = mp_session._load_or_make_key()
    envf = home / ".env"
    assert envf.exists(), "key 必须落在 GZH_HOME/.env"
    assert f"MP_ENC_KEY={k1.decode()}" in envf.read_text(encoding="utf-8")
    assert not (project / ".env").exists(), "不能写进临时解包目录"

    mp_session.reset_key_cache()
    assert mp_session._load_or_make_key() == k1, "重启后必须复用同一个 key"
