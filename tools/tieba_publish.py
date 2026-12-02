"""贴吧 App 协议发主题帖 / 回帖（纯协议，无浏览器，无 _BSK）。

协议来源（全部来自 GitHub 开源实现，非猜测）
==========================================

1. 端点 —— `zzc10086/TiebaLite` 4.0-dev
   `app/src/main/java/.../api/retrofit/interfaces/OfficialProtobufTiebaApi.kt`

       @POST("/c/c/thread/add?cmd=309730&format=protobuf")
       fun addThreadFlow(@Body body: MyMultipartBody): Flow<AddThreadResponse>

       @POST("/c/c/post/add?cmd=309731&format=protobuf")
       fun addPostFlow(@Body body: MyMultipartBody): Flow<AddPostResponse>

   host = `https://tiebac.baidu.com/`（同文件 RetrofitTiebaApi.kt 第 229/257 行）

2. 报文 —— `clb-128258/tbclient.protobuf` `proto/AddThread/`
   `AddThreadReqIdl{ data = 1 }`
   `DataReq{ common=1, tbs=4, anonymous=6, content=19, fid=26, kw=27,
             is_hide=29, title=38, is_ntitle=41 }`（全 string）
   `CommonReq{ _client_type=1, _client_version=2, _client_id=3, cuid=7,
               model=9, BDUSS=10, tbs=11, _os_version=25,
               cuid_galaxy2=32, c3_aid=35 }`
   返回 `AddThreadResIdl{ error=1, data=2 }`，`Error{ errorno=1, errmsg=2 }`，
   `DataRes{ tid=2, pid=3, msg=5 }`

3. 传输 + 签名 —— `lumina37/aiotieba` `core/http.py::pack_proto_request`
   multipart/form-data，**单 part**：`Content-Disposition: form-data;
   name="data"; filename="file"`，内容为 protobuf 二进制，且**不带
   Content-Type**。
   签名 —— `SortAndSignInterceptor.kt`：参数按 name 排序拼 `k=v` 后
   追加 `tiebaclient!!!` 取 MD5；**protobuf 作为 file part 不参与签名**。

★ 关键结论：这条路上**没有 `_BSK`**。`_BSK` 只出现在网页端
  `/c/c/thread/add_pc`。App 协议靠 BDUSS + tbs + sign，而 sign 的盐
  `tiebaclient!!!` 是公开常量，aiotieba 已完整实现（APP_SALT）。

用法
====
    # 零副作用探测：故意发空标题+空正文。服务端必拒，但错误码能说明
    # 协议是"解析成功后被业务规则拒绝"还是"根本没认出来"
    python tools/tieba_publish.py --account 4 --forum 广东工业大学 --probe

    # 真实发帖
    python tools/tieba_publish.py --account 4 --forum 广东工业大学 \
        --title "标题" --content "正文" --confirm
"""

from __future__ import annotations

import argparse
import asyncio
import html
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import aiotieba  # noqa: E402
import yarl  # noqa: E402

from vendor._compat import APP_UA  # noqa: E402  (UA 单一真源,别在本文件再抄一份)

# ---------------------------------------------------------------------------
# protobuf 手工编码（proto3 wire format）
#
# 只用 varint 与 length-delimited 两种 wire type，够覆盖 AddThreadReqIdl
# 全部字段。不生成 pb2 也不加依赖 —— 字段号一旦变了会立刻表现为"服务端
# 说参数缺失"，而不是静默发错内容。
# ---------------------------------------------------------------------------

_WT_VARINT = 0
_WT_LEN = 2


def _vint(n: int) -> bytes:
    """无符号 varint。"""
    if n < 0:
        # proto3 int32 负数按 64 位补码编码
        n += 1 << 64
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _tag(field: int, wt: int) -> bytes:
    return _vint((field << 3) | wt)


def _f_str(field: int, value: str | int | None) -> bytes:
    """string/int32 字段。proto3 里空串与 0 等同"未设置"，必须省略 ——
    显式发一个空 field 会让服务端把它当成"传了空值"。"""
    if value is None:
        return b""
    text = str(value)
    if text == "" or text == "0":
        return b""
    raw = text.encode("utf-8")
    return _tag(field, _WT_LEN) + _vint(len(raw)) + raw


def _f_msg(field: int, body: bytes) -> bytes:
    return _tag(field, _WT_LEN) + _vint(len(body)) + body


def _f_int(field: int, value: int) -> bytes:
    if not value:
        return b""
    return _tag(field, _WT_VARINT) + _vint(value)


