"""贴吧 App 协议发帖的报文构造回归。

这些断言锁的是**字段号与空值语义**，不是实现细节：

- 字段号错了 → 服务端报「参数缺失」而不是报错位置，排查成本极高
- 空值不省略 → proto3 里显式发一个空 field 等于"传了空值"，
  服务端会当成用户真的填了空，行为与"没填"不同

来源见 `tools/tieba_publish.py` 模块 docstring（TiebaLite + tbclient.protobuf）。
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.tieba_publish import (  # noqa: E402
    APP_UA,
    _f_int,
    _f_msg,
    _f_str,
    build_add_post,
    build_add_thread,
    classify_protocol_error,
    parse_proto,
)


class _FakeAcc:
    """只提供 build_* 会读到的属性。故意不用 aiotieba 的 Account ——
    测试不该依赖网络库的构造流程。"""

    BDUSS = "bduss" * 40
    cuid = "cuid-test-0001"
    cuid_galaxy2 = "galaxy2-test-0001"
    c3_aid = "c3-test-0001"
    client_id = "wappc_1700000000000_1"


class _FakeClient:
    account = _FakeAcc()


def _data_of(payload: bytes) -> dict:
    """剥掉 AddThreadReqIdl 外层（data=1），拿到 DataReq。"""
    top = parse_proto(payload)
    assert 1 in top, "外层缺少 data(field=1)"
    assert isinstance(top[1], bytes)
    return parse_proto(top[1])


def test_add_post_vcode_fields_13_14_15() -> None:
    """★ 回帖 309731 的 vcode 族 13/14/15(2026-11-28 联网实证补回)。

    Dilettante258 的 JS 裁剪版 AddPostReqIdl 没列 13/14/15(没实现答题),
    曾据此误判"回帖无 vcode 字段、出码无解"。全量 proto
    n0099/tbclient.protobuf java/AddPost/DataReq.java 证实 13=vcode /
    14=vcode_md5 / 15=vcode_type 与 AddThread 同族同号。这里钉死字段号。
    """
    payload = build_add_post(
        _FakeClient(), fid=1114324, kw="网盘资源", tid=11235719941,
        content="针对帖子的短评", tbs="abcdef0123456789abcdef01",
        vcode="stk-token-xyz", vcode_md5="md5-abc", vcode_type="6")
    data = _data_of(payload)
    assert data.get(13) == b"stk-token-xyz", "field13=vcode(stk) 字段号错"
    assert data.get(14) == b"md5-abc", "field14=vcode_md5 字段号错"
    assert data.get(15) == b"6", "field15=vcode_type 字段号错"
    # 业务字段不能被 vcode 挤错族
    assert data.get(45) == b"11235719941", "tid 仍在 45"
    assert data.get(30) == "网盘资源".encode(), "kw 仍在 30"
    assert data.get(44) == b"1114324", "fromFourmId 仍在 44"


def test_add_post_omits_vcode_when_empty() -> None:
    """无 vcode 时 13/14/15 必须整个省掉(proto3 空串语义),不发送空值。"""
    payload = build_add_post(
        _FakeClient(), fid=1114324, kw="网盘资源", tid=11235719941,
        content="短评", tbs="abcdef0123456789abcdef01")
    data = _data_of(payload)
    for field in (13, 14, 15):
        assert field not in data, f"空 vcode 不该带 field {field}"


def test_decode_response_extracts_post_anti_info() -> None:
    """★ errno=5 时 PostAntiInfo 在 data.14(不是顶层),_decode_response 要摘出来。

    以前只摘 data 的 2/3/5,误判"响应没票据",其实票据一直在 data.14。
    """
    from tools.tieba_publish import _decode_response

    # 手工构造顶层{1:err, 2:{14: anti}} 的 proto 响应
    anti = b"".join([
        _f_str(4, "md5-value-123"),      # vcode_md5
        _f_str(6, "6"),                  # vcode_type
        _f_str(12, "http://tieba.baidu.com/aiCode?x=1"),  # pic_url
    ])
    data = b"".join([
        _f_str(2, "11235719941"),        # tid
        _f_msg(14, anti),                # PostAntiInfo
    ])
    body = b"".join([
        _f_msg(1, _f_int(1, 5) + _f_str(2, "验证码不正确")),  # err
        _f_msg(2, data),
    ])
    result = _decode_response(body)
    assert result.get("errno") == 5
    v = result.get("vcode") or {}
    assert v.get("vcode_md5") == "md5-value-123"
    assert v.get("vcode_type") == "6"
    assert v.get("pic_url", "").startswith("http://tieba.baidu.com/aiCode")


def test_empty_string_field_is_omitted() -> None:
    """proto3 语义：空串等同未设置，必须整个字段省掉。"""
    assert _f_str(38, "") == b""
    assert _f_str(38, None) == b""
    assert _f_str(19, "正文") != b""


def test_add_thread_field_numbers() -> None:
    payload = build_add_thread(
        _FakeClient(), fid=170510, kw="内蒙古师范大学",
        title="标题甲", content="正文乙", tbs="abcdef0123456789abcdef01",
    )
    data = _data_of(payload)

    assert data[4].decode() == "abcdef0123456789abcdef01", "tbs 应在 DataReq.field 4"
    assert data[19].decode() == "正文乙", "content 应在 field 19"
    assert data[26].decode() == "170510", "fid 应在 field 26 且为字符串"
    assert data[27].decode() == "内蒙古师范大学", "kw 应在 field 27"
    assert data[38].decode() == "标题甲", "title 应在 field 38"
    assert data[41].decode() == "1", "有标题时 is_ntitle 应为 1"


def test_add_thread_common_carries_auth() -> None:
    """BDUSS 与 tbs 都在 CommonReq 里，缺一个都会被判未登录。"""
    payload = build_add_thread(
        _FakeClient(), fid=1, kw="x", title="t", content="c",
        tbs="tbs-xyz",
    )
    common = parse_proto(_data_of(payload)[1])

    assert common[10] == _FakeAcc.BDUSS.encode(), "CommonReq.BDUSS 在 field 10"
    assert common[11] == b"tbs-xyz", "CommonReq.tbs 在 field 11"
    assert common[1] == 2, "_client_type 必须是 2(Android)"
    assert common[7] == _FakeAcc.cuid.encode(), "cuid 在 field 7"


def test_add_thread_empty_title_still_encodes_kw_fid() -> None:
    """空标题时只省 title，别的字段不能跟着丢 —— 否则服务端会先报
    「吧不存在」而不是「标题为空」，把人引到错误的排查方向。"""
    data = _data_of(build_add_thread(
        _FakeClient(), fid=1086, kw="广东工业大学", title="", content="", tbs="t"))
    assert 38 not in data
    assert data[26].decode() == "1086"
    assert data[27].decode() == "广东工业大学"


def test_add_post_uses_tid_field() -> None:
    """★ 2026-11-18 逆向修正：回帖的 tid 在 **field 45**，不是 16。

    老断言锁的是 `data[16] == tid` —— 而 AddPost 的 16 是 `vcodeTag`
    （真机固定 "12"）。正是这条错误断言让 `errno=300000` 被误读成
    "报文没对上、只能等抓包"：tid 被塞进验证码版本位，服务端根本不知道
    要回哪个帖。字段表见 `docs/reverse_spec_2026-11-18.md` §2.4
    （源：`Dilettante258/tieba.js` generated proto，可逐字节核对）。
    """
    data = _data_of(build_add_post(
        _FakeClient(), fid=1086, kw="广东工业大学", tid=11189458738,
        content="回帖正文", tbs="t"))
    assert data[45].decode() == "11189458738", "回帖的 tid 在 field 45"
    assert data[30].decode() == "广东工业大学", "kw 在 field 30（不是 27）"
    assert data[44].decode() == "1086", "fromFourmId 在 44，必须与 fid 同值"
    assert data[26].decode() == "1086", "fid 在 26 且为字符串"
    assert data[19].decode() == "回帖正文"
    assert data[16].decode() == "12", "16 是 vcodeTag，真机固定 12"
    assert 27 not in data, "27 不是 AddPost 的字段，出现即为错族回归"


def test_add_post_does_not_send_tbs_in_datareq() -> None:
    """tbs 只在 CommonReq(11) 发一份 —— DataReq 没有 tbs 字段。

    老实现多发了 `_f_str(4, tbs)`：AddPost 的 4 不在字段表里，纯空转。
    它同时会掩盖一个真问题：以为"tbs 发了两次就一定对"，其实一次都没对。
    """
    data = _data_of(build_add_post(
        _FakeClient(), fid=1, kw="x", tid=2, content="c", tbs="tbs-abc"))
    assert 4 not in data, "DataReq 不该有 field 4"
    assert parse_proto(data[1])[11] == b"tbs-abc", "tbs 必须在 CommonReq 11"


def test_response_decoder_reads_errno_and_tid() -> None:
    """模拟 AddThreadResIdl{error=1{errorno=1}, data=2{tid=2}}。

    ★ errorno 是 int32，必须按 varint 编码；用字符串编码会解成 bytes，
      于是"被拒绝"会被读成一个永远不等于 0 的字节串 —— 判因逻辑就废了。
    """
    from tools.tieba_publish import _decode_response, _f_int

    error = _f_int(1, 230020) + _f_str(2, "标题为空")
    body = _tag(1) + _vint(len(error)) + error
    result = _decode_response(body)
    assert result["errno"] == 230020, "errno 必须解出来，否则无法判因"
    assert result["errmsg"] == "标题为空"

    data = _f_str(2, "11189458738") + _f_str(5, "发送成功")
    ok = _tag(2) + _vint(len(data)) + data
    result = _decode_response(ok)
    assert result["tid"] == "11189458738"
    assert result["msg"] == "发送成功"


def test_user_agent_is_not_the_library_name() -> None:
    """★ 形态纪律：默认 UA `aiotieba/x.y.z` 等于在每个请求头上写明
    「这是脚本库」。协议层再对，这一条也会把人认出来。"""
    assert "aiotieba" not in APP_UA.lower()
    assert APP_UA.startswith("bdtb for Android")


def test_plain_text_strips_html_but_keeps_content() -> None:
    """只发文字：标签要剥，内容一个字都不能少。"""
    from tools.tieba_publish import plain_text

    assert plain_text("<p>第一段</p><p>第二段</p>") == "第一段\n第二段"
    assert plain_text("第一行<br>第二行") == "第一行\n第二行"
    assert plain_text("<div><span>只有字</span></div>") == "只有字"


def test_plain_text_keeps_literal_angle_brackets() -> None:
    """★ 宽正则（见尖括号就删）会把正常内容吃掉。只认真标签名。"""
    from tools.tieba_publish import plain_text

    for s in ("成绩<300分", "a<b 时取小值", "分数<350 的都算低"):
        assert plain_text(s) == s, repr(plain_text(s))


def test_plain_text_unescapes_entities_after_stripping() -> None:
    """`&lt;p&gt;` 是用户想显示的字面 "<p>"，不能被当成标签剥掉。

    ★ 顺序一旦反过来（先 unescape 再剥标签），这种内容就会静默消失。
    """
    from tools.tieba_publish import plain_text

    assert plain_text("&lt;p&gt;是段落标签") == "<p>是段落标签"
    assert plain_text("a&nbsp;b") == "a b"
    assert plain_text("A&amp;B") == "A&B"


def test_plain_text_single_line_flattens_title() -> None:
    """标题里的换行会被平台截断，自己先压平；正文不受影响。"""
    from tools.tieba_publish import plain_text

    assert plain_text("第一行\n第二行", single_line=True) == "第一行 第二行"
    assert plain_text("第一行\n第二行") == "第一行\n第二行"


def test_plain_text_keeps_zero_width() -> None:
    """★ 零宽是抗查重手段，与"夹带 HTML"是两件事，剥掉等于把风控面打开。"""
    from tools.tieba_publish import plain_text

    assert "\u200b" in plain_text("考研资料\u200b整理")


def test_plain_text_collapses_blank_lines() -> None:
    from tools.tieba_publish import plain_text

    assert plain_text("A\n\n\n\nB") == "A\n\nB"
    assert plain_text("  \n A \n ") == "A"


def test_plain_text_strips_markdown_markers() -> None:
    """贴吧 / 微博不认 Markdown，`**` 与行首 `#` 会原样显示成噪音。"""
    from tools.tieba_publish import plain_text

    assert plain_text("**第一刀：高码率**") == "第一刀：高码率"
    assert plain_text("## 小标题\n正文") == "小标题\n正文"
    assert plain_text("用 `tbs` 取令牌") == "用 tbs 取令牌"


def test_plain_text_keeps_single_asterisk() -> None:
    """★ 单个 `*` 不碰：乘号、脚注都可能合法出现在文案里。"""
    from tools.tieba_publish import plain_text

    for s in ("2*3=6", "注意*这里", "价格 5*9 折"):
        assert plain_text(s) == s, repr(plain_text(s))


def test_empty_content_is_a_content_error_not_a_channel_error() -> None:
    """正文净化后为空 → 内容问题，**不许**被吞进"回退浏览器"那条通用分支。

    ★ 顺序一旦反了（EmptyContentError 排在 except Exception 之后），
      这条分支永远进不去，表现为"内容为空 → 白开一次浏览器 → 再失败一次"。
    """
    import inspect

    from app.adapters import tieba
    from tools.tieba_publish import EmptyContentError, plain_text

    assert issubclass(EmptyContentError, ValueError)
    assert plain_text("<p></p>") == "", "全是标签的内容净化后应为空"

    src = inspect.getsource(tieba.TiebaAdapter._publish_via_protocol)
    i_empty = src.find("except EmptyContentError")
    i_generic = src.find("except Exception")
    assert i_empty > 0, "adapter 必须显式捕 EmptyContentError"
    assert i_generic > 0
    assert i_empty < i_generic, "EmptyContentError 必须排在 except Exception 之前"


def _tag(field: int) -> bytes:
    from tools.tieba_publish import _tag as t
    return t(field, 2)


def _vint(n: int) -> bytes:
    from tools.tieba_publish import _vint as v
    return v(n)


# ---------------------------------------------------------------------------
# 归因（2026-11-12）：验证码 ≠ 账号判罚
# ---------------------------------------------------------------------------
def test_224011_is_captcha_not_account_penalty():
    """`errno=224011 交互需要验证码` 是**出口级**写动作拦截。

    实证：同一时刻同出口，同号的 get_self_info/get_posts 全正常、养号 5/5
    成功，只有"写"被要求验证。判成 need_verify 就是把好号判无期
    （need_verify 不在 HARMFUL_STATES，没人捞）——「飞鱼知州」一天内
    因为这个 bug 被误判两次。
    """
    assert classify_protocol_error(224011, "交互需要验证码") == "captcha"


def test_captcha_classified_by_errno_not_word():
    """判据是 errno；文案兜底只认「验证码」，不能拿「验证」二字当判据 ——
    "验证" 会同时命中滑块墙、账号申诉、验证墙等一堆不相干的东西。"""
    assert classify_protocol_error(224011, "") == "captcha"
    assert classify_protocol_error(0, "请完成验证码") == "captcha"
    assert classify_protocol_error(999999, "账号需要验证身份") == "unknown"


def test_ban_and_expired_are_not_captcha():
    """真判罚不能被 captcha 档吸走，否则封号会被当成"换个出口就好"。"""
    assert classify_protocol_error(340006, "您已被封禁") == "banned"
    assert classify_protocol_error(1, "请先登录") == "expired"


def test_error_map_captcha_maps_to_recoverable_state():
    """后备闸：即使某条路径漏了 `retry-later:` 前缀、把原始文案喂给
    `AccountHub.from_error`，「验证码」也不能落 need_verify。"""
    from app.services.account_hub import AccountHub

    assert AccountHub.from_error("tieba", "errno=224011 交互需要验证码") == "rate_limited"
    # 「验证」本身仍指向 need_verify（滑块墙/验证墙那类要人过）
    assert AccountHub.from_error("tieba", "出口被百度安全验证拦截") == "need_verify"


# ---------------------------------------------------------------------------
# 点赞（2026-11-18 打通）：agree 必须带楼层 pid
# ---------------------------------------------------------------------------
class _LikePost:
    def __init__(self, pid: int, floor: int, author_id: int):
        self.pid = pid
        self.floor = floor
        self.author_id = author_id


class _LikeUser:
    user_id = 999


class _LikeAcc:
    user = _LikeUser()


class _LikePosts(list):
    pass


class _LikeClient:
    account = _LikeAcc()

    def __init__(self, posts):
        self._posts = _LikePosts(posts)

    async def get_posts(self, tid, rn=10):
        return self._posts


def test_like_pid_skips_op_and_own_floors() -> None:
    """挑点赞楼层：跳过主楼（floor<=1）和自己的楼层。

    ★ 主楼 pid 打 content_type=1 会回 `3280005 您点赞的贴子不存在`（实测），
      自己赞自己是形态问题 + 刷量特征。这两条都得在挑选阶段挡掉，
      而不是发出去再按错误码兜。
    """
    import asyncio

    from app.adapters.tieba import TiebaAdapter

    client = _LikeClient([
        _LikePost(pid=111, floor=1, author_id=999),   # 主楼，必须跳过
        _LikePost(pid=222, floor=2, author_id=999),   # 自己的楼层，跳过
        _LikePost(pid=333, floor=3, author_id=555),   # 别人的楼层，正解
        _LikePost(pid=444, floor=4, author_id=555),
    ])
    ad = TiebaAdapter()
    for _ in range(8):        # 随机挑，多跑几次确认不会漏出 111/222
        pid = asyncio.run(ad._pick_like_pid(client, 1))
        assert pid in (333, 444), f"挑到了不该赞的楼层 pid={pid}"


def test_like_pid_respects_exclude() -> None:
    """换一层重试：排除列表必须生效，否则 3280001 会一直撞同一层。"""
    import asyncio

    from app.adapters.tieba import TiebaAdapter

    client = _LikeClient([
        _LikePost(pid=333, floor=3, author_id=555),
        _LikePost(pid=444, floor=4, author_id=555),
    ])
    ad = TiebaAdapter()
    pid = asyncio.run(ad._pick_like_pid(client, 1, exclude=[333]))
    assert pid == 444


def test_like_treats_already_liked_as_business_no() -> None:
    """3280001/3280005 是"业务否"，不许当异常抛给状态机。

    ★ 把"已经赞过"抛成异常，`AccountHub.from_error` 会按 unknown 给账号
      记一次莫名冷却 —— 用一个"已经赞过"去罚号，是最典型的归因倒挂。
    """
    import asyncio
    import inspect

    from app.adapters.tieba import TiebaAdapter

    src = inspect.getsource(TiebaAdapter._like_floor)
    assert "3280001" in src and "3280005" in src, "两个业务否必须显式识别"
    assert "raise" in src, "其它错误仍要上抛，不许吞成 False"

    # 行为侧：全不可赞时不抛异常，返回 False（安静跳过）
    class _BusyClient(_LikeClient):
        async def agree(self, tid, pid=0, **kw):
            from aiotieba.exception import TiebaServerError
            raise TiebaServerError(3280001, "您已经点过赞了")

    ad = TiebaAdapter()
    assert asyncio.run(ad._like_floor(_BusyClient([
        _LikePost(333, 3, 555), _LikePost(444, 4, 555)]), 1)) is False


if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    failed = 0
    for fn in tests:
        try:
            fn()
            print(f"  ✓ {fn.__name__}")
        except AssertionError as exc:
            failed += 1
            print(f"  ✗ {fn.__name__}: {exc}")
        except Exception as exc:                     # noqa: BLE001
            failed += 1
            print(f"  ✗ {fn.__name__}: {type(exc).__name__}: {exc}")
    print(f"\n{len(tests) - failed}/{len(tests)} 通过")
    raise SystemExit(1 if failed else 0)
