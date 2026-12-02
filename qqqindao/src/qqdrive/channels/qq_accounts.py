"""QQ 发帖账号池：多号轮换 + 撞限流立即换号。

## 为什么需要它

2026-10-14 实测：**写限流是账号维度的**，不是频道维度，也不是速率维度。

证据：探测连续两次挑**今天一条都没发过**的目标频道（已排除自家
`PUBLISH_DAILY_LIMIT` 干扰），间隔 31 分钟，两次都是同一个
`操作过于频繁`。换频道没用 ⇒ 额度挂在**账号**上。

既有结论一并记下（它们决定了这里的写法）：

* **不是时段问题** —— 白天 17:56 发**自家频道** 30s 间隔连发 5 条**零限流**，
  而同一时段发外部频道撞满 6 次。变量是**频道归属**（频道主 vs 普通成员），
  不是"白天/凌晨" ⇒ 「把轮次挪到夜间」是错的方向。
* **撞击会延长恢复** —— 10-13 那天 17:00 撞 17 次后当天停手，静默 4 小时，
  21:00 又成 20 条；10-14 改成 12 轮/天、每 2 小时撞一次，**全天再没恢复**
  （48/39/44 → 20 条/天）。所以**退避等待是下策，换号才是上策**。

## 与网盘账号池的关系

模式照抄 `services/accounts.py`（轮换 + 冷却 + 落盘），但**两处故意不同**：

1. **撞限流立即冷却**（`MAX_FAILS = 1`），不是"连续 3 次才冷却"。
   网盘那边失败可能是网络抖动；这边 `操作过于频繁` 是平台**明确**的额度信号，
   继续拿同一个号试只会把恢复时间推得更远。
2. **只有一个号时绝不冷却**。冷却是为了"换一个更好的"，没得换的时候
   冷却只会把这个号也压住 —— 单号场景必须**完全保持原行为**。

## 落盘是必须的

计划任务每轮**新起一个进程**。轮换位置与冷却只在内存里的话，
每轮都从第一个号开始 ⇒ 1 号被反复用、其余号永远轮不到，多号等于没开。
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from qqdrive.channels.token import TokenProvider

#: 账号凭据文件（**严禁提交**，已 gitignore）
DEFAULT_QQ_ACCOUNTS_FILE = "config/qq_accounts.json"

#: 轮换位置与冷却状态（进程间共享）
DEFAULT_QQ_STATE_FILE = "config/qq_accounts.state.json"

#: 撞几次限流就冷却。**这里故意是 1** —— 理由见模块文档。
MAX_FAILS = 1

#: 冷却时长（秒）。参考 10-13 的实测：静默 4 小时后恢复，
#: 这里给 30 分钟是"先让别的号顶上，半小时后再来看看它"。
COOLDOWN_SECONDS = 1800

#: 账号被**冻结**（`账号被冻结，无法发帖`）时的冷却时长。
#:
#: ⚠️ 比限流长得多：限流是"这个号这一会儿额度用完了"，几分钟就好；
#: 冻结是平台对这个号的处置，实测要**小时级**才松。给 3 小时，宁可少用一个号，
#: 也别每轮都把它拎出来撞一次 —— 每次白撞都要吃掉一条素材（2026-10-20 踩）。
FROZEN_COOLDOWN_SECONDS = 3 * 3600

#: 同一个号在**多少个不同版块**里被封，就判定"这不是版块的问题、是这个号的问题"。
#:
#: 取 5 是个保守值：正常情况下一个号偶尔在一两个版块被版主封（号×版块）是常态，
#: 到 5 个不同版块还能说是巧合就太勉强了。2026-10-25 实测三号是 **16 个** ——
#: 早就该被摘掉，而当时的代码只认「冻结」，于是它天天被轮换出来撞墙。
BOARD_BANS_TO_COOL = 5

#: 触发上面那条时的冷却时长。给 6 小时：等到它自己恢复的概率很低，
#: 主要是让它在**当天的轮次里别再被挑出来**，别再给平台送"屡教不改"的证据。
BOARD_BAN_COOLDOWN_SECONDS = 6 * 3600


class QQAccountsError(RuntimeError):
    """QQ 账号池不可用（文件坏了 / 一个可用账号都没有）。"""


def _mask(secret: str) -> str:
    """脱敏：只留头尾各 4 字符。凭证明文一个字都不该进日志。"""
    s = secret or ""
    if not s:
        return "<空>"
    if len(s) <= 12:
        return f"<{len(s)}字符>"
    return f"{s[:4]}…{s[-4:]} ({len(s)}字符)"


def _read_token_file(path: str | Path) -> str:
    """读 `KEY=VALUE` 格式的 token 文件（与 `FileTokenProvider` 同格式）。

    认 `TOKEN` / `ACCESS_TOKEN` / `QQDRIVE_TOKEN` 三个键，跟既有实现保持一致，
    免得换个账号就得改文件格式。
    """
    p = Path(path).expanduser()
    if not p.exists():
        return ""
    keys = ("TOKEN", "ACCESS_TOKEN", "QQDRIVE_TOKEN")
    try:
        for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            if k.strip().upper() in keys:
                return v.strip().strip('"').strip("'")
    except OSError:
        return ""
    return ""


@dataclass(slots=True)
class QQAccount:
    """一个发帖 QQ 号。

    凭据两种给法，二选一：
    * `token_file` —— 指向 `TOKEN=xxx` 文件（**推荐**，凭证明文不进仓库）
    * `token`      —— 直接写 token（仅测试/临时用）
    """

    label: str
    token_file: str = ""
    token: str = ""
    enabled: bool = True

    @property
    def name(self) -> str:
        return self.label or "未命名"

    def secret(self) -> str:
        """取明文 token（**只在要发出去时用，切勿打印**）。"""
        return self.token or _read_token_file(self.token_file)

    def __repr__(self) -> str:  # 凭据脱敏
        src = f"file={self.token_file!r}" if self.token_file else _mask(self.token)
        return f"QQAccount(label={self.label!r}, {src}, enabled={self.enabled})"

    __str__ = __repr__


def _account_usable(acc: QQAccount) -> bool:
    """这个号**现在**拿得到 token 吗？

    ⚠️ 2026-10-16 补：原来只判 `token_file` 字段非空，**不判文件在不在**。
    于是"配了二号、但 token2 还没导出"时池子里有 2 个号、轮换照转，
    落到二号那一刻 `RotatingTokenProvider.get()` 抛 AuthError ——
    `rotate()` 每次发帖前都推进 ⇒ **每隔一次发帖就失败一次**，
    比单号模式差得多。正是本项目刚学过的「留空 = 静默瘫痪」：
    配置字段看着配了，实际是个幽灵号。
    """
    if acc.token:
        return True
    if not acc.token_file:
        return False
    return bool(_read_token_file(acc.token_file))


def scan_qq_accounts(path: str | Path = DEFAULT_QQ_ACCOUNTS_FILE
                     ) -> tuple[list[QQAccount], list[QQAccount]]:
    """读账号文件，返回 `(可用号, 幽灵号)`。

    与 `QQAccountPool.load()` 同一套解析，但不做"不足 2 个就返回 None"的裁剪 ——
    **就是为了诊断**：CLI 要能回答"我配了两个号，为什么说未启用"，
    答案常常是"二号的 token 文件还没导出"（静默跳过的话没人知道）。
    """
    p = Path(path)
    if not p.exists():
        return [], []
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (ValueError, OSError) as exc:
        # ⚠️ 凭据文件坏了要**喊出来**，不能静默当"没配" ——
        # 那会让投放一条都发不出，而日志上只看到"没有可用账号"。
        raise QQAccountsError(f"QQ 账号文件解析失败 {p}: {exc}") from exc
    items = raw.get("accounts") if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        raise QQAccountsError(f"QQ 账号文件应含 accounts 数组：{p}")

    usable: list[QQAccount] = []
    phantom: list[QQAccount] = []
    for it in items:
        if not isinstance(it, dict):
            continue
        acc = QQAccount(
            label=str(it.get("label") or "").strip(),
            token_file=str(it.get("token_file") or "").strip(),
            token=str(it.get("token") or "").strip(),
            enabled=bool(it.get("enabled", True)),
        )
        if not acc.enabled:
            continue
        (usable if _account_usable(acc) else phantom).append(acc)
    return usable, phantom


@dataclass(slots=True)
class QQAccountPool:
    """QQ 号轮转 + 冷却，**位置与冷却都落盘**。

    对外只暴露三个动作，对应投放的三个时机：

    | 时机 | 调用 | 行为 |
    | --- | --- | --- |
    | 发帖前 | `rotate()` | 推进到下一个可用号 |
    | 撞限流 | `mark_limited()` | 当前号进冷却，立刻切下一个 |
    | 发成功 | `mark_ok()` | 清零失败计数、解除冷却 |
    """

    accounts: list[QQAccount]
    state_path: Path
    #: 配了但**现在拿不到 token** 的号（token_file 不存在/读不出内容）。
    #: 它们不参与轮换，但要在 CLI 里报出来 —— 静默跳过就等于
    #: "以为开了多号，其实一直是单号"（本项目反复踩过的静默瘫痪）。
    phantoms: list[QQAccount] = field(default_factory=list)
    _state: dict[str, Any] = field(default_factory=dict)
    _index: int = 0

    # ---------- 构造 ----------

    @classmethod
    def load(cls, path: str | Path = DEFAULT_QQ_ACCOUNTS_FILE,
             state_path: str | Path = DEFAULT_QQ_STATE_FILE) -> QQAccountPool | None:
        """读账号文件。**没配或只有一个号时返回 None** —— 上层据此保持原行为。

        ⚠️ 返回 None 是**刻意的**：单号场景下这套轮换/冷却逻辑全部不介入，
        行为与加这个功能之前**逐字一致**，老部署不会因为升级就变了样。

        ⚠️ 2026-10-16：`token_file` 指向不存在文件的号算**幽灵号**，不计入
        可用数（见 `_account_usable`）。想诊断"为什么没启用"用 `scan_qq_accounts`。
        """
        usable, phantom = scan_qq_accounts(path)
        if len(usable) < 2:
            # 只有一个号（或一个都没有）⇒ 不启用轮换
            return None

        sp = Path(state_path)
        state: dict[str, Any] = {}
        if sp.exists():
            try:
                state = json.loads(sp.read_text(encoding="utf-8"))
            except (ValueError, OSError):
                state = {}          # 状态坏了不致命，从零轮转即可
        if not isinstance(state, dict):
            state = {}
        state.setdefault("cooldown", {})
        return cls(accounts=usable, state_path=sp, phantoms=phantom,
                   _state=state, _index=int(state.get("cursor", 0) or 0))

    def _save(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self._state["cursor"] = self._index
        self.state_path.write_text(
            json.dumps(self._state, ensure_ascii=False, indent=2), encoding="utf-8")

    # ---------- 查询 ----------

    def __len__(self) -> int:
        return len(self.accounts)

    def _cool_map(self) -> dict[str, Any]:
        """冷却表（**缺了就地补上**）。

        ⚠️ 不能直接写 `self._state["cooldown"]`：`load()` 会给它 setdefault，
        但手工构造的池子、或者被人手改坏的 state 文件里没有这个键 ——
        那地方一旦 KeyError，整个投放会崩在"读冷却时间"这种无关紧要的步骤上。
        """
        cd = self._state.get("cooldown")
        if not isinstance(cd, dict):
            cd = {}
            self._state["cooldown"] = cd
        return cd

    def _cool_until(self, label: str) -> float:
        return float(self._cool_map().get(label, {}).get("until", 0) or 0)

    def is_cooling(self, acc: QQAccount) -> bool:
        return self._cool_until(acc.label) > time.time()

    def available(self) -> list[QQAccount]:
        """当前不在冷却中的号。"""
        return [a for a in self.accounts if not self.is_cooling(a)]

    def current(self) -> QQAccount:
        """当前号。**全在冷却时返回最早恢复的那个** —— 宁可撞也别停着。

        ⚠️ 不能返回 None：上层拿不到号就会整个放弃投放，
        而"等一会儿可能就好了"，停着是明确更差的选择。
        """
        pool = self.available()
        if pool:
            return pool[self._index % len(pool)]
        return min(self.accounts, key=lambda a: self._cool_until(a.label))

    # ---------- 三个动作 ----------

    def rotate(self) -> QQAccount:
        """推进到下一个可用号（发帖前调用）。"""
        pool = self.available()
        if pool:
            self._index = (self._index + 1) % len(pool)
        self._save()
        return self.current()

    def mark_limited(self, reason: str = "", *, log: Any = None) -> None:
        """当前号撞限流 —— 进冷却。

        ⚠️ **这里不 rotate**：切换由发帖前的 `rotate()` 负责。两处都切会**跳过号**
        （实测抓到：撞一次之后轮换位置推进了两格，中间那个号被白白跳过一轮）。
        职责分开之后，`rotate()` 自然会从"不在冷却中"的号里挑 ——
        冷却的号自动被跳过，不需要这里多此一举。
        """
        acc = self.current()
        cd = self._cool_map().setdefault(
            acc.label, {"fails": 0, "until": 0, "why": ""})
        cd["fails"] = int(cd.get("fails", 0)) + 1
        cd["why"] = (reason or "")[:120]
        if cd["fails"] >= MAX_FAILS:
            cd["until"] = time.time() + COOLDOWN_SECONDS
            if log:
                left = len(self.available())
                log(f"   🔁 {acc.name} 撞限流，冷却 "
                    f"{COOLDOWN_SECONDS // 60} 分钟；还有 {left} 个号可用")
        self._save()

    def mark_frozen(self, reason: str = "", *, log: Any = None,
                    seconds: int = FROZEN_COOLDOWN_SECONDS) -> None:
        """当前号被**平台冻结** —— 立刻进冷却，不等失败计数。

        ⚠️ 与 `mark_limited` 的区别：限流是"这一会儿额度用完了"，30 分钟就好；
        冻结是平台对这个号的处置，要小时级。而且**不需要**攒够 `MAX_FAILS`
        —— 冻就是冻，再撞一次只是白烧一条素材。

        ⚠️ 单号场景不冷却（`__len__ == 1`）：没得换的时候压住它等于**完全停发**，
        比"偶尔撞一次冻结"更差。这是本类贯穿始终的纪律，见模块文档第 2 条。
        """
        if len(self.accounts) < 2:
            return
        acc = self.current()
        cd = self._cool_map().setdefault(
            acc.label, {"fails": 0, "until": 0, "why": ""})
        cd["fails"] = int(cd.get("fails", 0)) + 1
        cd["why"] = (reason or "")[:120]
        cd["until"] = time.time() + seconds
        if log:
            left = len(self.available())
            log(f"   🧊 {acc.name} 被冻结，冷却 {seconds // 3600} 小时；"
                f"还有 {left} 个号可用")
        self._save()

    def mark_board_banned(self, guild_id: str, reason: str = "", *,
                          log: Any = None,
                          threshold: int = BOARD_BANS_TO_COOL,
                          seconds: int = BOARD_BAN_COOLDOWN_SECONDS) -> bool:
        """当前号在**某个版块**里被封 —— 累计到阈值就把这个号冷却掉。

        为什么要累计"**不同版块**"：单次「账号被封禁」是 **号 × 版块** 的事
        （那个版块的管理不许它发），换号就行、不该动这个号本身。
        但同一个号在**很多个不同的版块**里都被封，性质就变了 —— 那就不是
        版块的问题，是这个号被大面积处置了。

        2026-10-25 的实况：三号在 **16 个不同频道**全报封禁（其中 8 个是从没发过
        的新频道），而代码只认「冻结」才冷却 ⇒ 三号天天被轮换出来、每轮撞 20 次，
        累计 1000+ 次。规则里"屡教不改"是加重条款，越撞越死。

        Returns:
            True = 这次触发了冷却。
        """
        if len(self.accounts) < 2:
            return False
        acc = self.current()
        gid = (guild_id or "").strip()
        if not gid:
            return False
        book = self._state.setdefault("board_ban", {})
        rec = book.setdefault(acc.label, {"guilds": [], "why": ""})
        guilds = rec.get("guilds") or []
        if gid not in guilds:
            guilds.append(gid)
        rec["guilds"] = guilds
        rec["why"] = (reason or "")[:120]
        self._save()
        if len(guilds) < threshold:
            return False
        cd = self._cool_map().setdefault(
            acc.label, {"fails": 0, "until": 0, "why": ""})
        cd["until"] = time.time() + seconds
        cd["why"] = f"在 {len(guilds)} 个不同版块被封：{rec['why']}"[:120]
        if log:
            left = len(self.available())
            log(f"   🚫 {acc.name} 已在 {len(guilds)} 个不同版块被封 "
                f"⇒ 判定为号的问题，冷却 {seconds // 3600} 小时；还有 {left} 个号可用")
        self._save()
        return True

    def clear_board_bans(self) -> None:
        """清空版块封禁台账（号恢复后调，否则它会一直被旧账压着）。"""
        self._state.pop("board_ban", None)
        self._save()

    def mark_ok(self) -> None:
        """发成功一次 → 清零失败计数、解除冷却。

        ⚠️ 必须真的解除：冷却期内被证明是好的号，继续压着就是白白浪费一个号。
        """
        acc = self.current()
        if acc.label in self._cool_map():
            self._cool_map().pop(acc.label, None)
        self._save()

    # ---------- 展示 ----------

    def status(self) -> list[dict[str, Any]]:
        """给 CLI / 日报看的状态（**不含凭证明文**）。"""
        out = []
        for acc in self.accounts:
            cd = self._cool_map().get(acc.label, {})
            left = int(max(self._cool_until(acc.label) - time.time(), 0))
            out.append({
                "label": acc.label,
                "token": _mask(acc.token or _read_token_file(acc.token_file)),
                "fails": int(cd.get("fails", 0) or 0),
                "cooling": left > 0,
                "cooldown_left": left,
                "why": cd.get("why", ""),
            })
        return out


class RotatingTokenProvider(TokenProvider):
    """按账号池轮换取 token 的 `TokenProvider`。

    ⚠️ `get()` **只返回当前号，不推进轮换**。轮换由投放层显式触发（发帖前
    `rotate()`）。否则读操作（采集/巡检）每次 `call()` 都会顺手换一个号，
    发帖时到底用的哪个号就不可控了。
    """

    def __init__(self, pool: QQAccountPool) -> None:
        self._pool = pool

    @property
    def pool(self) -> QQAccountPool:
        return self._pool

    async def get(self) -> str:
        from qqdrive.core.errors import AuthError
        tok = self._pool.current().secret()
        if not tok:
            raise AuthError(f"QQ 账号 {self._pool.current().name} 未取到 token"
                            f"（检查 token_file 是否存在）")
        return tok

    async def invalidate(self) -> None:
        """当前 token 失效 → 当作撞了一次处理，换号重试。"""
        self._pool.mark_limited("token 失效")
