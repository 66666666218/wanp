# -*- coding: utf-8 -*-
"""一次性工具:从 `D:\\code\\redian` 逐字抽取可复用模块到 `vendor/`,并做 import 去耦。

★ 为什么用脚本而不是手抄:手抄会引入笔误,而笔误在"上游本来是对的"的代码里
  极难发现。脚本保证**除 import 行外逐字一致**,将来跟上游 diff 时
  差异只出现在我们主动改的那几行。

用法(项目根):
    python tools/_extract_vendor.py             # 抽取;有东西没落地就返回非 0
    python tools/_extract_vendor.py --verify    # 只查本地新增还在不在(不读 SRC、不写文件)
    python tools/_extract_vendor.py --allow-miss  # 确认上游已合并某条规则后才用
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

SRC = Path(r"D:\code\redian\app\services")
DST = Path(__file__).resolve().parent.parent / "vendor"

#: 取不到上游原文时代的占位串(2026-11-20)。
#: ★ 上游目录 `D:\code\redian\...` 已经不在这台机器上,而 `JOBS` 是**模块级**
#:   构造的 —— `_between()` 一抛 `FileNotFoundError`,`import` 就整体失败,
#:   连带 `tools/doctor.py` 的「vendor 本地新增」那一项永远报"查不了"。
#:   占位串必须**结构上不可能出现**在任何真实源码里,这样替换时必然不命中
#:   (静默降级),而不是拿空串去 `str.replace` —— 空串会把新代码插到每个位置。
_SRC_MISSING = "\x00__VENDOR_SRC_MISSING__\x00"

# ★ 追加补丁(2026-10-25):模块级帮手这类"整段新增"不嵌进替换规则 —— 规则串里
#   再写三连引号的 docstring 是转义地狱(实测把本文件的字符串边界搞坏)。补丁代码
#   放 tools/vendor_patches/*.py(**合法 Python**,可单独 pyflakes),规则跑完
#   后原样追加到目标 vendor 文件尾部。
APPENDS: dict[str, Path] = {
    "baidupan_transfer.py":
        Path(__file__).parent / "vendor_patches" / "baidupan_local.py",
}

# ★ 哨兵(2026-10-26 夜审):抽取的**守门人**。
#   为什么必须有:JOBS 的规则串与 APPENDS 的补丁都是"本地新增、上游没有"的东西,
#   而 2026-10-25 的教训是一次重抽把它们**静默**洗掉 —— 脚本照样打印 `[ok]`,
#   vendor 的采集当场 TypeError(代理没透传)、转存报"分享内无文件"(兜底没了),
#   全靠冒烟偶然撞上才发现。所以抽完必须回头问一句"该在的还在吗",而且要**能单独
#   跑**(`--verify`,不读 SRC、不写盘)—— 补丁写进 APPENDS 只是把代码搬了地方,
#   真正的护栏是这条"事后核对"。
#   键 = 目标文件名;值 = 必须出现的原文片段。取**最短特征串**,不抄整行:
#   上游改个行尾/缩进不该判红,功能真没了才该判红。
SENTINELS: dict[str, list[str]] = {
    "quark_transfer.py": [
        "from ._compat import get_logger",
    ],
    "baidupan_transfer.py": [
        "from ._compat import get_logger",
        "files = self._share_list_root(shareid, uk, bdstoken)",  # 顶层兜底(规则串)
        # 下面五个全在 APPENDS 补丁里;丢了 = 转存/容量/目录重建整组哑掉
        "def quota_info(",          # 配额门(挑号要读)
        "def walk_share(",          # 目录重建
        "def list_share_files(",    # 文件列表门面
        "def _is_dir_flag(",        # 目录判据
        "def _share_list_error(",   # 分享错误归一(死链措辞)
    ],
    "tieba_metrics.py": [
        "from ._compat import aiotieba_session, get_logger",
        'proxy_url: str = ""',
        # ★ 哨兵要跟着"收口"走(2026-11-20):贴吧的代理/UA/TLS 三件事现在
        #   统一由 `_compat.aiotieba_session` 一处收口,不再自己 new
        #   `aiotieba.Client(proxy=...)`。哨兵停在旧写法上会报"补丁丢了",
        #   而实际是**改了更好的写法** —— 假红和假绿一样烧人力。
        "aiotieba_session(proxy_url=proxy_url)",
    ],
    "tieba_search.py": [
        "from ._compat import get_logger",
        "from ._compat import to_dt",
        "SNIPPET_MAX = 1200",       # 正文截断放开,提取码落在 255 之后
        "[:SNIPPET_MAX]",
        'proxy_url: str = ""',
        "aiotieba_session(proxy_url=proxy_url)",
    ],
    "xunlei_transfer.py": [
        "def wire(",                 # 宿主挂钩(凭据读写/续期全靠它)
        "_cred_load = None",
        "_cred_save = None",
        "raw = _cred_load(cookie_key) if _cred_load else None",
        "if _cred_save:",           # 轮换的 refresh_token 写回口
    ],
}


def _append_patch(text: str, extra: Path | None,
                  out_name: str) -> tuple[str, str | None]:
    """把 APPENDS 补丁追加进已替换的正文。返回 `(新正文, 错误说明|None)`。

    ★ 补丁文件不在时返回错误而**不是**原样放行 —— 10-25 的事故正是这里的
      "静默跳过":脚本照样打印 `[ok]`,vendor 却少了一整组函数(配额门/
      目录重建/文件门面),直到线上转存报错才暴露。
    ★ 补丁文件为了能单独 pyflakes 会写 `from .<目标> import ...`;追加回目标
      文件本身时这些是**自引用**,必须剥掉(否则 pyflakes 报 redefinition)。
      只剥**模块顶层**的(列 0):函数体内的相对导入照留,运行时 sys.modules
      里已有本模块,合法且 pyflakes 不报。
    """
    if extra is None:
        return text, None
    if not extra.exists():
        return text, f"{out_name}: 补丁文件缺失 {extra.name}"
    extra_text = "\n".join(
        ln for ln in extra.read_text(encoding="utf-8").splitlines()
        if not re.match(r"from\s+\.", ln) and not re.match(r"import\s+\.", ln))
    return text.rstrip() + "\n\n\n" + extra_text.strip() + "\n", None


def _missing_sentinels(path: Path, name: str) -> list[str]:
    """查单个文件缺哪些哨兵(空列表 = 全在)。"""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:              # 文件不在 / 读不了,同样算"缺"
        return [f"{name}: 读不出({exc.__class__.__name__})"]
    return [f"{name}: 丢了 {n}" for n in SENTINELS.get(name, ()) if n not in text]


def verify(root: Path | None = None) -> list[str]:
    """逐个查 vendor 文件的本地新增,返回缺失清单(空 = 全在)。

    `root` 可换成临时目录 —— 冒烟靠它验"缺失真会被抓到",不去碰真 vendor。
    """
    base = DST if root is None else Path(root)
    out: list[str] = []
    for name in SENTINELS:
        out.extend(_missing_sentinels(base / name, name))
    return out


def _between(rel: str, start: str, end: str) -> str:
    """从源文件取 `[start, end)` 的原文 —— 给"整函数体替换"规则用。

    ★ 为什么要这个帮手:整函数替换的"原串"有几百行,手抄进本文件必然抄错。
      从源文件**现场取原文**,规则里只写首尾锚点 —— 上游改了函数体,
      规则自动跟着新原文走(未命中会 warn,不会静默错位)。

    ★ 取不到时返回 `_SRC_MISSING` 而**不抛**(2026-11-20):本函数在 `JOBS`
      模块级构造时就被调用,一抛 `FileNotFoundError` 整个模块 import 失败,
      `tools/doctor.py` 的 vendor 自查项就永远"查不了",而它本该是重抽之后
      唯一会看的地方 —— 一个只报"查不了"的守门人等于没有守门人。
      降级后:规则不命中 + 打一条明确的 warn,重抽时人能看到"这三条没生效"。
    """
    path = SRC / rel
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        print(f"[warn] 取不到上游原文 {path}({exc.__class__.__name__})"
              f" —— 「{start[:40]}…」这条替换规则本轮跳过")
        return _SRC_MISSING
    try:
        i = text.index(start)
        j = text.index(end, i)
    except ValueError:
        print(f"[warn] 上游锚点未命中({rel}):{start[:40]}… —— 该规则本轮跳过")
        return _SRC_MISSING
    return text[i:j]


# (源相对路径, 目标文件名, [ (原串, 新串), ... ])
JOBS: list[tuple[str, str, list[tuple[str, str]]]] = [
    (
        "quark_transfer.py",
        "quark_transfer.py",
        [("from app.utils import get_logger", "from ._compat import get_logger")],
    ),
    (
        "baidupan_transfer.py",
        "baidupan_transfer.py",
        [
            # ⚠️ 上游这个文件用的是**运行时导入** `__import__("app.utils", ...)`,
            #    不是 `from ... import` —— 只写静态规则会漏掉它(2026-10-14 踩到)。
            #    而且它**用了 logger 却没在顶部 import**,直接搬会 NameError。
            ('logger = __import__("app.utils", fromlist=["get_logger"]).get_logger(__name__)',
             "from ._compat import get_logger\n\nlogger = get_logger(__name__)"),
            # ★ 本仓新增(2026-10-19):转存前的**顶层兜底** —— `_share_meta` 的
            #   file_list 可能截断成空;`_share_list_root` 走 API 没有截断问题。
            #   不兜底的话,一条完好的链会报"分享内无文件" => 下游记失败 => 白丢资源。
            #   (_share_list_root 本体在 tools/vendor_patches/baidupan_local.py 追加。)
            ("""        uk, shareid, bdstoken, files = self._share_meta(surl)
        if not files:
            raise BaiduPanError("分享内无文件")""",
             """        uk, shareid, bdstoken, files = self._share_meta(surl)
        if not files:
            # ★ 兜底(2026-10-19):`file_list` 可能截断成空(见 `_share_meta`)。
            #   转存要的是**顶层** fs_id 列表,`_share_list_root` 正好给的就是它,
            #   而且走 API 不会有正则截断问题。不兜底的话,一条完好的链会报
            #   "分享内无文件" => 下游记失败 => 白丢一条资源。
            files = self._share_list_root(shareid, uk, bdstoken)
        if not files:
            raise BaiduPanError("分享内无文件")"""),
        ],
    ),
    (
        "tieba_metrics.py",
        "tieba_metrics.py",
        [
            # ★ 本项目新增(上游没有):出口代理透传 —— "一号一 IP"的硬要求,
            #   匿名接口同样要走出口池。(2026-10-25 教训:这补丁原本是手打的,
            #   一次重抽把它洗掉 ⇒ 采集当场 TypeError。固化为规则后重抽才安全。)
            ("from app.utils import get_logger",
             "from ._compat import aiotieba_proxy, get_logger"),
            ("from app.utils.asyncrun import run_async", "from ._compat import run_async"),
            ("async def _detail_of(tids: list[int], limit: int) -> dict[str, dict]:",
             "async def _detail_of(tids: list[int], limit: int,\n"
             "                        proxy_url: str = \"\") -> dict[str, dict]:"),
            ("    async with aiotieba.Client() as client:",
             "    async with aiotieba.Client(proxy=aiotieba_proxy(proxy_url)) as client:"),
            ("def fetch_posts_detail(tids: list[str | int], limit: int = DEFAULT_LIMIT) -> dict[str, dict]:",
             "def fetch_posts_detail(tids: list[str | int], limit: int = DEFAULT_LIMIT,\n"
             "                       proxy_url: str = \"\") -> dict[str, dict]:"),
            ("return run_async(_detail_of(nums, limit), timeout=_TIMEOUT + 5)",
             "return run_async(_detail_of(nums, limit, proxy_url), timeout=_TIMEOUT + 5)"),
        ],
    ),
    (
        "tieba_search.py",
        "tieba_search.py",
        [
            ("from app.utils import get_logger", "from ._compat import get_logger"),
            # ★ 出口代理透传(同 tieba_metrics 的说明):签名 + docstring + 三处调用点
            ("from app.utils.asyncrun import run_async",
             "from ._compat import aiotieba_proxy, run_async"),
            # ★ 本仓新增(2026-10-20):正文截断从上游的 255 放开到 SNIPPET_MAX ——
            #   提取码几乎都落在 255 之外,截短了提取码永远取不到。
            ('PLATFORM = "tieba"',
             'PLATFORM = "tieba"\n'
             '\n'
             '#: 采集正文保留长度(vendor 曾截到 255,提取码几乎都落在其后 => 2026-10-20 放开)\n'
             'SNIPPET_MAX = 1200'),
            ('"snippet": " ".join(dict.fromkeys(p for p in (title, excerpt) if p))[:255],',
             '"snippet": " ".join(dict.fromkeys(p for p in (title, excerpt) if p))[:SNIPPET_MAX],'),
            ("from app.services.wechat._text import _extract_pan_urls",
             "from .pan_urls import extract_pan_urls"),
            # 函数改名了(见 pan_urls.py 的说明),调用点一并改
            ("_extract_pan_urls(", "extract_pan_urls("),
            ("from app.services.tieba_metrics import DEFAULT_LIMIT, fetch_posts_detail",
             "from .tieba_metrics import DEFAULT_LIMIT, fetch_posts_detail"),
            # settings 依赖整段摘掉:detail_limit 直接用模块常量,由调用方按需传入
            ("""    if detail_limit <= 0:
        from config.settings import get_settings

        detail_limit = int(getattr(get_settings(), "tieba_detail_limit",
                                   DEFAULT_DETAIL_LIMIT) or DEFAULT_DETAIL_LIMIT)""",
             """    if detail_limit <= 0:
        detail_limit = DEFAULT_DETAIL_LIMIT"""),
            # ★ 2026-10-25:函数体内的**运行时导入**(静态检查一直没报它)——
            #   to_dt 搬进 _compat(逻辑逐字),vendor 不许 import app.*
            ("from app.utils.timeutil import to_dt",
             "from ._compat import to_dt"),
            ("detail_limit: int = 0, with_detail: bool = True) -> list[dict]:",
             "detail_limit: int = 0, with_detail: bool = True,\n"
             "           proxy_url: str = \"\") -> list[dict]:"),
            ("⚠️ **硬失败会抛 `TiebaSearchError`,不返回空列表**(见模块 docstring 的纪律 1)。\n"
             "    \"\"\"",
             "⚠️ **硬失败会抛 `TiebaSearchError`,不返回空列表**(见模块 docstring 的纪律 1)。\n"
             "\n"
             "    `proxy_url`:★ 本项目新增(上游没有)。指定本次采集的出口。\n"
             "    \"\"\""),
            ("objs = run_async(_search_async(kw, pages, rn))",
             "objs = run_async(_search_async(kw, pages, rn, proxy_url))"),
            ("details = fetch_posts_detail(tids, limit=DEFAULT_LIMIT * 8) if tids else {}",
             "details = (fetch_posts_detail(tids, limit=DEFAULT_LIMIT * 8,\n"
             "                                      proxy_url=proxy_url) if tids else {})"),
            ("async def _search_async(keyword: str, pages: int, rn: int) -> list:",
             "async def _search_async(keyword: str, pages: int, rn: int,\n"
             "                        proxy_url: str = \"\") -> list:"),
            ("    async with aiotieba.Client() as client:",
             "    async with aiotieba.Client(proxy=aiotieba_proxy(proxy_url)) as client:"),
        ],
    ),
        (
            "xunlei_transfer.py",
            "xunlei_transfer.py",
            [
                ("from app.utils import get_logger", "from ._compat import get_logger"),
                # ★ 挂钩块:插在 logger 定义后(下面三个"整函数替换"都要用它)
                ("logger = get_logger(__name__)",
                 'logger = get_logger(__name__)\n\n'
                 '# ----------------------------------------------------------------'
                 ' 宿主挂钩(vendor 解耦点)\n'
                 '# ★ 上游(redian)的 `_credentials/_save_credentials/_renew_captcha`'
                 ' 直接读写自家\n'
                 '#   cookie_store / 浏览器续期;vendor 不能 import app.*/config.*,'
                 '所以这三个点做成\n'
                 '#   **挂钩**:宿主启动时 `wire(...)` 注入实现。不注入 ⇒ 读凭据恒空、'
                 '写回跳过、\n'
                 '#   captcha 只能自取兜底 —— 等于"没配凭据",不会半死不活。\n'
                 '_cred_load = None          # (cookie_key) -> str|dict|None\n'
                 '_cred_save = None          # (patch: dict, cookie_key) -> None\n'
                 '_captcha_renew = None      # (cookie_key) -> bool\n'
                 '_settings_getter = None    # () -> Settings-like\n'
                 '\n'
                 '\n'
                 'def wire(load=None, save=None, renew_captcha=None,'
                 ' settings_getter=None) -> None:\n'
                 '    """注入宿主实现(全部可选、幂等;测试可以只注入其中一部分)。"""\n'
                 '    global _cred_load, _cred_save, _captcha_renew, _settings_getter\n'
                 '    _cred_load = load or _cred_load\n'
                 '    _cred_save = save or _cred_save\n'
                 '    _captcha_renew = renew_captcha or _captcha_renew\n'
                 '    _settings_getter = settings_getter or _settings_getter\n'
                 '\n'
                 '\n'
                 'def _settings_obj():\n'
                 '    """上游直接 `get_settings()`;vendor 走注入(没注入返回 None,\n'
                 '    下面所有 `getattr(st, …, 默认)` 全走默认值 —— 功能降级,不报错)。"""\n'
                 '    return _settings_getter() if _settings_getter else None'),
                # ① _credentials:查库换成挂钩,**自洽闸门一字不动地保留**
                (_between("xunlei_transfer.py",
                          'def _credentials(settings=None, *, cookie_key: str = "xunlei") -> dict:',
                          "def _file_key("),
                 '''def _credentials(settings=None, *, cookie_key: str = "xunlei") -> dict:
    """读迅雷凭据(上游查自家 cookie_store;vendor 走 `wire(load=…)` 注入的宿主实现)。

    ★ 上游的**自洽闸门**原样保留:库里记的 `sub` 与 `access_token` 的 JWT `sub`
      不一致 ⇒ 这枚凭据被**别的账号覆盖过**,拿去问会"全程不报错地用到别人的
      身份" —— 宁可当没凭据,也别把串了号的凭据递出去(2026-10-16 实测)。
    """
    raw = _cred_load(cookie_key) if _cred_load else None
    if not raw:
        return {}
    try:
        data = json.loads(raw) if isinstance(raw, str) else dict(raw or {})
    except (ValueError, TypeError):
        return {}
    if not data.get("refresh_token"):
        return {}
    _s, _j = str(data.get("sub") or ""), _jwt_sub(str(data.get("access_token") or ""))
    if _s and _j and _s != _j:
        logger.error("迅雷凭据**自相矛盾**:key=%s 记的 sub=%s,而 access_token 的 "
                     "sub=%s ⇒ **疑似被别的账号覆盖**,本轮拒用(重新登录那一枚)",
                     cookie_key, _s, _j)
        return {}
    data["_cookie_key"] = cookie_key
    return data


'''),
                # ② _save_credentials:写库换成挂钩(轮换写回是性命攸关,宿主必须接)
                (_between("xunlei_transfer.py",
                          'def _save_credentials(patch: dict, cookie_key: str = "xunlei") -> None:',
                          "def iso_expires_at("),
                 '''def _save_credentials(patch: dict, cookie_key: str = "xunlei") -> None:
    """写回凭据(上游写自家 cookie_store;vendor 委托 `wire(save=…)` 注入的实现)。

    ★ patch 里的内部标记(`_` 开头)不许落库 —— 那是运行期注记(上游同一条纪律)。
    ★ 没注入 save ⇒ 静默跳过:**refresh_token 轮换后就断**(宿主必须接,否则
      12 小时后整条迅雷链突然全挂 —— 上游 2026-10-05 实测)。
    """
    patch = {k: v for k, v in (patch or {}).items() if not str(k).startswith("_")}
    if _cred_save:
        _cred_save(patch, cookie_key)


'''),
                # ③ _renew_captcha:浏览器续期换成挂钩(没有就靠自取兜底)
                (_between("xunlei_transfer.py",
                          'def _renew_captcha(cookie_key: str = "xunlei") -> bool:',
                          "def _with_captcha_retry("),
                 '''def _renew_captcha(cookie_key: str = "xunlei") -> bool:
    """借网页版铸一枚新 captcha 并写回(实现在宿主;redian = xunlei_captcha.refresh)。

    没注入 ⇒ 返回 False:续期走不了,`_captcha_token` 只能靠扫码存的那份 /
    `_init_captcha` 自取兜底 —— 转存会报 "captcha 失效且自动续期失败"。
    """
    try:
        return bool(_captcha_renew(cookie_key)) if _captcha_renew else False
    except Exception:  # noqa: BLE001 - 续期失败不该盖住原始错误
        logger.exception("captcha 续期失败")
        return False


'''),
                # ④ resolve_parent_id:config.settings → 注入的 settings
                ("""    from config.settings import get_settings

    st = get_settings()
    key = _file_key(cred)""",
                 """    st = _settings_obj()
    key = _file_key(cred)"""),
                # ⑤ 简介目录:config.settings → 注入的 settings(没配 = 不做简介)
                ("""            from config.settings import get_settings

            intro_dir = (getattr(settings or get_settings(), "pan_intro_xunlei_dir", "") or "")""",
                 """            intro_dir = (getattr(settings or _settings_obj(),
                                "pan_intro_xunlei_dir", "") or "")"""),
            ],
        ),
    ]


