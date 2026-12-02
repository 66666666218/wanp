"""知乎 `x-zse-96` 签名 —— zse96 v2 的 Python 移植。

算法来源
========
`zly2006/zhihu-plus-plus`(4461★, AGPL-3.0-only) 的
`shared/src/commonMain/kotlin/com/github/zly2006/zhihu/util/ZseSigner.kt`
与 `ZhihuFetchSignature.kt`。常量由 `data/tmp/gen_zse.py` **自动提取**生成，
不是手抄 —— 256 项 S 盒抄错一位，签名就全错，而报错只有 403，极难查。

★ 授权提醒：上游是 AGPL-3.0-only。本文件是**算法移植**(数学常量与变换)，
  不是代码复制；但若要把本项目对外分发，请先确认许可影响。

算法结构
========
1. 签名原文 `signSource = zse93 + pathname + d_c0 [+ body]`，用 `+` 连接
2. `md5_hex = md5(signSource)`（小写 32 位）
3. `encryptZseV4(md5_hex)`：
   - 明文 = `\xd2\x00` + utf8(输入)，PKCS#7 补齐到 16 的倍数
   - 首块与固定 KEY16 及常量 42 异或后过 SM4 变种单块 `rBlock`
   - 其余块走 CBC（每块先与上一密文块异或，再 `rBlock`）
   - 密文用**自定义尾部 Base64** 编码（每 3 字节从尾向前、含异或掩码）
4. 最终头 = `"2.0_" + 编码结果`

★ 关键性质：signSource **不含时间戳**，同一 (path, d_c0, body) 永远得到
  同一个签名。所以可以拿浏览器抓到的真实签名做零风险比对验证。
"""

from __future__ import annotations

import hashlib

#: 网页端固定版本号，与签名原文第一段必须一致。
ZSE93 = "101_3_3.0"

_M32 = 0xFFFFFFFF

_ZK = (
    1170614578, 1024848638, 1413669199, 3951632832,
    3528873006, 2921909214, 4151847688, 3997739139,
    1933479194, 3323781115, 3888513386, 460404854,
    3747539722, 2403641034, 2615871395, 2119585428,
    2265697227, 2035090028, 2773447226, 4289380121,
    4217216195, 2200601443, 3051914490, 1579901135,
    1321810770, 456816404, 2903323407, 4065664991,
    330002838, 3506006750, 363569021, 2347096187,
)

_ZB = (
    20, 223, 245, 7, 248, 2, 194, 209, 87, 6, 227, 253, 240, 128, 222, 91,
    237, 9, 125, 157, 230, 93, 252, 205, 90, 79, 144, 199, 159, 197, 186, 167,
    39, 37, 156, 198, 38, 42, 43, 168, 217, 153, 15, 103, 80, 189, 71, 191,
    97, 84, 247, 95, 36, 69, 14, 35, 12, 171, 28, 114, 178, 148, 86, 182,
    32, 83, 158, 109, 22, 255, 94, 238, 151, 85, 77, 124, 254, 18, 4, 26,
    123, 176, 232, 193, 131, 172, 143, 142, 150, 30, 10, 146, 162, 62, 224, 218,
    196, 229, 1, 192, 213, 27, 110, 56, 231, 180, 138, 107, 242, 187, 54, 120,
    19, 44, 117, 228, 215, 203, 53, 239, 251, 127, 81, 11, 133, 96, 204, 132,
    41, 115, 73, 55, 249, 147, 102, 48, 122, 145, 106, 118, 74, 190, 29, 16,
    174, 5, 177, 129, 63, 113, 99, 31, 161, 76, 246, 34, 211, 13, 60, 68,
    207, 160, 65, 111, 82, 165, 67, 169, 225, 57, 112, 244, 155, 51, 236, 200,
    233, 58, 61, 47, 100, 137, 185, 64, 17, 70, 234, 163, 219, 108, 170, 166,
    59, 149, 52, 105, 24, 212, 78, 173, 45, 0, 116, 226, 119, 136, 206, 135,
    175, 195, 25, 92, 121, 208, 126, 139, 3, 75, 141, 21, 130, 98, 241, 40,
    154, 66, 184, 49, 181, 46, 243, 88, 101, 183, 8, 23, 72, 188, 104, 179,
    210, 134, 250, 201, 164, 89, 216, 202, 220, 50, 221, 152, 140, 33, 235, 214,
)

_ALPHABET = "6fpLRqJO8M/c3jnYxFkUVC4ZIG12SiH=5v0mXDazWBTsuw7QetbKdoPyAl+hN9rgE"

