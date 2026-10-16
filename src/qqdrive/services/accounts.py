"""网盘多账号池：凭据存放 + 轮换 + 健康标记。

## 为什么需要它

单账号时这三件事都是硬伤，且**互相叠加**：

| 问题 | 单账号的表现 |
| --- | --- |
| 空间 | 夸克盘 86/86 TB 满 → 转存全失败 → 只能消耗存量 |
| 取材范围 | 只有一个盘的东西可发，发完即止 |
| 风控 | 建分享是写操作，一个号密集建链必然撞限流 |

多账号把这三件事同时缓解：**每个号有自己的空间、自己的存量、自己的写配额**。

## 轮换不能是「进程内计数器」

`daily` 是被 Windows 计划任务**每次新起一个进程**跑的（一天 2-6 轮）。
如果轮换状态只在内存里，每轮都从第一个号开始 —— 1 号号被反复用、其余号永远轮不到，
**多账号等于没开**。所以轮换位置与冷却状态都**落盘**（`config/accounts.state.json`）。

## 两条纪律

1. **凭据不打印、不进日志、不进日报** —— 打印出来的 cookie 等同交出账号。
   `Account.__repr__` / `__str__` 里 cookie 一律脱敏。
2. **失败必须留痕且要能自动恢复** —— 一个号失败就**永久拉黑**是错的
   （可能只是限流，过一会就好）。这里是**冷却**：连续失败 N 次后禁用一段时间，
   到点自动放回池子；成功一次即清零失败计数。
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

#: 账号凭据文件（**严禁提交**，已 gitignore）
DEFAULT_ACCOUNTS_FILE = "config/accounts.json"

#: 轮换位置与冷却状态（进程间共享）
DEFAULT_STATE_FILE = "config/accounts.state.json"

#: 连续失败几次后把这个号放进冷却
MAX_FAILS = 3

#: 冷却时长（秒）—— 撞限流的恢复周期实测在分钟级，给 30 分钟足够
COOLDOWN_SECONDS = 1800

#: 支持的网盘
PLATFORMS = ("quark", "baidu", "xunlei")


class AccountsError(RuntimeError):
    """账号池不可用（文件坏了 / 一个可用账号都没有）。"""


def _env_file_value(var: str) -> str:
    """从项目根的 `.env` 里读一个值（不依赖 python-dotenv）。

    只读这一项、只读文件，**不把整个 .env 灌进 os.environ** ——
    那是 config 模块的职责，这里不该有副作用。
    ⚠️ 必须自己读文件：计划任务新起的进程里没有这些环境变量
    （实测 `accounts list` 显示"没有配置账号"，而 `.env` 里明明有值）。
    """
    for base in (Path.cwd(), Path(__file__).resolve().parents[3]):
        fp = base / ".env"
        if not fp.exists():
            continue
        try:
            for line in fp.read_text(encoding="utf-8", errors="replace").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, _, v = line.partition("=")
                if k.strip() == var:
                    return v.strip().strip('"').strip("'")
        except OSError:
            continue
    return ""


def _mask(secret: str) -> str:
    """脱敏：只留头尾各 4 个字符，长度照实报。

    ⚠️ 必须连**长度**都只给量级 —— 明文 cookie 的一个字符都不该进日志。
    """
    s = secret or ""
    if not s:
        return "<空>"
    if len(s) <= 12:
        return f"<{len(s)}字符>"
    return f"{s[:4]}…{s[-4:]} ({len(s)}字符)"


@dataclass(slots=True)
class Account:
    """一个网盘账号。

    `cookie` 是主凭据（夸克 / 百度都用它）；迅雷要的是 `refresh_token` 三件套，
    塞在 `extra` 里（`client_id` / `device_id` 与 captcha 三者绑定，缺一不可）。
    """

    platform: str
    label: str = ""
    cookie: str = ""
    extra: dict[str, Any] = field(default_factory=dict)
    enabled: bool = True

    @property
    def name(self) -> str:
        return self.label or self.platform

    def __repr__(self) -> str:  # 凭据脱敏，防止误进日志
        return (f"Account(platform={self.platform!r}, label={self.label!r}, "
                f"cookie={_mask(self.cookie)}, enabled={self.enabled})")

    __str__ = __repr__


@dataclass(slots=True)
class AccountRegistry:
    """读 `config/accounts.json`，按网盘给出可用账号列表。

    向后兼容：`accounts.json` 里某个网盘没配时，**退回 `.env` 的单账号**
    （`QUARK_COOKIE` 等）—— 老部署不该因为加了多账号就立刻跑不起来。
    """

    path: Path
    _data: dict[str, list[Account]] = field(default_factory=dict)

    # ---------- 加载 ----------

    @classmethod
    def load(cls, path: str | Path = DEFAULT_ACCOUNTS_FILE,
             *, env_fallback: bool = True) -> AccountRegistry:
        p = Path(path)
        raw: dict[str, Any] = {}
        if p.exists():
            try:
                raw = json.loads(p.read_text(encoding="utf-8"))
            except (ValueError, OSError) as exc:
                # ⚠️ 凭据文件坏了要**喊出来**，不能静默当"没配账号" ——
                # 那会让整个投放阶段一条都发不出，而日志上只看到"没有可用账号"。
                raise AccountsError(f"账号文件解析失败 {p}: {exc}") from exc
        if not isinstance(raw, dict):
            raise AccountsError(f"账号文件格式应为对象，实际是 {type(raw).__name__}")

        data: dict[str, list[Account]] = {}
        for plat, items in raw.items():
            key = str(plat).strip().lower()
            if key not in PLATFORMS:
                continue
            if not isinstance(items, list):
                continue
            accs = []
            for it in items:
                if not isinstance(it, dict):
                    continue
                accs.append(Account(
                    platform=key,
                    label=str(it.get("label") or "").strip(),
                    cookie=str(it.get("cookie") or "").strip(),
                    extra={k: v for k, v in it.items()
                           if k not in ("label", "cookie", "enabled", "platform")},
                    enabled=bool(it.get("enabled", True)),
                ))
            data[key] = accs

        reg = cls(path=p, _data=data)
        if env_fallback:
            reg._apply_env_fallback()
        return reg

    def _apply_env_fallback(self) -> None:
        """`.env` 里的单账号折成一个账号 —— 只在同名网盘**一个都没配**时生效。

        ⚠️ 必须**自己读 `.env` 文件**而不能只看 `os.environ`：
        计划任务新起的进程里没有这些变量（实测 `accounts list` 显示"没有配置账号"，
        而 `.env` 里明明有 `QUARK_COOKIE`）—— 那样老部署会突然一条都发不出。
        """
        mapping = (("quark", "QUARK_COOKIE"), ("baidu", "BAIDU_COOKIE"))
        for plat, var in mapping:
            if self._data.get(plat):
                continue
            cookie = (os.environ.get(var) or _env_file_value(var) or "").strip()
            if cookie:
                self._data[plat] = [Account(platform=plat, label="env", cookie=cookie)]

    # ---------- 查询 ----------

    def platforms(self) -> list[str]:
        return [p for p in PLATFORMS if self._data.get(p)]

    def accounts(self, platform: str) -> list[Account]:
        return [a for a in self._data.get(str(platform).strip().lower(), [])
                if a.enabled and (a.cookie or a.extra)]

    def all_accounts(self) -> list[Account]:
        out: list[Account] = []
        for p in self.platforms():
            out.extend(self.accounts(p))
        return out

    def count(self, platform: str | None = None) -> int:
        if platform:
            return len(self.accounts(platform))
        return len(self.all_accounts())

    # ---------- 写入 ----------

    def save(self) -> Path:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload: dict[str, list[dict[str, Any]]] = {}
        for plat, accs in self._data.items():
            payload[plat] = [{"label": a.label, "cookie": a.cookie,
                              "enabled": a.enabled, **a.extra} for a in accs]
        self.path.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                             encoding="utf-8")
        return self.path

    def add(self, platform: str, cookie: str, *, label: str = "",
            extra: dict[str, Any] | None = None, enabled: bool = True) -> Account:
        key = str(platform).strip().lower()
        if key not in PLATFORMS:
            raise AccountsError(f"未知网盘 {platform!r}（可选：{'/'.join(PLATFORMS)}）")
        cookie = (cookie or "").strip()
        if not cookie and not extra:
            raise AccountsError("cookie 与 extra 不能都为空")
        self._data.setdefault(key, [])
        # 同一个 label 覆盖（重粘 cookie 是常态），否则会越积越多
        self._data[key] = [a for a in self._data[key] if a.label != label]
        acc = Account(platform=key, label=label or f"{key}{len(self._data[key]) + 1}",
                      cookie=cookie, extra=dict(extra or {}), enabled=enabled)
        self._data[key].append(acc)
        return acc


@dataclass(slots=True)
class AccountRotator:
    """按网盘轮转取号，**位置与冷却都落盘**。

    冷却的意义：一个号连续失败（多半是限流或登录态失效）时，
    **继续拿它试只会加深限流**，换号才是正解；但也不能永久拉黑 ——
    过一阵它可能就好了，所以是**带到期时间的禁用**。
    """

    registry: AccountRegistry
    state_path: Path
    _state: dict[str, Any] = field(default_factory=dict)

    # ---------- 状态 ----------

    @classmethod
    def load(cls, registry: AccountRegistry,
             state_path: str | Path = DEFAULT_STATE_FILE) -> AccountRotator:
        p = Path(state_path)
        state: dict[str, Any] = {}
        if p.exists():
            try:
                state = json.loads(p.read_text(encoding="utf-8"))
            except (ValueError, OSError):
                # 状态文件坏了不致命 —— 从零开始轮转即可，**不要因此拒绝投放**
                state = {}
        if not isinstance(state, dict):
            state = {}
        state.setdefault("cursor", {})
        state.setdefault("cooldown", {})
        return cls(registry=registry, state_path=p, _state=state)

    def _save(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self.state_path.write_text(
            json.dumps(self._state, ensure_ascii=False, indent=2), encoding="utf-8")

    @staticmethod
    def _key(account: Account) -> str:
        return f"{account.platform}/{account.label}"

    def _cool_until(self, key: str) -> float:
        return float(self._state["cooldown"].get(key, {}).get("until", 0) or 0)

    def is_cooling(self, account: Account) -> bool:
        return self._cool_until(self._key(account)) > time.time()

    # ---------- 取号 ----------

    def available(self, platform: str) -> list[Account]:
        """当前**不在冷却中**的账号。"""
        return [a for a in self.registry.accounts(platform) if not self.is_cooling(a)]

    def next(self, platform: str, *, log: Any = None) -> Account | None:
        """取下一个可用账号（轮转），没有就返回 None。

        ⚠️ 返回 None 的语义是「这个网盘**当前**没有可用号」，
        调用方应当换一个网盘，而不是报错终止整轮。
        """
        pool = self.available(platform)
        if not pool:
            cooled = self.registry.accounts(platform)
            if cooled and log:
                soonest = min(self._cool_until(self._key(a)) for a in cooled)
                log(f"   ⏸ {platform} 全部 {len(cooled)} 个号在冷却中"
                    f"（最早 {int(max(soonest - time.time(), 0))}s 后恢复）")
            return None
        cur = int(self._state["cursor"].get(platform, 0) or 0)
        acc = pool[cur % len(pool)]
        self._state["cursor"][platform] = (cur + 1) % max(len(pool), 1)
        self._save()
        return acc

    # ---------- 结果回写 ----------

    def mark_ok(self, account: Account) -> None:
        """成功一次 → 清零失败计数、解除冷却。

        ⚠️ 必须真的解除冷却：一个号在冷却期内如果被证明是好的（比如手工重试成功），
        继续压着它不用是白白浪费一个号。
        """
        key = self._key(account)
        self._state["cooldown"].pop(key, None)
        self._save()

    def mark_fail(self, account: Account, reason: str = "", *,
                  log: Any = None) -> bool:
        """失败一次 → 计数 +1；连续 `MAX_FAILS` 次进冷却。

        Returns: 是否已经进了冷却。
        """
        key = self._key(account)
        cd = self._state["cooldown"].setdefault(key, {"fails": 0, "until": 0, "why": ""})
        cd["fails"] = int(cd.get("fails", 0)) + 1
        cd["why"] = (reason or "")[:120]
        cooling = False
        if cd["fails"] >= MAX_FAILS:
            cd["until"] = time.time() + COOLDOWN_SECONDS
            cooling = True
            if log:
                log(f"   ⏸ {account.name} 连续失败 {cd['fails']} 次，"
                    f"冷却 {COOLDOWN_SECONDS // 60} 分钟（{cd['why']}）")
        self._save()
        return cooling

    # ---------- 通用落盘位 ----------

    def get_marker(self, key: str, default: Any = None) -> Any:
        """读一个持久化标量（跨进程有效）。

        给 `MultiSource` 存「组合游标」用。⚠️ 上层**不能**自己另写一份状态文件：
        本对象的 `_save()` 写的是**整份** state，两份文件互相覆盖会把游标擦掉。
        """
        return self._state.get(key, default)

    def set_marker(self, key: str, value: Any) -> None:
        """写一个持久化标量（跨进程有效）。"""
        self._state[key] = value
        self._save()

    def status(self) -> list[dict[str, Any]]:
        """给 CLI / 日报看的状态（**不含凭据**）。"""
        out: list[dict[str, Any]] = []
        for acc in self.registry.all_accounts():
            key = self._key(acc)
            cd = self._state["cooldown"].get(key, {})
            left = int(max(self._cool_until(key) - time.time(), 0))
            out.append({
                "platform": acc.platform, "label": acc.label,
                "cookie": _mask(acc.cookie),
                "enabled": acc.enabled,
                "fails": int(cd.get("fails", 0) or 0),
                "cooling": left > 0, "cooldown_left": left,
                "why": cd.get("why", ""),
            })
        return out
