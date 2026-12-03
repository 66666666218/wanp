# -*- coding: utf-8 -*-
"""卡密授权客户端(2026-10-31,当日二次加固版)。

    流程:启动时 `guard()` → 本地缓存有效(签名验得过 + 未过期 +
    机器码一致 + 时间没回拨 + 宽限期内联过网)放行;无缓存调
    `activate()` 联授权服务器换有效期;运行中后台线程每小时
    `heartbeat()`,被远程禁用/过期/超宽限 → 进程退出。

    当日加固(挡住四种最省事的破解):
    1. 服务器对 (卡密|机器码|到期时间) 做 Ed25519 签名,客户端内嵌
       公钥验签 —— 把 LICENSE_SERVER_URL 指到假服务器、或手改
       data/license.json 的有效期,都伪造不出签名;
    2. check_local 比对缓存里的机器码与本机 —— 拷别人的缓存过来没用;
    3. 注册表记「时间高位水位」—— 系统时钟往回拨超 5 分钟即拒绝;
    4. guard 不再单看 .env:只要项目里没有 data/.dev_mode 标记文件,
       LICENSE_REQUIRED 改成 0 也强制验卡(开发机想关闸就 touch 它)。

    ★ 诚实定位:这挡的是"转发安装包/改配置/改缓存/搭假服务器"。
      仍然挡不住会改 Python 源码的人(删 guard 三行) —— 那要靠交付时
      打编译包(PyArmor/PyInstaller)和把价值搬上云(第二档)。
"""
from __future__ import annotations

import hashlib
import json
import sys
import threading
import time
import urllib.request
from datetime import datetime
from pathlib import Path

from config.settings import get_settings

LICENSE_FILE = Path("data/license.json")
#: 存在这个文件 = 开发机自用模式,guard 放行(见 guard() 注释)
DEV_MARKER = Path("data/.dev_mode")
#: 交付包完整性清单(make_release.py 构建时生成+私钥签名)。
#: 开发机没有它 → 跳过自检;交付包里有 → 启动必须验过。
INTEGRITY_FILE = Path("release.integrity")

#: 授权服务器 Ed25519 签名公钥(license_server/.sign_key 配对)。
#: ★ 私钥永远只在授权服务器上;换公钥 = 全部已发卡密作废重发。
ED25519_PUB = bytes.fromhex(
    "c485bf2197042827dc2cc52da55506462bc3df82b27cd1e28e66609f3bc18d21")

#: 时间回拨容忍度(秒)。NTP 微调/夏令时级别的波动不算破解
ROLLBACK_TOLERANCE_S = 300


def machine_code() -> str:
    """稳定的机器指纹:Windows 取注册表 MachineGuid,其他系统取
    /etc/machine-id,再兜底 MAC。只留 sha256 前 16 位(脱敏 + 定长)。"""
    raw = ""
    try:
        if sys.platform == "win32":
            import winreg
            with winreg.OpenKey(
                    winreg.HKEY_LOCAL_MACHINE,
                    r"SOFTWARE\Microsoft\Cryptography") as k:
                raw = str(winreg.QueryValueEx(k, "MachineGuid")[0])
        else:
            p = Path("/etc/machine-id")
            if p.exists():
                raw = p.read_text(encoding="utf-8").strip()
    except Exception:
        pass
    if not raw:
        raw = str(hex(hash("fallback")))  # pragma: no cover - 极端环境
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


# ---------------- 时间高位水位(防回拨) ----------------

def _hw_read() -> float:
    """读历史见过的最大 Unix 时间。注册表为主,文件兜底。"""
    try:
        if sys.platform == "win32":
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                                r"Software\ZidongFatieYanghao") as k:
                return float(winreg.QueryValueEx(k, "LicenseHW")[0])
    except Exception:
        pass
    try:
        return float((LICENSE_FILE.parent / ".lic_hw").read_text())
    except Exception:
        return 0.0


def _hw_write(v: float) -> None:
    try:
        if sys.platform == "win32":
            import winreg
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER,
                                  r"Software\ZidongFatieYanghao") as k:
                winreg.SetValueEx(k, "LicenseHW", 0, winreg.REG_SZ, repr(v))
            return
    except Exception:
        pass
    try:  # 兜底:跟授权缓存放一起
        LICENSE_FILE.parent.mkdir(parents=True, exist_ok=True)
        (LICENSE_FILE.parent / ".lic_hw").write_text(repr(v))
    except Exception:
        pass


