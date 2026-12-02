"""卡密授权（2026-11-02）。

一码一机 + 心跳 + 发帖令牌，服务端复用 103.117.136.167 上的
`/opt/license_server`（域名 `https://wanp.tian1she.xyz` 反代 127.0.0.1:9777）。

与同类实现的分工：
  · 本模块只管「能不能发」：激活、心跳、离线宽限、取发帖令牌；
  · 发帖闸在 `services/rollout.py`（每轮投放开始前必须换到一枚
    服务器签过名的短时效令牌）——启动闸可被 patch，执行许可在服务器。

安全口径（与服务器 app.py 的注释互为镜像）：
  · activate/heartbeat/action_token 的响应都带 Ed25519 签名，客户端
    内嵌**公钥**验签 —— 把 LICENSE_SERVER_URL 指到假服务器、或手改
    本地缓存，都伪造不出有效签名；
  · 「上次联系成功」的服务器时间以签名为准，本地明文时间戳只作展示；
    断网宽限期的计时用"本地流逝时长 + 高水位防回拨"；
  · 机器码 = MachineGuid + C: 卷序列号的 sha256，重装系统会变
    （变了对策是服务器控制台的换绑，不在这里兜）。
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from qqdrive import __version__ as _APP_VERSION

#: 服务端 `.sign_key` 对应的 Ed25519 公钥（raw 32 字节的 hex）。
#: ★ 换服务器部署时必须同步换这一行，否则验签全挂。
PUBLIC_KEY_HEX = "c485bf2197042827dc2cc52da55506462bc3df82b27cd1e28e66609f3bc18d21"

DEFAULT_SERVER = "https://wanp.tian1she.xyz"
DEFAULT_PRODUCT = "wanp"

#: 心跳间隔：6 小时（服务端限流 60 次/分，怎么都碰不到）
HEARTBEAT_INTERVAL_S = 6 * 3600
#: 断网宽限：最后一次"服务器确认 OK"之后还能用几天
GRACE_DAYS = 7
#: ★ 打包版（发给用户的 exe）宽限硬编码 1 天 —— 发布本来就要联网（发帖走
#: QQ 接口），宽限只该覆盖"我们授权服务器临时故障"，不该成为白嫖窗口。
GRACE_DAYS_FROZEN = 1
#: action_token 时效：取到后 15 分钟内有效（一轮投放 30 分钟也就发 15 条，
#: 实际上令牌在轮次开头取、当场用，15 分钟只是防"旧令牌攒着用"）
TOKEN_TTL_S = 15 * 60
#: 本地时钟回拨判定容差（放宽到 30 分钟：真实用户的钟也常不准，
#: 误判 clock_tamper 会把好人锁在门外；攻击者靠它占不到便宜——
#: 宽限起点是服务器签过名的时间，不是本地钟）
_CLOCK_TAMPER_SLACK_S = 1800
#: 本地到期判定的服务器/客户端时钟偏差容忍（到期时间也是签过名的）
_EXPIRY_SLACK_S = 6 * 3600
#: 令牌时效检查的钟差容忍（收紧：过时令牌走宽限放行，不靠这里硬拒）
_TOKEN_SKEW_S = 300

_STATE_VERSION = 3   # v3：存服务器签名，加载时重验（文件时间戳从此不可伪造）
                     # v1/v2 一律不认 —— 兼容分支=伪造文件的后门（踩过）


# ---------- 机器码 ----------

def _exe_fingerprint() -> str:
    """frozen 版客户端的完整性指纹：自身 exe 的 sha256（64 位 hex）。

    PyInstaller onefile 会把**全部字节码**塞进 exe —— 调用侧（app/cli/daily）
    的 .pyc 被 patch、或整体重打包，哈希都会变。指纹随令牌请求上报，
    服务器只放行发布版白名单里的哈希 ⇒ 「改字节码绕闸」在云端现行。
    源码运行（非 frozen）返回空串 —— 开发机不受白名单约束。
    读 38MB 一次约 50ms，令牌有缓存，每天最多算一次也无所谓。"""
    if not getattr(sys, "frozen", False):
        return ""
    try:
        h = hashlib.sha256()
        with open(sys.executable, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()
    except Exception:  # noqa: BLE001 —— 读不到就不报指纹，别影响正常授权
        return ""


def machine_code() -> str:
    """稳定机器指纹（32 位 hex）。

    MachineGuid（装系统时生成）+ C: 卷序列号（格式化才变）。
    两者都拿不到（极端环境/非 Windows）退回主机名 —— 测试与 CI 可注入。
    """
    parts: list[str] = []
    try:
        import winreg  # noqa: PLC0415 —— 只在 Windows 上可用，故意函数内 import

        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            r"SOFTWARE\Microsoft\Cryptography") as k:
            guid, _ = winreg.QueryValueEx(k, "MachineGuid")
        parts.append(str(guid))
    except Exception:  # noqa: BLE001
        pass
    try:
        import ctypes  # noqa: PLC0415

        serial = ctypes.c_ulong(0)
        if ctypes.windll.kernel32.GetVolumeInformationW(
                "C:\\", None, 0, ctypes.byref(serial), None, None, None, 0):
            parts.append(str(serial.value))
    except Exception:  # noqa: BLE001
        pass
    if not parts:
        import platform  # noqa: PLC0415

        parts.append(platform.node() or "unknown-host")
    return hashlib.sha256("|".join(parts).encode()).hexdigest()[:32]


# ---------- 验签 ----------

def verify_sig(msg: str, sig_hex: str) -> bool:
    """Ed25519 验签；cryptography 缺失/签名坏一律 False（fail-closed）。"""
    try:
        from cryptography.exceptions import InvalidSignature  # noqa: PLC0415
        from cryptography.hazmat.primitives.asymmetric.ed25519 import (  # noqa: PLC0415
            Ed25519PublicKey,
        )

        pk = Ed25519PublicKey.from_public_bytes(bytes.fromhex(PUBLIC_KEY_HEX))
        pk.verify(bytes.fromhex(sig_hex), msg.encode())
        return True
    except Exception:  # noqa: BLE001
        return False


# ---------- 状态 ----------

@dataclass(slots=True)
class LicenseState:
    """本地持久化的授权状态（`data/license.json`）。

    v3 起带 `last_sig`（服务器对 card|machine|exp|ts 的 Ed25519 签名）：
    加载时**重新验签**，验不过整份作废 —— 攻击者手改时间戳/到期时间/
    卡密都等于伪造签名。签名覆盖机器码 ⇒ 跨机拷贝同样活不下来。
    """

    card_key: str = ""
    machine: str = ""               # 绑定的机器码（与签名互为冗余，双保险）
    expires_at: str = ""            # 服务器口径的到期时间（v3 起有签名保护）
    last_ok_server_ts: str = ""     # 上次 OK 响应的签名时间戳（宽限计时基准）
    last_sig: str = ""              # 上面四元组的签名（v3）
    last_heartbeat_try: float = 0.0
    #: 仅内存：v2 迁移期（无签名）的宽限起点；v3 加载成功后不用它
    legacy_ok_local: float = 0.0

    def to_json(self) -> dict[str, Any]:
        return {"v": _STATE_VERSION, "card_key": self.card_key,
                "machine": self.machine, "expires_at": self.expires_at,
                "last_ok_server_ts": self.last_ok_server_ts,
                "last_sig": self.last_sig,
                "last_heartbeat_try": self.last_heartbeat_try}

    @classmethod
    def from_json(cls, obj: dict[str, Any]) -> "LicenseState":
        return cls(card_key=str(obj.get("card_key", "")),
                   machine=str(obj.get("machine", "")),
                   expires_at=str(obj.get("expires_at", "")),
                   last_ok_server_ts=str(obj.get("last_ok_server_ts", "")),
                   last_sig=str(obj.get("last_sig", "")),
                   last_heartbeat_try=float(obj.get("last_heartbeat_try", 0.0)),
                   legacy_ok_local=float(obj.get("last_ok_local", 0.0)))


# ---------- 高水位（防"手改宽限起点"）----------
# 真值存两处：状态文件 + 注册表（HKCU）。读的时候取 max —— 想让宽限
# 永不过期就得同时改两处；把注册表拨到未来更直接触发 clock_tamper 判死。
# 非 Windows（开发/CI）退化为内存值，测试可 monkeypatch 这两个函数。

_HWM_MEM: float = 0.0
_HWM_KEY_PATH = r"Software\qqdrive"


def _hwm_read() -> float:
    global _HWM_MEM
    try:
        import winreg  # noqa: PLC0415

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _HWM_KEY_PATH) as k:
            val, _ = winreg.QueryValueEx(k, "LicenseHWM")
            _HWM_MEM = max(_HWM_MEM, float(val))
    except Exception:  # noqa: BLE001 —— 没写过/非 Windows 都正常
        pass
    return _HWM_MEM


def _hwm_write(ts: float) -> None:
    global _HWM_MEM
    _HWM_MEM = max(_HWM_MEM, ts)
    try:
        import winreg  # noqa: PLC0415

        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, _HWM_KEY_PATH) as k:
            # ⚠️ 单位统一为**秒**（time.time() 口径）。这里曾把毫秒存进去，
            #    读回来当成秒 ⇒ 高水位跑到"未来"⇒ 全部判 clock_tamper ——
            #    单测（stub 注册表）抓不到，真实链路联调才活捉。
            winreg.SetValueEx(k, "LicenseHWM", 0, winreg.REG_QWORD,
                              int(_HWM_MEM))
    except Exception:  # noqa: BLE001
        pass


class LicenseManager:
    """激活 / 心跳 / 令牌。HTTP 用 stdlib（与 webui 同一口径：不加依赖）。

    用法（build_app 里装配到 `app.license`）：
        lm = app.license
        if lm is None or lm.ensure():   # 有效（active 或宽限期内）
            ...正常跑
    """

    def __init__(self, *, server: str = DEFAULT_SERVER,
                 product: str = DEFAULT_PRODUCT,
                 state_path: str | Path = "data/license.json",
                 grace_days: int = GRACE_DAYS,
                 timeout_s: float = 10.0) -> None:
        self.server = (server or DEFAULT_SERVER).rstrip("/")
        self.product = product
        self.path = Path(state_path)
        self.grace_days = grace_days
        self.timeout_s = timeout_s
        self.machine = machine_code()
        self._lock = threading.Lock()
        self._state = LicenseState()
        # ★ 客户端完整性指纹（frozen 才有，启动算一次缓存住）
        self._integrity = _exe_fingerprint()
        # ★ 令牌缓存：真令牌签发后的本地有效截止时刻（time.time()）。
        #   publisher 每条帖都会过闸，不缓存会把服务器每日签发额度刷爆。
        self._token_ok_until = 0.0
        self._sig_verified = False     # 状态文件里的四元组签名验过了吗
        self._load()

    # ---- 持久化 ----

    def _load(self) -> None:
        try:
            obj = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(obj, dict):
                return
            ver = int(obj.get("v", 0))
            st = LicenseState.from_json(obj)
            # ★ 跨机拷贝防线：机器码必须与本机一致（签名里也有，双保险）
            if st.machine != self.machine:
                self._state = LicenseState()
                return
            if ver >= _STATE_VERSION and st.last_sig:
                # v3：加载时重验签名 —— 文件里的时间戳/到期时间/卡密
                # 任何一个被手改，这里都验不过 ⇒ 整份作废。
                msg = (f"{st.card_key}|{st.machine}|{st.expires_at}"
                       f"|{st.last_ok_server_ts}")
                if not verify_sig(msg, st.last_sig):
                    self._state = LicenseState()
                    return
                self._sig_verified = True
                self._state = st
            # 其它（v1/v2/未知/缺签名）＝一律作废。
            # ★ v2 兼容分支曾在这里——攻击者把伪造文件标成 v2 就能绕过验签；
            #   产品尚未发过 v2 客户，无兼容负担，宁可得罪一次"重新激活"。
        except Exception:  # noqa: BLE001 —— 没有文件/坏了=未激活，不该崩
            self._state = LicenseState()

    def _save(self) -> None:
        self._state.machine = self.machine
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # ★ 原子写（与 services/envfile.py 同口径）：直接 write_text 时，
        #   写一半断电/被杀会留下截断的 JSON ⇒ 下次加载验签失败 ⇒
        #   用户被迫重新输卡密。tmp + os.replace 保证"要么旧的全，要么新的全"。
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(self._state.to_json(), ensure_ascii=False,
                                  indent=1), encoding="utf-8")
        os.replace(tmp, self.path)
        if (base := self._grace_base()) > 0:
            _hwm_write(base)

    # ---- 对外查询 ----

    def masked_card(self) -> str:
        k = self._state.card_key
        return f"{k[:4]}…{k[-4:]}" if len(k) >= 10 else ""

    def status(self) -> dict[str, Any]:
        """给 UI/日志看的完整状态。state 取值：
        unactivated / active / grace / expired / clock_tamper。"""
        st = self._state
        if not st.card_key:
            return {"state": "unactivated", "machine": self.machine,
                    "product": self.product, "server": self.server}
        # ★ 本地到期闸：到期时间在 v3 里被签名保护，离线也赖不掉 ——
        #   月卡过期后断网躲宽限这条路堵死（6h 容差吸收时钟偏差）。
        if self._sig_verified and (exp := self._parse_ts(st.expires_at)):
            if self._now() > exp + _EXPIRY_SLACK_S:
                return self._status_full("expired", 0)
        left = self._grace_left_s()
        if left is None:
            return self._status_full("clock_tamper", 0)
        if left <= 0:
            return self._status_full("expired", 0)
        state = "grace" if self._offline_too_long() else "active"
        return self._status_full(state, left)

    def _status_full(self, state: str, left: float) -> dict[str, Any]:
        return {"state": state, "machine": self.machine,
                "product": self.product, "server": self.server,
                "card": self.masked_card(), "expires_at": self._state.expires_at,
                "last_ok_server_ts": self._state.last_ok_server_ts,
                "grace_left_days": round(left / 86400, 2) if left > 0 else 0}

    def ensure(self) -> bool:
        """当前是否允许干活（active 或宽限期内）。"""
        s = self.status()
        return s["state"] in ("active", "grace")

    # ---- 宽限计时（防回拨） ----

    def _now(self) -> float:
        return time.time()

    def _grace_base(self) -> float:
        """宽限起点（可靠的那个）：
        · v3（签名验过）＝ 服务器签名时间戳 —— 服务器与本机同为 CST，
          文件被改也没用（加载时已重验）；重放旧签名只会更糟（更早起点）。
        · v2 迁移期 ＝ 旧文件里的 last_ok_local（信任一次，心跳即升级）。
        另取注册表高水位的 max 作双保险。"""
        if self._sig_verified:
            base = self._parse_ts(self._state.last_ok_server_ts) or 0.0
        else:
            base = self._state.legacy_ok_local
        return max(base, _hwm_read())

    def _grace_left_s(self) -> float | None:
        """宽限剩余秒数；检测到本地时钟被回拨返回 None（判篡改）。"""
        base = self._grace_base()
        if base <= 0:
            return 0.0
        now = self._now()
        if now < base - _CLOCK_TAMPER_SLACK_S:
            return None
        return self.grace_days * 86400 - (now - base)

    def _offline_too_long(self) -> bool:
        """宽限期判定：本地流逝是否已超宽限。与 `_grace_left_s` 配合，
        真正的"过期/禁用"由服务器在心跳里说，这里只是断网时的兜底。"""
        return (self._grace_left_s() or 0) <= 0

    # ---- HTTP ----

    def _post(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        req = urllib.request.Request(
            self.server + path,
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json",
                     "User-Agent": "qqdrive-license/1.0"},
            method="POST")
        with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def _ok_and_signed(self, resp: dict[str, Any],
                       expires_field: str = "expires_at") -> bool:
        """响应必须同时满足：ok / 四元组签名验得过 / 服务器时间没倒流。"""
        if not resp.get("ok", True):
            return False
        card, exp = self._state.card_key, str(resp.get(expires_field, ""))
        ts = str(resp.get("ts", ""))
        sig = str(resp.get("sig", ""))
        if not (card and exp and ts and sig):
            return False
        if not verify_sig(f"{card}|{self.machine}|{exp}|{ts}", sig):
            return False
        # 服务器时间回退检测：比上次签发的还旧 ⇒ 有人重放旧签名
        if st_ts := self._parse_ts(ts):
            if prev := self._parse_ts(self._state.last_ok_server_ts):
                if st_ts < prev:
                    return False
        return True

    @staticmethod
    def _parse_ts(s: str) -> float | None:
        try:
            return datetime.strptime(s, "%Y-%m-%d %H:%M:%S").timestamp()
        except Exception:  # noqa: BLE001
            return None

    # ---- 动作 ----

    def activate(self, card_key: str) -> tuple[bool, str]:
        """激活（或同机重复激活=续期语义，服务端直接放行）。"""
        card_key = card_key.strip()
        if not card_key:
            return False, "请输入卡密"
        with self._lock:
            self._state.card_key = card_key
            try:
                resp = self._post("/activate", {"card_key": card_key,
                                                "machine_code": self.machine,
                                                "product": self.product})
            except urllib.error.HTTPError as e:
                detail = ""
                try:
                    detail = json.loads(e.read().decode("utf-8")).get("detail", "")
                except Exception:  # noqa: BLE001
                    detail = str(e)
                self._state.card_key = ""
                self._save()
                return False, detail or f"激活失败（HTTP {e.code}）"
            except Exception as exc:  # noqa: BLE001
                self._state.card_key = ""
                self._save()
                return False, f"连不上授权服务器：{exc}"
            if not self._ok_and_signed(resp):
                self._state.card_key = ""
                self._save()
                return False, "服务器响应签名无效（可能被劫持）"
            self._state.expires_at = str(resp.get("expires_at", ""))
            self._state.last_ok_server_ts = str(resp.get("ts", ""))
            self._state.last_sig = str(resp.get("sig", ""))
            self._sig_verified = True
            self._save()
            return True, f"激活成功，到期 {self._state.expires_at}"

    def heartbeat(self, *, force: bool = False) -> tuple[bool, str]:
        """心跳。返回 (还能用吗, 原因)。网络失败**不算失效**（走宽限）。"""
        if not self._state.card_key:
            return False, "未激活"
        with self._lock:
            if not force and (self._now() - self._state.last_heartbeat_try
                              < HEARTBEAT_INTERVAL_S):
                return self.ensure(), "距上次心跳太近，跳过"
            self._state.last_heartbeat_try = self._now()
            try:
                resp = self._post("/heartbeat", {
                    "card_key": self._state.card_key,
                    "machine_code": self.machine,
                    # 与 activate 同口径：服务器按产品隔离判定，别让它落默认产品
                    "product": self.product})
            except Exception as exc:  # noqa: BLE001
                ok = self.ensure()
                return ok, (f"心跳网络失败（宽限剩余 "
                            f"{max(0.0, self._grace_left_s() or 0) / 86400:.1f} 天）: {exc}")
            if not resp.get("ok", False):
                # 服务器明确说不行：禁用/过期/机器码不符 —— 立刻清状态
                # （同时作废令牌缓存，别让缓存撑过一拍）
                self._token_ok_until = 0.0
                self._state.card_key = ""
                self._save()
                return False, str(resp.get("reason", "已失效"))
            if not self._ok_and_signed(resp):
                return self.ensure(), "心跳响应签名无效（可能被劫持）"
            self._state.expires_at = str(resp.get("expires_at", ""))
            self._state.last_ok_server_ts = str(resp.get("ts", ""))
            self._state.last_sig = str(resp.get("sig", ""))
            self._sig_verified = True
            self._save()
            return True, "ok"

    def _self_heal(self) -> bool:
        """宽限用尽后的自救：拿存储的卡密做一次**同机重激活**。

        服务器对同卡同机的重复激活 = 续期语义（activate 端点直接放行），
        所以「宽限用尽」不该是永久死刑 —— 只要服务器认这张卡 + 这台机器，
        一次激活就满血复活。这与用户手动重输卡密走**同一条云端判定路径**，
        不绕过任何检查；卡真被禁/已到期，activate 会明确拒绝。
        刻意不复用 activate()：那个方法失败会清空本地卡密（手动输卡场景
        的语义），自救失败应该保留现场等下一轮再试。
        """
        if not self._state.card_key:
            return False
        try:
            resp = self._post("/activate", {
                "card_key": self._state.card_key,
                "machine_code": self.machine,
                # ⚠️ 一律用 self.product（来自 LICENSE_PRODUCT），别写死
                #    DEFAULT_PRODUCT：服务器按产品隔离版本闸/额度/白名单，
                #    写死会让改配置的用户在云端记到别的产品账上。
                "product": self.product})
        except Exception:  # noqa: BLE001
            return False
        if not self._ok_and_signed(resp):
            return False
        self._state.expires_at = str(resp.get("expires_at", ""))
        self._state.last_ok_server_ts = str(resp.get("ts", ""))
        self._state.last_sig = str(resp.get("sig", ""))
        self._sig_verified = True
        self._save()
        return True

    def action_token(self, action: str = "publish") -> tuple[bool, str]:
        """高价值动作前取执行许可。返回 (ok, 说明/错误)。

        令牌本身不落地：签名校验过、时效够，就算拿到了许可；
        真正的闸在服务器（禁卡/盗版客户端在这里 403）。

        ⚠️ 网络失败**不硬拒**：与心跳同一政策 —— 服务器够不着时按
        宽限放行（宽限起点只在服务器真的确认过 OK 时前进，
        一直断网最多用满 grace_days，随后闸死）。
        """
        if not self._state.card_key:
            return False, "未激活"
        if not self.ensure():
            # ★ 宽限用尽 ≠ 永久死（2026-11-04 事故修复）：同机重激活自救。
            #   服务器认卡认机就复活（=续期语义）；禁卡/到期会被明确拒绝。
            if not (self._self_heal() and self.ensure()):
                return False, "授权已失效（过期或宽限用尽，重激活未通过）"
        # ★ 缓存命中：TTL 内复用上次签发的真令牌（不缓存宽限放行 ——
        #   那条路服务器没确认过，不能当成"持令牌"）。
        if self._now() < self._token_ok_until:
            return True, "ok"
        try:
            resp = self._post("/action_token", {
                "card_key": self._state.card_key,
                "machine_code": self.machine, "action": action,
                "product": self.product,
                # 🚨 必须带版本号：服务器有 MIN_CLIENT_VERSION 闸（按产品），
                #    不发版本 = "未知" = 426 拒签，客户端只能走宽限。
                "client_version": _APP_VERSION,
                # ★ 完整性指纹：服务器白名单只放行发布版哈希，
                #    字节码被 patch 的客户端在这里现行。
                "client_integrity": self._integrity})
        except Exception as exc:  # noqa: BLE001
            ok = self.ensure()
            return ok, ("服务器不可达，按断网宽限放行" if ok
                        else f"取发帖令牌失败：{exc}")
        if resp.get("ok") is not True:
            self._token_ok_until = 0.0
            return False, str(resp.get("reason") or resp.get("detail") or "令牌被拒")
        ts, sig = str(resp.get("ts", "")), str(resp.get("sig", ""))
        if not verify_sig(f"action|{action}|{self._state.card_key}|"
                          f"{self.machine}|{ts}", sig):
            self._token_ok_until = 0.0
            return False, "令牌签名无效（可能被劫持）"
        if (parsed := self._parse_ts(ts)) is None:
            self._token_ok_until = 0.0
            return False, "令牌时间戳无效"
        if abs(self._now() - parsed) > TOKEN_TTL_S + _TOKEN_SKEW_S:
            # 本机钟差过大 / 真拿到旧令牌：不硬拒（那会误伤钟不准的好人），
            # 与断网同一政策 —— 按宽限放行。真正的闸仍在服务器。
            ok = self.ensure()
            return ok, ("令牌时效异常，按断网宽限放行" if ok else "令牌已过期且宽限用尽")
        # ★ 签发成功：缓存到略短于令牌 TTL（留出时钟偏差余量）
        self._token_ok_until = parsed + TOKEN_TTL_S - _TOKEN_SKEW_S
        # ★ 轻量化（2026-11-04）：令牌响应自带心跳四元组签名 —— 验过就
        #   刷新 last_ok，效果与心跳完全一致。每日任务因此不再需要独立
        #   心跳请求（每客户端每天 24 → 16 次）；GUI 的 6h 心跳线程保留。
        hb_sig = str(resp.get("hb_sig", ""))
        hb_exp = str(resp.get("expires_at", ""))
        if (hb_sig and hb_exp
                and verify_sig(f"{self._state.card_key}|{self.machine}|"
                               f"{hb_exp}|{ts}", hb_sig)):
            self._state.expires_at = hb_exp
            self._state.last_ok_server_ts = ts
            self._state.last_sig = hb_sig
            self._sig_verified = True
        self._save()
        return True, "ok"

    def report_publish(self, ok_count: int) -> None:
        """发帖回执：把本轮实际发出条数报给云端记账（2026-11-02 云端判定）。

        服务器据此做用量审计：单卡当日回执量异常（远超正常 8 轮×5 条的
        节奏）自动打标，管理端可见 —— 令牌中继/脚本滥用在云端现形。
        fire-and-forget：**永不抛错、永不阻塞发帖流程**，回执只是审计
        数据，丢了无所谓（服务器本来就按「宁漏勿拦」设计）。
        """
        if not self._state.card_key or ok_count <= 0:
            return
        try:
            self._post("/publish/report", {
                "card_key": self._state.card_key,
                "machine_code": self.machine,
                "ok_count": int(ok_count),
                "product": self.product})
        except Exception:  # noqa: BLE001 —— 回执失败绝对不能影响业务
            pass

    # ---- 后台心跳线程 ----

    def start_background(self) -> threading.Thread:
        """起一个 daemon 心跳线程（webui / 每日任务启动时各起一次，
        重复调用只起一个 —— 用线程名判重）。"""
        for t in threading.enumerate():
            if t.name == "license-heartbeat" and t.is_alive():
                return t
        t = threading.Thread(target=self._bg_loop, name="license-heartbeat",
                             daemon=True)
        t.start()
        return t

    def _bg_loop(self) -> None:
        while True:
            try:
                self.heartbeat()
            except Exception:  # noqa: BLE001 —— 心跳永不炸线程
                pass
            time.sleep(HEARTBEAT_INTERVAL_S)


def build_from_config(cfg: Any) -> LicenseManager | None:
    """按 `AppConfig.license` 装配；LICENSE_ENFORCE=0 时返回 None（全放行）。

    ★ 打包版（`sys.frozen`，即发给用户的 exe）**无视 ENFORCE=0 与宽限天数
    的环境变量**：`.env` 就躺在安装目录里，用户手改一个字符就能关掉整个
    授权，那还防什么破解 —— 冻结环境下 enabled 恒 True、宽限恒 1 天
    （GRACE_DAYS_FROZEN：覆盖授权服务器临时故障够了，白嫖窗口压到最小）。
    （服务器地址/产品名仍可配，但改了也没用：响应签名验不过。）
    """
    import sys  # noqa: PLC0415

    lic = getattr(cfg, "license", None)
    if lic is None:
        return None
    enabled = bool(getattr(lic, "enabled", False))
    grace = int(getattr(lic, "grace_days", GRACE_DAYS))
    if getattr(sys, "frozen", False):
        enabled = True
        grace = GRACE_DAYS_FROZEN
    if not enabled:
        return None
    return LicenseManager(server=lic.server, product=lic.product,
                          state_path=lic.state_path,
                          grace_days=grace,
                          timeout_s=lic.timeout_s)