_KEY16 = "059053f7d15e01d7".encode("ascii")


def _rotl(x: int, n: int) -> int:
    """32 位循环左移。"""
    return ((x << n) | (x >> (32 - n))) & _M32


def _g(tt: int) -> int:
    """SM4 的 T 变换：S 盒替换 + 线性扩散（轮密钥已固化在 ZK 里）。"""
    te0 = (tt >> 24) & 0xFF
    te1 = (tt >> 16) & 0xFF
    te2 = (tt >> 8) & 0xFF
    te3 = tt & 0xFF
    ti = (((_ZB[te0] & 0xFF) << 24)
          | ((_ZB[te1] & 0xFF) << 16)
          | ((_ZB[te2] & 0xFF) << 8)
          | (_ZB[te3] & 0xFF))
    return (ti ^ _rotl(ti, 2) ^ _rotl(ti, 10) ^ _rotl(ti, 18)
            ^ _rotl(ti, 24)) & _M32


def _r_block(block16: bytes) -> bytes:
    """单块置换：32 轮，输出按 `tr[35..32]` 逆序取。"""
    tr = [0] * 36
    for i in range(4):
        tr[i] = int.from_bytes(block16[i * 4:i * 4 + 4], "big")
    for i in range(32):
        ta = _g(tr[i + 1] ^ tr[i + 2] ^ tr[i + 3] ^ _ZK[i])
        tr[i + 4] = (tr[i] ^ ta) & _M32
    return b"".join(tr[35 - i].to_bytes(4, "big") for i in range(4))


def _x_blocks(data: bytes, iv: bytes) -> bytes:
    """CBC 链：每块先与上一密文块异或，再 rBlock。"""
    out = bytearray()
    for off in range(0, len(data), 16):
        chunk = data[off:off + 16]
        mixed = bytes(a ^ b for a, b in zip(chunk, iv))
        iv = _r_block(mixed)
        out += iv
    return bytes(out)


def _custom_encode(data: bytes) -> str:
    """自定义 Base64：**从尾部向前**每 3 字节一组，且逐字节异或掩码。

    ★ 掩码 `58 >> (8 * (i % 4))` 里 i 是**全局递增**的，所以 58 每 4 个字节
      出现一次、其余为 0。照抄逻辑，不要"优化"成每 3 字节一次。
    """
    rem = len(data) % 3
    if rem:
        data = data + b"\x00" * (3 - rem)

    out: list[str] = []
    i = 0
    p = len(data) - 1
    while p >= 0:
        v = 0
        for k in range(3):
            byte = data[p - k]
            mask = (58 >> (8 * (i % 4))) & 0xFF
            i += 1
            v |= ((byte ^ mask) & 0xFF) << (8 * k)
        out.append(_ALPHABET[v & 63])
        out.append(_ALPHABET[(v >> 6) & 63])
        out.append(_ALPHABET[(v >> 12) & 63])
        out.append(_ALPHABET[(v >> 18) & 63])
        p -= 3
    return "".join(out)


def encrypt_zse_v4(text: str) -> str:
    """`ZseSigner.encryptZseV4` 的等价实现。"""
    plain = bytearray(b"\xd2\x00")
    plain += text.encode("utf-8")

    pad = 16 - (len(plain) % 16)
    plain += bytes([pad]) * pad

    first = bytes((plain[i] ^ _KEY16[i] ^ 42) & 0xFF for i in range(16))
    c0 = _r_block(first)

    cipher = c0
    if len(plain) > 16:
        cipher += _x_blocks(bytes(plain[16:]), c0)
    return _custom_encode(cipher)


def md5_hex(text: str) -> str:
    """小写 32 位十六进制（上游 `HEX` 表就是小写）。"""
    return hashlib.md5(text.encode("utf-8")).hexdigest()


def zse96_header(path_with_query: str, dc0: str, *,
                 zse93: str = ZSE93, body: str | None = None) -> str:
    """算出 `x-zse-96` 头的值。

    `path_with_query` 必须与请求行里的路径**逐字一致**，包括 query 的顺序
    与编码 —— 服务端是按它重算的，差一个字符就等于另一个签名。
    `body` 仅在 POST 且服务端要求把 body 纳入签名时传（发布接口需要）。
    """
    parts = [zse93, path_with_query, dc0]
    if body is not None:
        parts.append(body)
    return "2.0_" + encrypt_zse_v4(md5_hex("+".join(parts)))