def _rollback_check() -> tuple[bool, str]:
    """时钟比历史见过的最大时间早太多 = 回拨破解,拒绝。"""
    now = time.time()
    hw = _hw_read()
    if hw - now > ROLLBACK_TOLERANCE_S:
        return False, (f"检测到系统时间回拨"
                       f"(比上次记录早 {(hw - now) / 3600:.0f} 小时)")
    if now > hw:
        _hw_write(now)
    return True, ""


# ---------------- 服务器响应验签 ----------------

def _verify_msg(msg: str, sig: str) -> bool:
    """通用验签:授权服务器私钥对任意 msg 的 Ed25519 签名。"""
    if not sig:
        return False
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import (
            Ed25519PublicKey)
        Ed25519PublicKey.from_public_bytes(ED25519_PUB).verify(
            bytes.fromhex(sig), msg.encode())
        return True
    except Exception:
        return False


def verify_sig(card_key: str, mc: str, exp: str, sig: str, ts: str = "") -> bool:
    """验授权服务器签名。ts 传空 = 旧三段格式(兼容历史缓存判废);
    传了 = 新四段格式(卡密|机器码|到期|服务器时间戳),宽限期以
    服务器签过名的时间为基准,客户端改 last_check 不再有用。"""
    if not sig:
        return False
    msg = f"{card_key}|{mc}|{exp}|{ts}" if ts else f"{card_key}|{mc}|{exp}"
    return _verify_msg(msg, sig)


# ---------------- 交付包完整性自检(反 REA 式攻击,2026-10-31) ----------------

def _project_root() -> Path:
    """授权缓存(data/)的上一级 = 项目根。与 LICENSE_FILE 同锚点。"""
    return LICENSE_FILE.parent.parent


def verify_integrity() -> tuple[bool, str]:
    """代码完整性自检:重算全部代码文件哈希,对构建时私钥签名验签。

    ★ 针对的攻击:REA 类 AI 逆向不走"读懂再改",而是直接 patch 客户端
      文件(改 pyc 字节、替换/包裹混码模块)。pyarmor 挡"读",这里挡
      "改" —— 清单里任何一个文件变一个字节,验签就失败,拒绝启动。
      清单本身也在签名覆盖之外无法伪造(客户端只嵌公钥)。
    清单缺失的两种情形:
    - 开发机(没有 README_交付.md)→ 放行;
    - 交付包被删了清单 → 拒绝(2026-10-31 补:否则删掉清单就能
      绕过完整性检查自由改 pyc —— 攻击者视角自查出的洞)。
    """
    root = _project_root()
    mpath = root / INTEGRITY_FILE
    if not mpath.exists():
        if (root / "README_交付.md").exists():
            return False, "完整性清单丢失(交付包被拆改,请用原始压缩包)"
        return True, ""                     # 开发形态:无清单,跳过
    try:
        m = json.loads(mpath.read_text(encoding="utf-8"))
        files: dict = m["files"]
        sig: str = m["sig"]
    except Exception:
        return False, "完整性清单损坏或被替换"
    bad = []
    for rel, want in files.items():
        f = root / rel
        if not f.exists():
            bad.append(f"{rel}(丢失)")
            continue
        import hashlib
        if hashlib.sha256(f.read_bytes()).hexdigest() != want:
            bad.append(f"{rel}(被修改)")
    if bad:
        return False, "代码文件被篡改:" + ";".join(bad[:5])
    import hashlib
    payload = json.dumps(files, sort_keys=True, ensure_ascii=False)
    if not _verify_msg(payload, sig):
        return False, "完整性清单签名无效(清单本身被伪造)"
    return True, ""