def _read_vint(buf: bytes, pos: int) -> tuple[int, int]:
    result = 0
    shift = 0
    while True:
        b = buf[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        if not b & 0x80:
            return result, pos
        shift += 7


def parse_proto(buf: bytes) -> dict[int, object]:
    """极简 protobuf 解析：只还原顶层 field -> bytes/int。

    够用来读 AddThreadResIdl（error=1 与 data=2 两个嵌套 message）。
    """
    out: dict[int, object] = {}
    pos = 0
    while pos < len(buf):
        key, pos = _read_vint(buf, pos)
        field, wt = key >> 3, key & 0x07
        if wt == _WT_VARINT:
            val, pos = _read_vint(buf, pos)
            out[field] = val
        elif wt == _WT_LEN:
            length, pos = _read_vint(buf, pos)
            out[field] = buf[pos:pos + length]
            pos += length
        elif wt == 5:                       # fixed32
            out[field] = buf[pos:pos + 4]
            pos += 4
        elif wt == 1:                       # fixed64
            out[field] = buf[pos:pos + 8]
            pos += 8
        else:
            raise ValueError(f"未知 wire type {wt} (field {field})")
    return out


# ---------------------------------------------------------------------------
# 报文构造
# ---------------------------------------------------------------------------

#: 真实贴吧客户端的 UA。★ 不要用 aiotieba 默认的 `aiotieba/4.8.2` ——
#: 那等于在每个请求头上盖一个"我是脚本库"的章。
#: ★ 2026-11-18:常量搬到 `vendor._compat.APP_UA`(读侧/写侧共用一份真源),
#:   本文件只 import,不再自持一份 —— 两份字面量迟早会漂。
CLIENT_VERSION = "22.12.1.0"

#: 设备形态常量（2026-11-18 补齐 CommonReq）。
#: 取真机同款值：IMEI 在真机上也是占位/全零，`from` 是渠道号，`pversion` 是
#: 框架版本，brand/model 必须互相自洽（Pixel 6 = google）。
#: ★ 这些是"这台设备长什么样"，不是"这个账号是谁"—— 所以可以共用；
#:   真正的账号标识（cuid/cuid_galaxy2/c3_aid/zId/BDUSS）都从账号对象取。
DEVICE_IMEI = "000000000000000"
DEVICE_FROM = "1008621x"
DEVICE_MODEL = "Pixel 6"
DEVICE_BRAND = "google"
DEVICE_PVERSION = "1.0.3"
DEVICE_OS = "13"

ADD_THREAD_PATH = "/c/c/thread/add"
ADD_THREAD_CMD = 309730
ADD_POST_PATH = "/c/c/post/add"
ADD_POST_CMD = 309731

#: `vcode_tag` 的真机固定值。依据是同族 `AddPostReqIdl.vcode_tag = 16`，
#: 逆向资料里真机抓包的取值恒为 "12"（验证码版本位，不是答案）。
VCODE_TAG = "12"


def _common(client: aiotieba.Client, *, tbs: str, stoken: str = "") -> bytes:
    """CommonReq。字段号见模块 docstring。

    ★ 2026-11-18 补 5 个真机字段（`PhoneImei/from/netType/pversion/brand`）
      ＋ `zId`：字段表来自 `Dilettante258/tieba.js` 的 `generated/CommonReq.ts`。
      以前只发 10 个字段就能发出主题帖，但那台"设备"缺 IMEI、渠道号、网络类型、
      品牌 —— 形态上不是一台完整的 App。补的是**设备指纹的完整性**，不是协议正确性
      （协议本来就通），所以按"可以补但别乱编"处理：值取真机同款常量，
      `zId/androidId` 优先用 aiotieba 账号里那份（同一账号稳定）。

    ★ 2026-11-24 再补两个**实质性缺字段**（真机每次请求都带）：
      - `8: _timestamp` 毫秒时间戳。真机不可能不带；缺它等于"这台设备没有时钟"。
      - `30: stoken` 登录票据。我们历史上只存了 BDUSS、**stoken 一直是空串**
        （`credentials` 表只有 kind='bduss'），于是所有写请求都是一份
        "不完整的登录态" —— 读接口不看它，写接口（发帖）会要人机验证。
        STOKEN 可从浏览器存档 `data/browser_state/tieba-{id}.json` 的
        `.tieba.baidu.com` 域取（百度会用 BDUSS 补发），见
        `tools/tieba_sync_stoken.py`。
    """
    import time as _time

    acc = client.account
    body = b"".join([
        _f_int(1, 2),                        # _client_type = 2 (Android)
        _f_str(2, CLIENT_VERSION),           # _client_version
        _f_str(3, acc.client_id or ""),      # _client_id（账号没给就省略：
                                             #   绝不塞一个全账号共用的常量，
                                             #   那等于给所有号盖同一个章）
        _f_str(5, DEVICE_IMEI),              # PhoneImei（真机也是占位值）
        _f_str(6, DEVICE_FROM),              # from（渠道号）
        _f_str(7, acc.cuid),                 # cuid
        _f_int(8, int(_time.time() * 1000)),  # _timestamp（毫秒，真机必带）
        _f_str(9, DEVICE_MODEL),             # model
        _f_str(10, acc.BDUSS),               # BDUSS
        _f_str(11, tbs),                     # tbs
        _f_int(12, 1),                       # netType = 1(WiFi)，varint
        _f_str(24, DEVICE_PVERSION),         # pversion
        _f_str(25, DEVICE_OS),               # _os_version
        _f_str(26, DEVICE_BRAND),            # brand
        _f_str(30, stoken),                  # stoken ★ 以前一直是空
        _f_str(31, getattr(acc, "zid", "") or ""),      # zId（缺则省略）
        _f_str(32, acc.cuid_galaxy2),        # cuid_galaxy2
        _f_str(35, acc.c3_aid),              # c3_aid
    ])
    return body


# ---------------------------------------------------------------------------
# 纯文字规整
#
# ★ 2026-11-12 定口径：只发文字。不配图，也不发富文本。
#   协议路 `content` 字段是**原样编码**的 —— HTML 标签不会消失，只会
#   原封不动出现在帖子里。素材今天干净不等于明天干净：上游换一个采集
#   源，`<p>` 就直接变成正文。所以这一步放在发帖口，不依赖调用方自觉。
# ---------------------------------------------------------------------------

#: 只认这些**真标签名**。不做"见尖括号就删" —— 正文里合法出现
#: 「成绩<300」「a<b」这类写法时，宽正则会把正常内容一起吃掉。
_TAG_NAMES = (
    "p|br|div|span|a|img|strong|b|em|i|u|s|ul|ol|li|dl|dt|dd|"
    "h[1-6]|table|thead|tbody|tr|td|th|blockquote|code|pre|font|hr|sub|sup"
)
_TAG_RE = re.compile(rf"</?(?:{_TAG_NAMES})\b[^>]*>", re.I)
_BLOCK_END_RE = re.compile(r"</(?:p|div|li|dt|dd|h[1-6]|tr|blockquote|pre)\s*>",
                           re.I)
_BR_RE = re.compile(r"<br\s*/?>", re.I)

#: Markdown 残留。贴吧 / 微博都不认这套语法，`**` 会原样显示成星号。
#: ★ 只处理**成对**且跨行有界的情形：单个 `*` 不碰（脚注符号、乘号都可能
#:   合法出现在文案里），行首 `#` 也只认「# + 空格」这个真标题形态。
_MD_BOLD_RE = re.compile(r"\*\*(.+?)\*\*", re.S)
_MD_HEAD_RE = re.compile(r"^[ \t]{0,3}#{1,6}[ \t]+", re.M)
_MD_CODE_RE = re.compile(r"`([^`\n]+)`")


class EmptyContentError(ValueError):
    """正文净化后为空。

    ★ 这是**内容问题**，不是通道问题 —— 调用方不许把它当成"协议路不可用"
      去回退浏览器重发一遍：浏览器那边同样发不出东西，只会白开一次窗口，
      还多留一次发帖形态。
    """


def plain_text(text: str, *, single_line: bool = False) -> str:
    """把内容收敛成纯文本。

    `single_line=True` 给标题用 —— 标题里的换行会被平台截断或压成空格，
    与其让服务端替我们决定，不如自己压平。

    ★ 零宽字符**不剥**。obfuscator 插的零宽是有意的抗查重手段，
      与"夹带 HTML"是两回事，剥掉等于把风控面又打开。
    """
    if not text:
        return ""
    s = str(text)
    s = _BR_RE.sub("\n", s)
    s = _BLOCK_END_RE.sub("\n", s)
    s = _TAG_RE.sub("", s)
    # ★ 顺序：先剥标签、再解实体。反过来的话 `&lt;p&gt;`（用户本想显示
    #   字面 "<p>"）会先变成真标签再被当标签剥掉，等于吃掉用户内容。
    s = html.unescape(s)
    s = s.replace("\u00a0", " ")          # 网页复制来的 nbsp
    # Markdown → 纯文字（贴吧不认这套语法，留着就是一堆星号井号）
    s = _MD_BOLD_RE.sub(r"\1", s)
    s = _MD_HEAD_RE.sub("", s)
    s = _MD_CODE_RE.sub(r"\1", s)
    s = re.sub(r"[ \t]+\n", "\n", s)      # 行尾空白
    if single_line:
        s = re.sub(r"\s*\n+\s*", " ", s)
    else:
        s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()


def build_add_thread(
    client: aiotieba.Client, *, fid: int, kw: str, title: str,
    content: str, tbs: str, stoken: str = "", is_hide: int = 0,
    vcode: str = "", vcode_md5: str = "", vcode_type: str = "",
) -> bytes:
    """AddThreadReqIdl。

    ★ `is_hide` 默认给 0（公开）。TiebaLite 的仓库层默认写 1，但那是它的
      业务选择；我们去发帖是为了被看见，隐藏等于白发。

    ## 字段表来源（2026-11-24，别再猜）
    `n0099/tbclient.protobuf`（从 244 个历史版本客户端里提取的 java/proto），
    `java/AddThread/DataReq.java` 共 **85 个字段** —— 它与 `AddPostReqIdl`
    **是两个独立定义**，字段号不同族。之前拿 AddPost 的字段表推断"发帖没有
    vcode 字段"是错的，真实布局是：

        13 vcode / 14 vcode_md5 / 15 vcode_type / 16 vcode_tag / 18 new_vcode

    响应侧对应 `java/PostAntiInfo.java`（在 `DataRes.info = 14`）：
        3 need_vcode / 4 vcode_md5 / 5 vcode_prev_type / 6 vcode_type
        7 pass_token / 12 vcode_pic_url / 13 vcode_extra

    ## 实测的错误演进（同一个号、同一条正文）
    - 不发 16/18          → `224011 交互需要验证码`
    - 发 16=12、18=1      → `errno=5 验证码不正确`（服务端进校验分支，缺答案）
    - 再带 13/14/15       → 才算"答了题"（值来自 PostAntiInfo，见 `vcode_from`）

    ## ★ field 13 `vcode` 填什么 —— 已定案：BiocFacade 过关 token `stk`
    （2026-11-26 静态逆向闭合，不再猜，详见 docs §20）
    - proto：`DataReq.vcode`(13) = String；响应 `PostAntiInfo.pass_token`(7)
      = String，命名就是 pass+stk 的合成；`vcode_extra`(13) = VcodeExtra 消息，
      原文只有 textimg/slideimg/endpoint/successimg/slideendpoint 五个图片/接口
      地址字段，**不是答案**。
    - 百度官方 AFD 文档：BiocFacade 过关后 `onSuccess(tokenInfo)` 回传
      `{pass: bool, stk: string, v: string}`，`stk` 就是要交回业务服务端验签的
      一次性 token —— 与 `vcode`(String) 的类型、语义、一次性特征完全吻合。
    - 三候选取舍：dx 像素串（重发回新 md5）**证伪**；vcode_extra **排除**；
      只剩 stk。过关前响应里 `pass_token` 常为空，因为 stk 是过关那一刻才签发。
    """
    data = b"".join([
        _f_msg(1, _common(client, tbs=tbs, stoken=stoken)),
        _f_str(4, tbs),                      # tbs（DataReq 自己有这一层）
        _f_str(6, "0"),                      # anonymous
        _f_str(13, vcode),                   # vcode ★ 答案
        _f_str(14, vcode_md5),               # vcode_md5 ★ 票据
        _f_str(15, vcode_type),              # vcode_type ★ 题型（实测 "6"）
        _f_str(16, VCODE_TAG),               # vcode_tag（真机固定 "12"）
        _f_str(18, "1"),                     # new_vcode
        _f_str(19, content),                 # content
        _f_str(26, fid),                     # fid（string！）
        _f_str(27, kw),                      # kw
        _f_str(29, str(is_hide)),            # is_hide
        _f_str(38, title),                   # title
        _f_str(41, "1" if title else "0"),   # is_ntitle
    ])
    return _f_msg(1, data)


def vcode_from(post_anti: dict) -> dict:
    """从 `DataRes.info`(PostAntiInfo, 响应字段 2.14) 里摘出取码所需的三件套。

    只做**字段搬运**，不做语义猜测：字段号来自 `java/PostAntiInfo.java`。
    缺 md5 或 pic_url 就返回空 dict —— 没有票据的验证码没法答，硬发只会
    再换一个 `errno=5`。
    """
    md5 = post_anti.get(4) or ""
    pic = post_anti.get(12) or ""
    vtype = post_anti.get(6) or ""
    if isinstance(md5, bytes):
        md5 = md5.decode("utf-8", "replace")
    if isinstance(pic, bytes):
        pic = pic.decode("utf-8", "replace")
    if isinstance(vtype, bytes):
        vtype = vtype.decode("utf-8", "replace")
    if not (md5 and pic):
        return {}
    out = {"vcode_md5": md5, "vcode_type": vtype or "6", "pic_url": pic}
    # ★ 2026-11-26 定案（docs §20）：field 13 的答案 = BiocFacade 过关 token
    #   `stk`。触发响应里的 7=pass_token 是**过关前**的占位，通常为空；真正的
    #   stk 在 H5 过关那一刻由 onSuccess(tokenInfo) 签发（见 tieba_capture_vcode
    #   主动捕获）。这里仍把 7/13 原样搬运仅供取证对照，不参与组包。
    #   三候选取舍：dx 证伪、vcode_extra(13, VcodeExtra 图片配置)排除、stk 定案。
    tok = post_anti.get(7) or ""
    if isinstance(tok, bytes):
        tok = tok.decode("utf-8", "replace")
    if tok:
        out["pass_token"] = tok
    extra = post_anti.get(13)
    if extra:
        if isinstance(extra, bytes):
            try:
                sub = parse_proto(extra)
            except Exception:  # noqa: BLE001
                sub = {}
            if sub:
                out["vcode_extra"] = {
                    k: (v.hex() if isinstance(v, bytes) else v)
                    for k, v in sub.items()}
            else:
                out["vcode_extra_hex"] = extra.hex()
        else:
            out["vcode_extra"] = str(extra)
    return out


def build_add_post(
    client: aiotieba.Client, *, fid: int, kw: str, tid: int,
    content: str, tbs: str, stoken: str = "",
    vcode: str = "", vcode_md5: str = "", vcode_type: str = "",
) -> bytes:
    """AddPostReqIdl（回帖）。字段号见模块 docstring。

    ★ 2026-11-18 逆向打通（实测 pid=154155697222 floor=3，帖内可见）。
      此前"payload 没对上、一律 errno=300000"的真正原因**不是** tid 放错位置，
      而是两处字段号整个错了族：
        · 老代码 `tid=16` —— AddPost 里 **16 是 `vcodeTag`**（真机固定 "12"），
          tid 被塞进验证码版本位，服务端根本没收到要回哪个帖；
        · 老代码 `kw=27` —— AddPost 里 **没有 27 这个字段**，kw 落空；
        · 真正的 `tid=45` 与 `fromFourmId=44` **从来没发过**。
      字段表来源：`Dilettante258/tieba.js` 的 `generated/AddPostReqIdl.ts`
      （由 tbclient.protobuf 生成，字段号写死在 `writer.uint32(...)`，可逐字节核对）。
      `tbs` 只在 CommonReq(11) 里发一份 —— AddPost 的 DataReq 没有 tbs 字段，
      以前多发的 `_f_str(4, tbs)` 是空转，已去掉。

    ## ★ vcode 族 13/14/15（2026-11-28 联网实证补回）
      `Dilettante258/tieba.js` 那份 AddPostReqIdl.ts 是 **JS 客户端裁剪版**，
      只列了 16=vcodeTag / 18=newVcode，**没有 13/14/15**（它没实现答题）。
      曾据此误判"AddPost 没有 vcode 字段、回帖出码无解"。真相在**全量 proto**：
      `n0099/tbclient.protobuf` 的 `java/AddPost/DataReq.java`（70 字段）明确有
      `13=vcode / 14=vcode_md5 / 15=vcode_type / 16=vcode_tag / 18=new_vcode`
      —— **与 AddThread 完全同族同号**。"309730/309731 不同族"只指业务字段
      （tid=45/kw=30/fromFourmId=44 vs AddThread 的 kw=27/title=38），
      反诈字段族两族一致。回帖出码后靠 13/14/15 + stk 即可自解。
    """
    data = b"".join([
        _f_msg(1, _common(client, tbs=tbs, stoken=stoken)),
        _f_str(6, "0"),                      # anonymous
        _f_str(7, "0"),                      # canNoForum
        _f_str(8, "0"),                      # isFeedback
        _f_str(9, "0"),                      # takephotoNum
        _f_str(10, "0"),                     # entranceType
        _f_str(13, vcode),                   # vcode ★ 答案(stk),出码时必带
        _f_str(14, vcode_md5),               # vcode_md5 ★ 票据
        _f_str(15, vcode_type),              # vcode_type ★ 题型(实测 "6")
        _f_str(16, "12"),                    # vcodeTag（真机固定值）
        _f_str(18, "1"),                     # newVcode
        _f_str(19, content),                 # content
        _f_str(26, fid),                     # fid（string！）
        _f_str(30, kw),                      # kw   ★ 不是 27
        _f_str(31, "0"),                     # isBarrage
        _f_str(44, fid),                     # fromFourmId ★ 以前完全没发
        _f_str(45, tid),                     # tid  ★ 不是 16/17
        _f_str(55, "3"),                     # postFrom（App 端=3）
        _f_str(60, "0"),                     # isPictxt
        _f_int(64, 0),                       # showCustomFigure
        _f_int(67, 0),                       # isShowBless
    ])
    return _f_msg(1, data)


# ---------------------------------------------------------------------------
# 发送
# ---------------------------------------------------------------------------


#: 已知的「写动作要验证」类 errno。★ 判据必须是 errno，不是文案 ——
#: 文案里带"验证"两个字的错误有一大把，按文案判会把"验证码"和"账号封禁"
#: 混成同一件事（2026-11-12 就是这么把好号送进 need_verify 的）。
_CAPTCHA_ERRNOS: frozenset[int] = frozenset({224011})


def classify_protocol_error(errno, msg: str) -> str:
    """协议 errno → 原因档位。供 adapter 决定"罚不罚账号"。

    档位（与 `zhihu_draft.classify` 同一套语义）:
      - `captcha`  写动作被要求人机验证 —— **出口/频率级**，账号是好的
      - `banned`   账号被封禁 —— 平台级终局
      - `expired`  登录态失效 —— 换 cookie
      - `unknown`  其余，交给调度重试

    ★ `224011 交互需要验证码` 的实证：同一时刻、同一出口，同一账号的
      只读请求（`get_self_info` / `get_posts`）全部正常，养号 5/5 成功 ——
      账号和登录态都健康，只有"写"这一个动作被要求验证。那是出口 IP
      被标记的形态，等出口轮换即可，**不是账号判罚**。
    """
    text = msg or ""
    try:
        code = int(errno) if errno is not None else 0
    except (TypeError, ValueError):
        code = 0
    if code in _CAPTCHA_ERRNOS or "验证码" in text:
        return "captcha"
    if "封禁" in text or "封号" in text or "黑名单" in text:
        return "banned"
    if "未登录" in text or "请先登录" in text:
        return "expired"
    return "unknown"


async def _send(client: aiotieba.Client, path: str, cmd: int, payload: bytes) -> bytes:
    core = client._http_core
    # ★ 换掉 aiotieba 的 UA。这是"形态"层，不改协议，只改外观。
    core.app_proto.headers["User-Agent"] = APP_UA
    url = yarl.URL.build(
        scheme="https", host="tiebac.baidu.com", path=path,
        query_string=f"cmd={cmd}&format=protobuf",
    )
    request = core.pack_proto_request(url, payload)
    return await core.net_core.send(request)


def _decode_response(body: bytes) -> dict:
    top = parse_proto(body)
    result: dict = {"raw_len": len(body)}

    # ★ 用"键是否存在"判断，不用真值判断：成功时 errno=0 不参与编码，
    #   error 子消息会退化成空 bytes —— 那正是"成功"的样子，不能被跳过。
    if 1 in top:
        err_blob = top[1]
        if isinstance(err_blob, bytes):
            err = parse_proto(err_blob)
            result["errno"] = err.get(1, 0)
            msg = err.get(2) or err.get(3) or b""
            result["errmsg"] = msg.decode("utf-8", "replace") if isinstance(msg, bytes) else str(msg)
        elif isinstance(err_blob, int):
            result["errno"] = err_blob
            result["errmsg"] = ""

    if 2 in top:
        data_blob = top[2]
        if isinstance(data_blob, bytes):
            data = parse_proto(data_blob)
            for key, name in ((2, "tid"), (3, "pid"), (5, "msg")):
                val = data.get(key)
                if isinstance(val, bytes):
                    result[name] = val.decode("utf-8", "replace")
                elif val is not None:
                    result[name] = val
            # ★ 2026-11-28:PostAntiInfo 在 data.14(不是顶层)。errno=5 时这里
            #   带出解题票据(md5/type/pic_url/pass_token),回帖出码后可就地解题。
            #   以前只摘 2/3/5,导致"响应没票据"的误判(其实一直有)。
            anti_blob = data.get(14)
            if isinstance(anti_blob, bytes) and anti_blob:
                result["vcode"] = vcode_from(parse_proto(anti_blob))

    if not body:
        result["errno"] = None
        result["errmsg"] = "空响应体"
    return result


# ---------------------------------------------------------------------------
# 给发布链路用的同步入口
# ---------------------------------------------------------------------------


async def _publish_async(bduss: str, stoken: str, proxy_url: str, *,
                         forum: str, title: str, content: str) -> dict:
    from vendor._compat import aiotieba_session

    # ★ 唯一收口点：CLI、adapter、以后新增的调用方最终都落到这里，
    #   所以净化放这一层，不用每个入口各写一遍。
    title = plain_text(title, single_line=True)
    content = plain_text(content)
    if not content:
        raise EmptyContentError(
            "正文净化后为空（只发文字，剥掉 HTML/Markdown 后没有内容）")

    async with aiotieba_session(bduss, stoken, proxy_url=proxy_url) as client:
        await client._Client__init_tbs()
        tbs = client.account.tbs
        if not tbs:
            raise RuntimeError("拿不到 tbs（登录态可能已失效）")

        fid = await client.get_fid(forum)
        if not fid:
            raise RuntimeError(f"目标吧 {forum!r} 不存在（fid=0）")

        payload = build_add_thread(client, fid=fid, kw=forum, title=title,
                                   content=content, tbs=tbs, stoken=stoken)
        raw = await _send(client, ADD_THREAD_PATH, ADD_THREAD_CMD, payload)
        result = _decode_response(raw)
        result["fid"] = fid

    # ★ 成功判据与 CLI 保持一致：拿到 tid 才算数，errno 缺失按 0 处理。
    errno = result.get("errno", 0)
    tid = result.get("tid") or ""
    result["ok"] = bool(tid) and not errno
    if result["ok"]:
        result["url"] = f"https://tieba.baidu.com/p/{tid}"
    else:
        # 归因放在协议层：只有这里同时看得到 errno 与 errmsg，
        # 上层看到的已经是被拼过一遍的字符串，再按文案反推必然出错。
        result["reason"] = classify_protocol_error(errno, result.get("errmsg", ""))
    return result


def publish_thread_sync(account_id: int, forum: str, title: str,
                        content: str) -> dict:
    """同步发一条主题帖。凭据与代理在**主线程**取好再进异步线程 ——
    SQLAlchemy 的 session 不能跨线程用。"""
    from vendor._compat import run_async

    bduss, stoken, proxy_url = _load_account(account_id)
    if not bduss:
        raise RuntimeError("账号没有 bduss 凭据")
    return run_async(
        _publish_async(bduss, stoken, proxy_url,
                       forum=forum, title=title, content=content),
        timeout=150,
    )


async def _reply_async(bduss: str, stoken: str, proxy_url: str, *,
                       tid: int, content: str,
                       vcode: str = "", vcode_md5: str = "",
                       vcode_type: str = "") -> dict:
    """回帖（顶帖）—— **2026-11-18 已打通，adapter 协议优先走这条**。

    历史：此前一律 `errno=300000`，被记成"报文没对上、只能等抓包"，还试过
    `tid` 放 16/17 各种组合。真相是**两处字段号错族**：AddPost 的 `16` 是
    `vcodeTag`（真机固定 "12"），`27` 根本不是字段；`tid` 在 **45**，
    `kw` 在 **30**，`fromFourmId`(44) 从来没发过。改完实测两次
    `errno=0` 且楼层可见（pid 154155697222 / 154155702548）。

    成功判据：`errno` 缺省按 0（proto3 不编码 0）**且**拿到 pid —— 只判 errno
    会把"服务端默默吞了"当成成功，顶帖假成功比失败更贵（记一次 bump_count，
    看起来顶了五轮其实一条没发）。
    """
    from vendor._compat import aiotieba_session

    content = plain_text(content)
    if not content:
        raise EmptyContentError("回帖内容净化后为空（只发文字）")

    async with aiotieba_session(bduss, stoken, proxy_url=proxy_url) as client:
        await client._Client__init_tbs()
        tbs = client.account.tbs
        if not tbs:
            raise RuntimeError("拿不到 tbs（登录态可能已失效）")

        posts = await client.get_posts(tid, rn=1)
        fid = getattr(posts.forum, "fid", 0)
        kw = getattr(posts.forum, "fname", "") or ""
        if not fid:
            raise RuntimeError(f"帖子 {tid} 反查不到所属吧（fid=0）")

        payload = build_add_post(client, fid=fid, kw=kw, tid=tid, stoken=stoken,
                                 content=content, tbs=tbs,
                                 vcode=vcode, vcode_md5=vcode_md5,
                                 vcode_type=vcode_type)
        raw = await _send(client, ADD_POST_PATH, ADD_POST_CMD, payload)
        result = _decode_response(raw)
        result["fid"] = fid
        result["forum"] = kw

    # ★ 成功判据：errno 缺省按 0（proto3 不编码 0），且必须拿到 pid/tid。
    #   只判 errno 会把"服务端默默吞了"当成成功 —— 顶帖假成功比失败更贵：
    #   它会记一次 bump_count，还让账号看起来"顶了五轮"其实一条没发。
    errno = result.get("errno", 0)
    pid = str(result.get("pid") or result.get("tid") or "")
    result["ok"] = bool(pid) and not errno
    if result["ok"]:
        result["url"] = f"https://tieba.baidu.com/p/{tid}"
    else:
        # 归因放在协议层（与 _publish_async 同一条纪律）：只有这里同时看得到
        # errno 与 errmsg，上层再按文案反推必然出错。
        result["reason"] = classify_protocol_error(errno,
                                                  result.get("errmsg", ""))
    return result


def reply_sync(account_id: int, tid: str | int, content: str) -> dict:
    """同步回一帖（Auto-Bump 顶帖用）。"""
    from vendor._compat import run_async

    tid_i = int(str(tid).strip())
    bduss, stoken, proxy_url = _load_account(account_id)
    if not bduss:
        raise RuntimeError("账号没有 bduss 凭据")
    return run_async(
        _reply_async(bduss, stoken, proxy_url, tid=tid_i, content=content),
        timeout=150,
    )


def reply_via_web_sync(account_id: int, tid: str | int, content: str) -> dict:
    """★ 网页表单回帖（`POST /f/commit/post/add`）—— 2026-11-28 实证免验证码。

    ## 为什么单独成一条通道

    App protobuf 回帖（`cmd=309731`）出 AIcode 验证码时，把 verify 通过拿到的
    `stk` 填进 `vcode`(13) **服务端不认**（9 组排除，见 docs §23）；
    而**网页表单**这条完全独立：实测同一账号、同一出口、同一时刻，

        POST /f/commit/post/add  →  {"no":0,"err_code":0,"vcode":{"need_vcode":0}}
        floor 立即可见（author=飞鱼知州）

    —— 一条验证码都没出，直接发成功。它走的是网页 cookie + `tbs` 表单校验，
    不经过 protobuf 的 stk 验签。这是绕开 field13 死结的正路。

    返回 dict（区分三态，不许塌）：
      - 成功     `{"ok": True, "no": 0, "tid": ..., "content": ...}`
      - 要验证码 `{"ok": False, "need_vcode": 1, "vcode_md5": ..., "vcode_type": ...}`
      - 其它失败 `{"ok": False, "no": ..., "error": ...}`

    ★ 走 `request_via`（curl_cffi 指纹 + CookieJar），不裸 requests。
    """
    from app.db.database import get_session_factory
    from app.db.models import Account
    from app.infra.credentials import credential_of
    from app.infra.egress import request_context
    from app.infra.http import request_via
    from vendor._compat import aiotieba_session, run_async

    with get_session_factory()() as db:
        acc = db.get(Account, account_id)
        if acc is None:
            raise RuntimeError(f"账号 {account_id} 不存在")
        bduss = credential_of(acc, "bduss")
        stoken = credential_of(acc, "stoken") or ""
        ctx = request_context(acc, xhr=True)
    if not bduss:
        raise RuntimeError("账号没有 bduss 凭据")

    tid_i = int(str(tid).strip())

    async def _meta():
        async with aiotieba_session(bduss, stoken, ctx.proxy_url) as client:
            await client._Client__init_tbs()
            posts = await client.get_posts(tid_i, rn=2)
            return client.account.tbs, posts.forum.fid, posts.forum.fname

    tbs, fid, kw = run_async(_meta(), timeout=90)
    cookie = f"BDUSS={bduss}; STOKEN={stoken}"
    data = {
        "tbs": tbs, "fid": str(fid), "kw": kw, "tid": str(tid_i),
        "content": content, "ie": "utf-8",
    }
    r = request_via(
        ctx, "POST", "https://tieba.baidu.com/f/commit/post/add",
        cookie=cookie, data=data,
        headers={"Referer": f"https://tieba.baidu.com/p/{tid_i}",
                 "X-Requested-With": "XMLHttpRequest"},
        timeout=25,
    )
    try:
        payload = r.json()
    except Exception:  # noqa: BLE001
        return {"ok": False, "http": getattr(r, "status_code", None),
                "error": "非JSON响应", "raw": (getattr(r, "text", "") or "")[:300]}

    data_obj = payload.get("data") or {}
    vc = data_obj.get("vcode") or {}
    ok = payload.get("no") == 0 and payload.get("err_code") == 0
    return {
        "ok": bool(ok),
        "no": payload.get("no"),
        "err_code": payload.get("err_code"),
        "error": payload.get("error"),
        "need_vcode": vc.get("need_vcode"),
        "vcode_md5": vc.get("captcha_vcode_str") or "",
        "vcode_type": vc.get("captcha_code_type"),
        "str_reason": vc.get("str_reason"),
        "tid": data_obj.get("tid"),
        "pid": data_obj.get("pid"),
        "content": data_obj.get("content"),
        "is_login": data_obj.get("is_login"),
        "raw": payload,
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _load_account(account_id: int, direct: bool = False):
    """取凭据 + 该号绑定的出口代理。

    ★ 出口必须与浏览器路径一致（一号一 IP）。纯协议如果从本机出口发，
      平台会同时看到同一账号来自两个 IP —— 那比不发更糟。

    `direct=True` 故意忽略绑定代理、走本机出口：**只用于「同一报文、只换出口」
    的对照实验**（判 224011 到底是 IP 级还是账号级）。它不是发布路径参数 ——
    真发帖时一号一 IP 的铁律不变。
    """
    from app.db.database import get_session_factory
    from app.db.models import Account
    from app.infra.credentials import credential_of
    from app.infra.egress import request_context

    with get_session_factory()() as db:
        acc = db.get(Account, account_id)
        if acc is None:
            raise SystemExit(f"账号 {account_id} 不存在")
        bduss = credential_of(acc, "bduss")
        stoken = credential_of(acc, "stoken") or ""
        ctx = request_context(acc, xhr=True)
        return bduss, stoken, ("" if direct else ctx.proxy_url)


async def main() -> int:
    ap = argparse.ArgumentParser(description="贴吧 App 协议发帖")
    ap.add_argument("--account", type=int, required=True)
    ap.add_argument("--forum", required=True, help="吧名（中文）")
    ap.add_argument("--title", default="")
    ap.add_argument("--content", default="")
    ap.add_argument("--title-file", help="从文件读标题（避免长文本与换行在命令行里被截断）")
    ap.add_argument("--content-file", help="从文件读正文")
    ap.add_argument("--tid", type=int, help="给定时走回帖")
    ap.add_argument("--probe", action="store_true",
                    help="零副作用探测：发空标题空正文，看服务端如何拒绝")
    ap.add_argument("--confirm", action="store_true",
                    help="真实发布的硬保险；不带此参数只做构造与自检")
    ap.add_argument("--direct", action="store_true",
                    help="忽略账号绑定的代理、走本机出口（仅用于出口对照实验）")
    args = ap.parse_args()

    if args.title_file:
        args.title = Path(args.title_file).read_text(encoding="utf-8").strip()
    if args.content_file:
        args.content = Path(args.content_file).read_text(encoding="utf-8").strip()

    if args.probe:
        args.title, args.content = "", ""
    elif not args.confirm:
        print("✗ 真实发布必须带 --confirm（或改用 --probe 做零副作用探测）")
        return 2
    else:
        # 与 adapter 路径共用同一套净化（见 plain_text 注释）：只发文字。
        args.title = plain_text(args.title, single_line=True)
        args.content = plain_text(args.content)
        if not args.content:
            print("✗ 正文净化后为空（剥掉 HTML 后没有内容）")
            return 2

    bduss, stoken, proxy_url = _load_account(args.account, direct=args.direct)
    if not bduss:
        print("✗ 账号没有 bduss 凭据")
        return 3
    print(f"出口: {proxy_url or '（本机直连，未绑代理）'}")

    from vendor._compat import aiotieba_session

    async with aiotieba_session(bduss, stoken, proxy_url=proxy_url) as client:
        await client._Client__init_tbs()      # 填 tbs
        tbs = client.account.tbs
        if not tbs:
            print("✗ 拿不到 tbs，账号登录态可能已失效")
            return 4

        self_info = await client.get_self_info()
        fid = await client.get_fid(args.forum)
        print(f"账号 {self_info.user_name} (uid={self_info.user_id})  "
              f"吧 {args.forum} fid={fid}  tbs={tbs[:8]}…")
        print(f"UA = {APP_UA}")

        if args.tid:
            path, cmd = ADD_POST_PATH, ADD_POST_CMD
            payload = build_add_post(client, fid=fid, kw=args.forum, tid=args.tid,
                                     content=args.content, tbs=tbs, stoken=stoken)
            action = f"回帖 tid={args.tid}"
        else:
            path, cmd = ADD_THREAD_PATH, ADD_THREAD_CMD
            payload = build_add_thread(client, fid=fid, kw=args.forum,
                                       title=args.title, content=args.content,
                                       tbs=tbs, stoken=stoken)
            action = f"发主题帖 title={args.title!r}"

        print(f"→ {action}  报文 {len(payload)} 字节 → POST {path}?cmd={cmd}")
        body = await _send(client, path, cmd, payload)
        result = _decode_response(body)

    print("\n=== 服务端响应 ===")
    for key in ("errno", "errmsg", "tid", "pid", "msg", "raw_len"):
        if key in result:
            print(f"  {key}: {result[key]}")

    # 成功判据是"拿到 tid"。errno 缺失按 0 处理 —— proto3 不会把 0 编进去，
    # 拿 None 去跟 0 比较会把成功判成失败。
    errno = result.get("errno", 0)
    if not errno and result.get("tid"):
        print(f"\n✓ 发布成功  tid={result['tid']}  "
              f"https://tieba.baidu.com/p/{result['tid']}")
        return 0
    if not errno and not result.get("tid"):
        print("\n? errno=0 但没返回 tid —— 可能是探测被静默接受，需人工核验")
        return 6
    print(f"\n✗ 被拒绝 errno={errno}  {result.get('errmsg', '')}")
    return 5


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
