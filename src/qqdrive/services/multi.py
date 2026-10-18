"""多网盘 × 多账号聚合取材。

## 为什么单独抽一层

需求方口径（2026-10-13）：「先发网盘里已有的资料，**开夸克百度迅雷多账号循环**」。

三个盘**都满了**（夸克 86/86 TB、迅雷 29.7/30.1 TB、百度 505/505 GB，均实测），
所以「多账号」在这里的真实价值有三层：

1. **存量叠加** —— 每个号的盘里都躺着一批资源，N 个号 = N 份存量；
2. **写配额分摊** —— 建分享是**写操作**，密集建必然撞限流；分摊到 N 个号上，
   单号的写频率降到 1/N；
3. **新号有空间** —— 一旦给了没装满的号，`quark`（转存型）那条路就能重新打开，
   采集来的 2165 条链才用得上。

## 轮换策略

**网盘间轮转 × 网盘内账号轮转**，两层都是轮转而不是"先用光一个"：
先用光一个号的后果是那一天里同一个号被反复写、其余号闲着 —— 正是单账号的问题。

⚠️ 一个号取不到或报错时**换下一个号**，而不是放弃整批；
但**连续失败要告诉账号池**（它负责冷却），否则坏号会一直占着轮换位。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Callable

from qqdrive.services.dedupe import dedupe_key
from qqdrive.services.source import SOURCES, Resource, Source, SourceError, make_source

LogFn = Callable[[str], None]


@dataclass(slots=True)
class Combo:
    """一个「网盘 + 账号」的组合。"""

    pan: str
    label: str = ""
    cookie: str = ""

    @property
    def name(self) -> str:
        return f"{self.pan}/{self.label}" if self.label else self.pan


@dataclass(slots=True)
class MultiSource(Source):
    """跨网盘 × 跨账号聚合的素材源。

    对外就是一个普通的 `Source`（`pool(need)` → `list[Resource]`），
    所以 `rollout` / `daily` **不用改**就能用上多账号。
    """

    pan = "multi"

    cfg: Any = None
    store_path: str = ""
    combos: list[Combo] = field(default_factory=list)
    rotator: Any = None            # AccountRotator（可选：没有就不做冷却）
    allow_adult: bool = False
    own_dir: str = ""
    own_exclude: tuple[str, ...] = ()
    cursor: int = 0

    def pool(self, need: int, *, log: LogFn | None = None,
             skip_keys: set[str] | None = None,
             skip_dedupe: set[str] | None = None) -> list[Resource]:
        log = log or (lambda _m: None)
        if not self.combos:
            raise SourceError("多账号源没有可用组合（检查 config/accounts.json）")

        out: list[Resource] = []
        seen_names: set[str] = set()
        tally: dict[str, int] = {}
        n = len(self.combos)
        # ⚠️ 每个号先取一小份，不够再转下一圈 —— 而不是"第一个号取满 need"。
        #    后者会让同一天里反复写同一个号（撞限流），其余号闲着。
        # ⚠️ 但 per_round **必须按组合数摊**，不能拍一个常数：
        #    need=5 / 3 个盘 时若固定取 3，第一圈就被前两个盘吃满（3 + 2），
        #    **第三个盘在这轮里一次都轮不到** —— 需求方要的是"百度里的、
        #    迅雷里的也都发出去"，那样等于第三个盘没开。上限 5 仍然保留，
        #    避免账号多时需要量很大时又退化成"一个号取满"。
        # ★ 2026-10-18：上限 3 → 5。3 的时候一轮只能凑 **9 条**（3 盘 × 3），
        #   而每轮目标是 10 个 ⇒ 第 10 个目标永远没有素材、替补也补不上
        #   （盯 15:00 那轮看到的：备选池 9 条 / 目标 10 个）。need=15 时
        #   5×3=15 正好铺满，且第一圈就够、不用空转第二圈。
        per_round = max(1, min(5, math.ceil(need / max(n, 1))))
        rounds = 0
        max_rounds = n * 3
        # ⚠️ 游标必须跨进程恢复：计划任务每轮新起一个进程，游标只在内存的话
        #    每轮都从第一个组合开始 —— 排在后面的盘永远少拿一份。
        self.cursor = self._load_cursor()

        while len(out) < need and rounds < max_rounds:
            rounds += 1
            got_any = False
            for combo in self._order():
                if len(out) >= need:
                    break
                try:
                    src = make_source(combo.pan, self.cfg, self.store_path,
                                      allow_adult=self.allow_adult,
                                      own_dir=self.own_dir,
                                      own_exclude=self.own_exclude,
                                      cookie=combo.cookie)
                except SourceError as exc:
                    self._fail(combo, str(exc), log)
                    continue
                try:
                    got = src.pool(min(per_round, need - len(out)), log=log,
                                   skip_keys=skip_keys, skip_dedupe=skip_dedupe)
                except SourceError as exc:
                    # SourceError = 这个号/这条链**不可用**（未配凭据 / 登录态失效）
                    self._fail(combo, str(exc), log)
                    continue
                except Exception as exc:  # noqa: BLE001
                    self._fail(combo, f"{type(exc).__name__}: {exc}", log)
                    continue
                if got:
                    got_any = True
                    if self.rotator is not None:
                        self.rotator.mark_ok(_acc(combo))
                    for r in got:
                        # ⚠️ 跨盘去重也走 `dedupe_key`：同一个资源可能在两个盘里
                        #    都有一份，而且名字的前缀不一样（`61.宝可梦…` / `B 宝可梦…`）。
                        k = dedupe_key(r.name) or r.name
                        if k in seen_names:
                            continue
                        seen_names.add(k)
                        out.append(r)
                        tally[combo.name] = tally.get(combo.name, 0) + 1
                else:
                    log(f"   · {combo.name} 本圈没有可发素材")
            # 转完一圈就把起点往前挪一格（并落盘），保证下一圈/下一轮换人打头
            self.cursor = (self.cursor + 1) % max(n, 1)
            if not got_any:
                log("   ⚠️ 所有账号这一圈都没取到素材，停止")
                break
        self._save_cursor(self.cursor)
        if tally:
            log("   取材分布：" + " / ".join(f"{k} {v}" for k, v in tally.items()))
        return out[:need]

    # ---------- 轮换 ----------

    def _order(self) -> list[Combo]:
        """从游标位置开始轮转（游标在**组合**这一层）。"""
        n = len(self.combos)
        start = self.cursor % max(n, 1)
        ordered = self.combos[start:] + self.combos[:start]
        return ordered

    def _load_cursor(self) -> int:
        """跨进程恢复游标。

        ⚠️ 存在账号池那份 state 里（`multi_cursor`），**不能**另开一个文件：
        `AccountRotator._save()` 写的是整份 state，两份文件会互相擦掉。
        """
        if self.rotator is None or not hasattr(self.rotator, "get_marker"):
            return self.cursor
        try:
            return int(self.rotator.get_marker("multi_cursor", self.cursor) or 0)
        except (TypeError, ValueError):
            return self.cursor

    def _save_cursor(self, value: int) -> None:
        if self.rotator is None or not hasattr(self.rotator, "set_marker"):
            self.cursor = value
            return
        try:
            self.rotator.set_marker("multi_cursor", int(value))
        except Exception:  # noqa: BLE001
            # 游标存不下不影响本轮取材，别因此把整轮搞挂
            self.cursor = value

    def _fail(self, combo: Combo, reason: str, log: LogFn) -> None:
        log(f"   ⚠️ {combo.name} 取材失败：{reason[:60]}")
        if self.rotator is not None:
            self.rotator.mark_fail(_acc(combo), reason, log=log)


def _acc(combo: Combo) -> Any:
    """把 Combo 包装成账号池认识的形状（只为冷却记账）。"""
    from qqdrive.services.accounts import Account
    plat = combo.pan.split("-")[0]
    return Account(platform=plat, label=combo.label or combo.pan, cookie=combo.cookie)


def build_combos(pans: list[str], registry: Any, *,
                 cfg: Any = None) -> list[Combo]:
    """把「网盘列表 × 账号池」摊平成组合列表。

    | pan | 是否要账号 |
    | --- | --- |
    | `quark-own` / `baidu-own` | 是（每个号一份 cookie） |
    | `xunlei` | 是（JSON 凭据；**没有**就退回 redian 自己的那一份） |
    | `quark` | 是（转存型，要空间） |

    ⚠️ 某个网盘**一个号都没配**时，仍然要留一个"无凭据"的组合 ——
    让它在取材时报出"未配置 cookie"，而不是**静默消失**（那样日志上只剩"取不到素材"，
    看不出是该配账号还是真没素材）。
    """
    combos: list[Combo] = []
    for pan in pans:
        key = (pan or "").strip().lower()
        if key not in SOURCES and key != "multi":
            continue
        plat = key.split("-")[0]
        accs = registry.accounts(plat) if registry is not None else []
        if not accs:
            combos.append(Combo(pan=key, label="", cookie=""))
            continue
        for a in accs:
            cookie = a.cookie
            if not cookie and a.extra:
                # 迅雷这类凭据不是 cookie：把三件套塞成 JSON 交给 Source 解析
                import json
                cookie = json.dumps(a.extra, ensure_ascii=False)
            combos.append(Combo(pan=key, label=a.label, cookie=cookie))
    return combos