def _check_injection() -> tuple[bool, str]:
    """解释器启动注入探测(2026-10-31,攻击者视角自查补的洞)。

    ★ 最省事的破解不是改文件(会被完整性自检抓),而是往 site-packages
      丢一个 .pth / sitecustomize,在解释器启动时把 guard/check_local/
      action_token 换成空函数 —— 文件没动,完整性自检照常通过。
      这里查不到"将来会发生的 hook",但能拦最常见的两种载体。
      攻击者可以让 hook 先跑再把 sys.modules 洗掉 —— 军备竞赛,
      这里抬高的是成本,不是绝对防御。
    """
    for name in ("sitecustomize", "usercustomize"):
        mod = sys.modules.get(name)
        f = getattr(mod, "__file__", None)
        if not (mod is not None and f):
            continue
        fp = str(Path(f).resolve()).lower()
        # 放行两种正常情形:解释器自带目录(site-packages 里的合法定制)
        # 与项目目录。其余(第三方软件往 PYTHONPATH 塞的 shim 等)拦截。
        safe = (fp.startswith(str(Path(sys.prefix).resolve()).lower())
                or fp.startswith(str(_project_root().resolve()).lower()))
        if not safe:
            return False, (f"检测到解释器启动注入({name}: {f}),"
                           "请用干净的 Python 环境运行")
    return True, ""


# ---------------- 动作令牌(发帖执行许可,2026-10-31) ----------------

#: 令牌缓存时长(秒):断网/服务器抖动时,缓存内的令牌继续用 ——
#: 1h 是「禁卡后断网赖用」的最大窗口(买卡后防线,2026-10-31 收紧:
#: 原来 6h,禁一张卡最多还能白发 6 小时的帖;正常客户断网超 1h
#: 本来也该处理别的活,影响可接受)
_TOKEN_MAX_AGE_S = 1 * 3600
#: 新令牌的 ts 容差(秒):服务器签发时间与本机差太多 = 重放的旧令牌
_TOKEN_TS_TOLERANCE_S = 600
_token_cache: dict = {}


def action_token(action: str = "publish", st=None) -> tuple[bool, str]:
    """核心动作执行前必须过这里:验证「服务器私钥签发的动作令牌」。

    ★ 为什么启动闸之外还要这一道:guard 跑在客户端,理论上可被 patch;
      而发帖的执行许可在服务器手里 —— 离线 patch 掉 guard 也发不出帖,
      卡被禁用/盗版客户端在这里现行。

    返回 (True, "") 或 (False, 原因)。网络失败时 6h 内的缓存令牌兜底
    (授权服务器短暂不可用不拖垮正常客户),缓存也拿不出才拒绝。
    """
    st = st or get_settings()
    ok, why = check_local(st)
    if not ok:
        return False, f"授权失效:{why}"
    s = _load()
    ck, mc = s.get("card_key", ""), machine_code()

    cached = _token_cache.get((ck, action))
    if cached:
        age = time.time() - cached["monotonic"]
        if (age <= _TOKEN_MAX_AGE_S
                and _verify_msg(f"action|{action}|{ck}|{mc}|{cached['ts']}",
                               cached["sig"])):
            return True, ""
    try:
        r = _post(st.license_server_url.rstrip("/") + "/action_token",
                  {"card_key": ck, "machine_code": mc, "action": action,
                   "product": getattr(st, "license_product", "") or "",
                   "client_version": getattr(st, "client_version", "") or ""})
    except Exception as exc:
        return False, f"拿不到动作令牌(授权服务器不可达):{exc}"
    ts, sig = r.get("ts", ""), r.get("sig", "")
    if not ts or not _verify_msg(f"action|{action}|{ck}|{mc}|{ts}", sig):
        return False, "动作令牌签名无效(疑似假服务器)"
    try:
        delta = abs(time.time() - datetime.strptime(
            ts, "%Y-%m-%d %H:%M:%S").timestamp())
    except ValueError:
        return False, "动作令牌时间格式异常"
    if delta > _TOKEN_TS_TOLERANCE_S:
        return False, "动作令牌是重放的旧令牌"
    _token_cache[(ck, action)] = {"ts": ts, "sig": sig,
                                  "monotonic": time.time()}
    return True, ""


def llm_credentials(st=None) -> tuple[str, str] | None:
    """LLM 云代理凭据(第二档防破解,2026-10-31)。

    `llm_via_license_server=1` 时返回 `(授权服务器/llm, 凭据)`:

    * 配了 `LLM_KEY`(wpk_ 独立 AI key)→ 直接用它作 Bearer。这类客户只买
      AI 额度,不装软件卡;禁软件卡不会掐掉 AI,禁 key 也不影响软件。
    * 否则 → 老路径 `卡密|机器码`,真实 LLM key 只存在授权服务器上,
      软件被破解也调不了 AI,软件卡被禁用 AI 一起停。

    未启用/没有可用凭据时返回 None,调用方回落本地 .env(客户自配 key)。
    """
    st = st or get_settings()
    if not st.llm_via_license_server or not st.license_server_url:
        return None
    base = st.license_server_url.rstrip("/") + "/llm"
    # ★ 独立 key 优先:它自己就是 Bearer,不带 `|`、不查机器码
    key = (getattr(st, "llm_key", "") or "").strip()
    if key:
        return (base, key)
    ck = _load().get("card_key", "")
    if not ck:
        return None
    return (base, f"{ck}|{machine_code()}")