def main(argv: list[str] | None = None) -> int:
    """0 = 完全落地(或自检通过);非 0 = 有本地新增没落地。

    `--verify`   :只查 vendor/ 里哨兵在不在,**不读 SRC、不写任何文件**。
    `--allow-miss`:规则未命中 / 源文件缺失**不判失败**(上游已把该改动合并进去
                   时才用)。⚠️ 哨兵缺失与补丁文件缺失**不受它影响** ——
                   那两类是真功能没了,放行等于把 10-25 的事故再演一遍。
    """
    args = list(sys.argv[1:] if argv is None else argv)
    if "--verify" in args:
        bad = verify()
        if bad:
            print("[!!] vendor 缺了本地新增(重抽洗掉了?),按 JOBS/APPENDS 补回:")
            for b in bad:
                print("   ", b)
            return 2
        print(f"[ok] {len(SENTINELS)} 个 vendor 文件的本地新增全在")
        return 0

    allow_miss = "--allow-miss" in args
    if not SRC.is_dir():
        print(f"[fail] 源目录不存在: {SRC}")
        return 1
    DST.mkdir(parents=True, exist_ok=True)

    losses: list[str] = []   # 补丁缺失 / 哨兵缺失 —— 一律判失败(功能真的没了)
    misses: list[str] = []   # 规则未命中 / 源文件缺失 —— 只有确认过才能放行

    for rel, out_name, rules in JOBS:
        src = SRC / rel
        if not src.exists():
            print(f"[skip] 缺少 {src} —— vendor/{out_name} **保持旧内容**,未必最新")
            misses.append(f"{rel}: 源文件不存在")
            continue
        if out_name not in SENTINELS:
            # 新加一个 JOBS 条目却忘了登记哨兵 = 这份文件重抽时无人看守
            print(f"  [warn] {out_name} 没登记哨兵 —— 本地新增被洗掉不会有人发现")
        text = src.read_text(encoding="utf-8")
        applied = []
        for old, new in rules:
            if old in text:
                text = text.replace(old, new)
                applied.append(old.strip()[:60])
            else:
                print(f"  [warn] 未命中(可能上游改过): {rel} :: {old.strip()[:60]}")
                misses.append(f"{rel}: 规则未命中 {old.strip()[:60]}")
        extra = APPENDS.get(out_name)
        if extra:
            text, err = _append_patch(text, extra, out_name)
            if err:
                # ★ 10-25 事故的口子(原来写成 `if extra and extra.exists()`,
                #   补丁不在就静默跳过)。缺了就直说,并记成 loss(不可放行)。
                print(f"  [!!] {err} —— 这份文件的本地新增会整段丢失")
                losses.append(err)
            else:
                print(f"  [append] {extra.name} -> vendor/{out_name}")
        dst = DST / out_name
        dst.write_text(text, encoding="utf-8")
        print(f"[ok] {rel} -> vendor/{out_name}  ({len(text.splitlines())} 行, "
              f"{len(applied)} 处替换)")

        # ★ 写完立刻自检:规则串被上游改得不再命中、补丁被自己的剥离规则削坏,
        #   都在这一步当场暴露,而不是等到线上跑一轮。
        for item in _missing_sentinels(dst, out_name):
            print(f"  [!!] 哨兵缺失: {item}")
            losses.append(item)

    # 残留检查:还有没有指向 redian 的 import
    bad = []
    for f in DST.glob("*.py"):
        t = f.read_text(encoding="utf-8")
        for m in re.finditer(r"^\s*(?:from|import)\s+(app|config)\b", t, re.M):
            bad.append(f"{f.name}: {m.group(0).strip()}")
        # ⚠️ 光查静态 import 不够:上游有 `__import__("app.utils", ...)` 这种运行时导入
        for m in re.finditer(r"""__import__\(\s*["'](app|config)\b""", t):
            bad.append(f"{f.name}: [运行时导入] {m.group(0).strip()}")
        for m in re.finditer(r"""["']app\.(utils|services)\b""", t):
            bad.append(f"{f.name}: [字符串引用] {m.group(0).strip()}")
    if bad:
        print("\n[!!] 仍有指向 redian 的 import,需手工处理:")
        for b in bad:
            print("   ", b)
        return 2
    print("\n[done] 无残留 app./config. import")

    # ★ 收口:抽取"跑完了"不等于"跑对了"(教训①假绿)。这里把两类问题分开报 ——
    #   `losses` 是功能真没了(不可放行),`misses` 是可能上游已合并(需人工确认)。
    if losses or (misses and not allow_miss):
        print("\n[!!] 抽取没有完全落地:")
        for item in losses:
            print("   [功能丢失]", item)
        for item in misses:
            print("   [已放行]" if allow_miss else "   [需确认]", item)
        if not allow_miss and misses:
            print("   确认上游已把这些改动合并进去了 ⇒ 重跑加 --allow-miss;"
                  "否则请修 JOBS 的规则串(未命中 = 本地补丁没打上)。")
        return 2
    for item in misses:
        print(f"   [已放行] {item}")
    print("\n[done] 哨兵全在,本地新增未被洗掉")
    return 0


if __name__ == "__main__":
    sys.exit(main())