def _post(url: str, payload: dict, timeout: int = 12) -> dict:
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


def _load() -> dict:
    try:
        return json.loads(LICENSE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def cached_card() -> str:
    """本机当前生效的卡密（没有则空串）。

    2026-11-20 加：购买接口轮询到 paid 后要判断"这张卡是不是已经在本机了"，
    否则每次刷新都会重新调一次 `/activate`，把心跳/激活次数刷成一堆噪声。
    """
    return str(_load().get("card_key") or "")


def _save(state: dict) -> None:
    LICENSE_FILE.parent.mkdir(parents=True, exist_ok=True)
    LICENSE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=1),
                            encoding="utf-8")


def _server_url_safe(st=None) -> tuple[bool, str]:
    """★ 远程授权服务器强制 HTTPS(2026-10-31 全方面收口)。

    上 VPS 后如果还是 http:// 裸奔,激活/心跳请求里的卡密在网络
    任何一跳都可被嗅探 —— 拿到卡密+机器码就能在自己机器重放激活。
    本机回环(127.0.0.1/localhost)豁免;其余一律要求 https://。
    """
    st = st or get_settings()
    u = (st.license_server_url or "").strip()
    if not u:
        return False, "未配置 LICENSE_SERVER_URL"
    try:
        from urllib.parse import urlparse
        p = urlparse(u)
        host = (p.hostname or "").lower()
    except Exception:
        return False, f"LICENSE_SERVER_URL 无法解析:{u}"
    if p.scheme != "https" and host not in ("127.0.0.1", "localhost", "::1"):
        return False, ("授权服务器地址必须用 HTTPS(防止卡密在网络上"
                       f"被嗅探):当前 {u} —— 联系服务商索取 https 地址")
    return True, ""


def activate(card_key: str, st=None) -> dict:
    """拿卡密换有效期,验签通过才写本地缓存。抛 ValueError 带服务端原话。"""
    st = st or get_settings()
    ok, why = _server_url_safe(st)
    if not ok:
        raise ValueError(why)
    mc = machine_code()
    try:
        r = _post(st.license_server_url.rstrip("/") + "/activate",
                  {"card_key": card_key, "machine_code": mc,
                   "product": getattr(st, "license_product", "") or "",
                   "client_version": getattr(st, "client_version", "") or ""})
    except Exception as exc:
        raise ValueError(f"联系授权服务器失败:{exc}") from exc
    exp, sig, ts = r.get("expires_at", ""), r.get("sig", ""), r.get("ts", "")
    if not exp or not ts or not verify_sig(card_key, mc, exp, sig, ts):
        raise ValueError("服务器响应签名无效(疑似假服务器),拒绝写入")
    state = {"card_key": card_key, "machine_code": mc, "expires_at": exp,
             "sig": sig, "ts": ts,
             "last_check": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
    _save(state)
    _rollback_check()                     # 激活成功,顺手抬高水位
    return state


def check_local(st=None) -> tuple[bool, str]:
    """只看本地缓存,不打网:签名验得过 + 未过期 + 机器码一致 +
    时间没回拨 + 上次联网在宽限期内 → True。"""
    st = st or get_settings()
    ok, why = _rollback_check()
    if not ok:
        return False, why
    s = _load()
    if not s.get("card_key"):
        return False, "未激活(没有本地授权缓存)"
    if s.get("machine_code", "") != machine_code():
        return False, "机器码不匹配(缓存来自其他机器)"
    exp = s.get("expires_at", "")
    if not exp:
        return False, "授权缓存损坏(缺有效期)"
    if not verify_sig(s["card_key"], s["machine_code"], exp, s.get("sig", ""),
                      s.get("ts", "")):
        return False, "授权缓存被篡改(签名无效)"
    if exp < datetime.now().strftime("%Y-%m-%d %H:%M:%S"):
        return False, f"授权已于 {exp} 过期"
    # ★ 宽限期基准 = 服务器签过名的时间戳(缓存里叫 ts),不是明文的
    #   last_check —— 后者攻击者改一行就能让宽限期永远用不完。
    #   旧格式缓存(无 ts)一律判废,逼一次心跳换成新格式。
    ts = s.get("ts", "")
    if not ts:
        return False, "授权缓存格式过旧,需要联网刷新"
    try:
        delta_h = (datetime.now()
                   - datetime.strptime(ts, "%Y-%m-%d %H:%M:%S")).total_seconds() / 3600
    except ValueError:
        return False, "授权缓存损坏(时间戳格式异常)"
    if delta_h < -1:                        # 比服务器签发时间还新 = 时钟被动过
        return False, "检测到系统时间异常(早于授权服务器校准时间)"
    if delta_h > max(1, int(st.license_offline_grace_hours)):
        return False, (f"离线超过宽限期({st.license_offline_grace_hours}h),"
                       "需要联网重新校验")
    return True, ""


def public_state(st=None) -> dict:
    """给控制台看的授权状态（2026-11-20）。

    ★ `ok=False` 有两种完全不同的意思：**真过期**和**离线太久需要联网**。
      只回 ok 会让前端把"重启一下就好"显示成"授权到期了" —— 客户会去
      买一张不需要的新卡。所以把 `expires_at` 和 `grace_hours` 一起给出，
      由前端按"有效期还在但校验不过"来区分措辞。
    """
    st = st or get_settings()
    s = _load()
    ok, why = check_local(st)
    exp = str(s.get("expires_at") or "")
    days = None
    if exp:
        try:
            days = (datetime.strptime(exp, "%Y-%m-%d %H:%M:%S")
                    - datetime.now()).days
        except ValueError:
            days = None
    card = str(s.get("card_key") or "")
    return {"required": bool(st.license_required), "ok": ok, "why": why,
            "card_tail": card[-6:] if card else "", "expires_at": exp,
            "days_left": days, "machine_code": machine_code(),
            "grace_hours": int(st.license_offline_grace_hours)}


def heartbeat(st=None) -> tuple[bool, str]:
    """联服务器刷新状态。网络失败不立刻判死(宽限期兜底);
    联上了但签名不对 = 假服务器,当场判死。"""
    st = st or get_settings()
    ok, why = _server_url_safe(st)
    if not ok:
        return False, why
    s = _load()
    ck = s.get("card_key", "")
    if not ck:
        return False, "未激活"
    try:
        r = _post(st.license_server_url.rstrip("/") + "/heartbeat",
                  {"card_key": ck, "machine_code": s.get("machine_code", ""),
                   "product": getattr(st, "license_product", "") or "",
                   "client_version": getattr(st, "client_version", "") or ""})
    except Exception as exc:
        ok, why = check_local(st)
        return ok, (why or f"心跳失败(宽限期内,继续用):{exc}")
    s["last_check"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if not r.get("ok"):
        _save(s)                       # last_check 照样刷新,别让宽限期兜假底
        return False, r.get("reason", "授权服务器拒绝")
    exp, sig, ts = r.get("expires_at", ""), r.get("sig", ""), r.get("ts", "")
    if not verify_sig(ck, s.get("machine_code", ""), exp, sig, ts):
        _save(s)
        return False, "服务器响应签名无效(疑似假服务器)"
    if exp:
        s["expires_at"] = exp
        s["sig"] = sig
        s["ts"] = ts
    _save(s)
    _rollback_check()
    return True, ""


def _heartbeat_loop() -> None:
    import logging
    log = logging.getLogger("app.license")
    while True:
        time.sleep(3600)
        try:
            ok, why = heartbeat()
            if not ok:
                log.error("授权失效,程序退出:%s", why)
                os_kill()
        except Exception as exc:  # noqa: BLE001
            # ★ 2026-11-24 修(审计 #12):原来裸 `except: pass`。`heartbeat()`
            #   只在**返回** (False, why) 时才走 os_kill;若它内部抛异常
            #   (响应解析/签名库/写缓存失败),这里吞掉 = 远程禁卡若表现为
            #   异常会被无限期忽略。至少留痕;连续异常和"明确失效"同级处理。
            log.warning("授权心跳自身异常(下个周期重试):%s: %s",
                        type(exc).__name__, str(exc)[:160])


def os_kill() -> None:                  # pragma: no cover - 只在真失效时走
    import os
    os._exit(2)


def start_heartbeat_thread() -> None:
    threading.Thread(target=_heartbeat_loop, daemon=True,
                     name="license-heartbeat").start()


#: 运行模式（2026-11-20）：full = 正常；renewal = 授权失效，只留控制台 + 购买。
#: ★ 由 `guard()` 在启动时定，`create_app()` 读它决定挂哪些路由。
#:   不放进 settings：它是**本进程的生命周期状态**，不是配置项 —— 写进 .env
#:   就等于给人一个"改成 full 就绕过"的开关。
_RUNTIME_MODE = "full"


def current_mode() -> str:
    """当前运行模式（full / renewal）。未跑过 guard 的进程默认 full。

    ★ 为什么默认 full：单元测试和工具脚本 import 这个包时并不验卡。
      真正的门在 `guard()` —— 它没跑过，就说明这条进程根本不是部署形态。
    """
    return _RUNTIME_MODE


def set_mode(mode: str) -> str:
    global _RUNTIME_MODE
    _RUNTIME_MODE = mode if mode in ("full", "renewal") else "full"
    return _RUNTIME_MODE


def _renewable(why: str) -> bool:
    """这次失败是"该付钱了"，还是"这机器不对劲"？

    ★ 只有前一类给续费模式。篡改签名 / 机器码不符 / 时钟回拨 / 完整性
      失败一律退出 —— 那是在绕过授权，不是来买卡的。把这两种混为一谈，
      等于给破解留一条"让它以为我过期了"的路。
    """
    s = _load()
    if not s.get("card_key"):
        return True                      # 未激活：第一次装机，正好要买卡
    exp = str(s.get("expires_at") or "")
    if exp and exp < datetime.now().strftime("%Y-%m-%d %H:%M:%S"):
        return True                      # 真过期
    if "离线超过宽限期" in why:
        return True                      # 有效期还在，联网就能恢复
    return False


def guard(st=None) -> str:
    """入口闸。★ 不再单看 .env 的 LICENSE_REQUIRED —— 客户把它改成 0
    就白改:只要项目目录里没有 `data/.dev_mode` 标记文件,一律强制验卡
    (开发机自己想关闸,建这个文件即可;交付包里不会有它)。"""
    st = st or get_settings()
    if DEV_MARKER.exists() and not st.license_required:
        return set_mode("full")         # 开发自用模式:双条件才放行
    ok, why = _server_url_safe(st)
    if not ok:
        print(f"[授权] {why}")
        sys.exit(2)
    ok, why = _check_injection()
    if not ok:
        print(f"[授权] {why}")
        print("[授权] 若非本机安全软件所为,请清理 Python 环境后重试。")
        sys.exit(2)
    ok, why = verify_integrity()
    if not ok:
        print(f"[授权] 交付包完整性自检失败,拒绝启动:{why}")
        print("[授权] 交付包内的代码文件被改动过(或损坏),请联系服务商换包;"
              "自行修改代码会导致授权失效。")
        sys.exit(2)
    ok, why = check_local(st)
    if not ok:
        s = _load()
        if s.get("card_key"):
            # 有缓存但本地判死:联一次网确认(可能服务器已续期/缓存过期)
            try:
                ok, why = heartbeat(st)
            except Exception as exc:
                why = f"{why};联服务器也失败:{exc}"
    if not ok:
        # ★ 2026-11-20:到期/未激活不再直接退出。以前 exit 之后客户连控制台
        #   都打不开,续费只能找客服 —— 而"续费"这件事本来就该自助。
        #   只放行"该付钱了"这一种；篡改/机器码不符仍然 exit(见 _renewable)。
        if _renewable(why):
            print(f"[授权] {why}")
            print("[授权] 进入**续费模式**:只启动控制台与购买入口,"
                  "发布/采集/养号全部不运行。")
            print(f"[授权] 打开 http://127.0.0.1:{st.web_port}/ 买卡;"
                  "激活成功后重启服务即可恢复全部功能。")
            return set_mode("renewal")
        print(f"[授权] 本机未获授权,程序拒绝启动:{why}")
        print("[授权] 激活:python tools/license_activate.py --card <卡密>")
        sys.exit(2)
    start_heartbeat_thread()
    return set_mode("full")
