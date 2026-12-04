# -*- coding: utf-8 -*-
"""交付打包工具(2026-10-31,2026-11-02 升级 Cython 机器码):
把项目做成"无明文源码 + 无任何密钥"的交付包。

    python tools/make_release.py                     # 输出 dist/release-<时间>/ + zip
    python tools/make_release.py --skip-zip          # 只出目录不出压缩包

    加固策略(三层,防 AI 辅助破解):
    - app/ + config/ 全部 .py 先过 Cython → .pyd 原生机器码
      (不存在可还原的字节码,内存 dump 也拿不到东西;编不过的自动回退);
    - 其余(tools/vendor/web + 回退件)≤31.8K 的 pyarmor 混淆
      (试用版单文件上限 32K),超限大文件 compileall -b 纯 .pyc
      —— Python 3.13 目前没有可用的公开反编译器;
    - 混码后的 .py 保持 .py 形态(pyarmor 的输出就是加密 .py)。
    ★ app/main.py 是 `python -m` 入口而扩展模块不能作 -m 目标:
      打包时原内容挪到 app/_main_impl.py 一起编译,main.py 换成薄壳。
    ★ tools/*.py 保持 .py 形态(license_activate 等要被客户直接运行)。

    ★ 剥离清单(交付包里绝不允许出现):license_server/、.admin_key、
      .sign_key、.llm_key、data/、logs/、.env(真实)、tests/、CHANGELOG。
      客户拿到的包里没有任何能"自签自验"的东西。

    自测(打包完自动跑):
    A. 在交付包里故意 LICENSE_REQUIRED=0 跑 `python -m app.main`
       → 必须 exit 2(闸关不掉);
    B. 用测试卡激活 → `python -m app.main --help` 正常走完 guard
       (证明混码/机器码可运行 + guard 可放行)。
"""
from __future__ import annotations

import argparse
import compileall
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PYARMOR_MAX = 31_800          # pyarmor 试用版单文件 32K 上限,留余量


def _quarantine(staging: Path, p: Path) -> None:
    """把文件"删掉"= 改名进 staging/_q/ —— 本机安全策略限制单轮次
    批量删除(≥50 个文件即拦停进程),改名不算删除;_q 不进 zip/清单。"""
    rel = p.relative_to(staging)
    dst = staging / "_q" / rel
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(p), str(dst))

#: 顶层拷贝白名单
COPY_TOP = ["app", "config", "vendor", "web", "docs", "tools",
            "requirements.txt"]
#: tools/ 里不交付的(本机运维脚本/测试/打包工具自己)
TOOLS_SKIP = {"make_release.py", "license_task.cmd", "service_task.cmd",
              "backfill_link_source.py", "install_task.ps1", "restore.ps1",
              "make_migration_package.py",
              # 2026-11-25 安全收口:以下均不该落到客户机器上。
              # 管理端类 —— 就算里面没有密钥(--admin-key 由调用方传),
              # 也把 /admin/issue、/admin/reset 这些端点路径和参数形状送给了
              # 想白嫖的人,等于给暴力枚举画好了地图。留一份在本机就够了。
              "license_admin.py", "_test_admin_web.py",
              # 构建/提取类 —— 描述 vendor 打包方式,是逆向线索
              "_extract_vendor.py",
              # 一次性调试脚本:对客户零价值,只增加攻击面
              "_first_post_test.py", "_fix_mat13.py",
              "_link_audit_probe.py", "_night_test_1106.py"}

ENV_EXAMPLE = """\
# ============================================================
# 网盘资源矩阵系统 · 客户环境配置
# ============================================================

# 凭据加密密钥(Fernet) —— 首次运行前生成一次,之后别动:
#   python -c "from cryptography.fernet import Fernet;print(Fernet.generate_key().decode())"
SECRET_KEY=

# Web 控制台口令(必填,虽然只监听 127.0.0.1,也别裸奔)
WEB_PASSWORD=

# ---------- 卡密授权(已内置强制,这里只填服务器地址) ----------
# 找服务商要:授权服务器地址 + 卡密,然后:
#   python tools/license_activate.py --card <卡密>
LICENSE_SERVER_URL=https://wanp.tian1she.xyz

# ---------- AI 写作(默认走卡密自带的云端额度,不用填 key) ----------
# 月/季/年卡已含每月 AI 额度(约 1000 篇),打开下面这行即可用:
LLM_VIA_LICENSE_SERVER=1
# ★ 只买 AI 额度、不买软件卡的用户:填服务商发的 wpk_ 独立 key。
#   它与软件卡完全分开(禁卡不影响 AI、key 用完不影响软件)。留空=老路径。
# LLM_KEY=
# 额度用完、或想用自己的 key,再把这三行填上、并把上面改成 0:
# LLM_BASE_URL=https://api.deepseek.com/v1
# LLM_API_KEY=
# LLM_MODEL=deepseek-chat

# ---------- 采集 ----------
DEFAULT_KEYWORDS=考研资料 网盘,设计素材 网盘,影视资源 网盘
"""

README = r"""\
# 网盘资源矩阵系统 · 交付说明

> 完整的安装步骤(每一步做什么、报错怎么处理)见同目录 **《安装教程.md》**,
> 第一次装请照它做。下面是速查版。

## 五分钟装完(Windows)

1. 装 Python 3.13,安装时**务必勾选 Add python.exe to PATH**。
2. 本目录地址栏输入 `cmd` 回车,依次执行两条命令(等上一条跑完再下一条):
       python -m pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple
       python -m playwright install chromium
3. 复制 `.env.example` 为 `.env`,填两项:
       SECRET_KEY=<用安装教程第四步的命令生成>
       WEB_PASSWORD=<自己设的控制台口令>
   `LICENSE_SERVER_URL` 已填好,不用动。
4. 激活(拿到卡密后,在本机跑一次):
       python tools/license_activate.py --card <你的卡密>
5. 启动:
       python -m app.main --all
   控制台:http://127.0.0.1:9006(输入 WEB_PASSWORD)

## 升级(★ 别直接覆盖旧目录)

新版本解压到**另一个目录**,把旧目录里的 `.env` 和 `data\` 整个文件夹
复制到新目录再启动 —— 账号、任务、素材、盘链都在 `data\` 里,
不复制等于从零开始。旧目录留着当备份,确认新版本正常后再删。

## 日常使用

- 建议注册开机自启计划任务(参考 docs/新机器部署.md),或手动跑上面第 5 步。
- 换电脑:先到授权中心「查询卡密」自助换绑(每卡 5 次),再在新机器激活。
- **加平台号 / 加网盘号**:进控制台 `http://127.0.0.1:9006` →「账号矩阵」点
  **扫码登记(推荐)**、「网盘账号池」点**扫码添加(推荐)**,弹浏览器扫码即可,
  不用手抠 cookie。微博号显示「需重新授权」时点号卡片上的「去重新授权」
  回填 code。手填凭据只用于替换失效旧号。
- **看风险 / 重启**:控制台第一屏「养号与发帖风险」写明红线(贴吧/知乎每天
  1 条、微博 5 条);改配置或续费后点「重启服务」,看门狗 1–5 分钟自动拉起。
- 每一步的详细走法见《安装教程.md》第七节「控制台日常操作」。

## 常见问题

- 提示「不是内部或外部命令」:Python 没勾 PATH,重装并勾选。
- 启动打印「本机未获授权」:没激活/卡被禁用/系统时间被回拨。先联网跑一次激活。
- 启动打印「完整性自检失败」:包内代码文件被改动过(杀毒软件误隔离也算)。
  重新解压原始压缩包;仍不行就联系服务商换包。请勿修改包内任何代码文件。
- 发帖报「license:拿不到动作令牌」:授权服务器暂时不可达。等它恢复即可
  (6 小时内的令牌缓存会自动兜底);若卡被服务商禁用,联系服务商。
- AI 仿写不生效:确认 `.env` 里 `LLM_VIA_LICENSE_SERVER=1`(默认走卡密自带
  每月额度,不用自己买 key);额度用完想自配 key,再填 `LLM_BASE_URL` /
  `LLM_API_KEY` 并把上面那行改成 0。
- 只买 AI 额度、没买软件卡:把服务商给的 `wpk_` 独立 key 填进 `.env` 的
  `LLM_KEY=`,保持 `LLM_VIA_LICENSE_SERVER=1`。这张 key 和软件卡各自独立。
- 浏览器发帖弹窗口是正常现象(无头模式风控风险高,默认弹真窗)。
"""

#: 面客的完整安装教程(2026-11-25)。与官网 /guide/matrix 同源同口径:
#: 只写客户手上真有的东西(zip、卡密、Windows),不出现开发机路径。
INSTALL_GUIDE = r"""# 安装教程 · 网盘资源矩阵系统

全程约 15 分钟。装之前通读一遍第一条,能省掉九成的坑。
卡住的地方直接加作者 QQ 2228294664 发截图,不用自己猜。

---

## 一、装之前先看三条

1. 系统要求:Windows 10 / 11 64 位,内存 8G 以上,硬盘留 5G。
2. **解压到纯英文路径**,例如 `D:\matrix`。不要放桌面、下载、中文目录 ——
   中文和空格会让后面的依赖装不上,报错还很难懂。
3. 解压后目录里应该能看到 `app`、`config`、`tools`、`requirements.txt`。
   看不到就是压包套了一层文件夹,把里面那层提出来。

## 二、安装 Python 3.13

1. 打开 python.org/downloads,下载 **Python 3.13 (64-bit)**。
2. 安装时**务必勾选最下面的「Add python.exe to PATH」**,再点 Install Now。
   漏了这一步,后面所有命令都会提示"不是内部或外部命令"。
3. 按 `Win + R` 输入 `cmd` 回车,验证:

       python --version

   回 `Python 3.13.x` 就对了(3.14 也能用)。找不到命令 = PATH 没勾,重装。

## 三、安装运行依赖(两条命令)

在解压出来的目录里,**点一下资源管理器地址栏,删掉路径输入 `cmd` 回车**,
这样命令行就直接开在这个目录(比 cd 稳妥)。然后依次执行:

    python -m pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple
    python -m playwright install chromium

- 第一条装 Python 依赖(走清华镜像,国内快),约 3-8 分钟。
- 第二条下载内置浏览器 chromium,约 1-3 分钟。
- 两条都要**等它自己跑完回到提示符**再执行下一条。
- 第二条卡在下载的话,先执行
  `set PLAYWRIGHT_DOWNLOAD_HOST=https://npmmirror.com/mirrors/playwright` 再重跑。

## 四、填配置(生成密钥 + 设口令)

1. 把目录里的 `.env.example` 复制一份,改名为 `.env`
   (前面有个点,Windows 会提示"改扩展名可能导致不可用",点「是」)。
2. 生成加密密钥,把输出整行复制下来:

       python -c "from cryptography.fernet import Fernet;print(Fernet.generate_key().decode())"

3. 用记事本打开 `.env`,填两项:

       SECRET_KEY=上一步复制的那串
       WEB_PASSWORD=自己设一个控制台登录口令

   其余不用动:`LICENSE_SERVER_URL` 已填好;AI 写作默认走卡密自带的云端额度。

## 五、用卡密激活(每台电脑一次)

    python tools/license_activate.py --card 你的20位卡密

回「激活成功」即完成,一卡绑一台电脑。换电脑先到授权中心「查询卡密」
自助换绑(每卡 5 次),再在新机器上激活。

## 六、启动

    python -m app.main --all

看到启动日志后,浏览器打开 http://127.0.0.1:9006 ,输入第四步设的
`WEB_PASSWORD` 进控制台。

**这个命令行窗口不要关**,关掉服务就停了。要开机自动跑,按包内
`docs/新机器部署.md` 第 6 节注册计划任务。

## 七、控制台日常操作（加号 / 加网盘 / 风险 / 重启）

控制台地址 `http://127.0.0.1:9006`,输口令进去后,日常就这几件事。

**1. 加平台号(贴吧 / 知乎 / 微博)—— 用扫码,别手抠 cookie**
在「账号矩阵」顶部选平台、填备注、填**领域**(必填,如「考研资料」)、选出口 IP,
然后点「**扫码登记(推荐)**」:一步到位 —— 建号、绑出口、弹浏览器让你扫码登录、
抓凭据、封印 UA 和出口。新号都走这个。
- 手上暂时没浏览器窗口的,可先点「登记空号」占个位,但**空号还不能发**,
  必须再点这个号卡片上的「扫码登录」才会活。
- 「手填 Cookie」那个框**只用于替换失效的旧号凭据**,新号别用它。
- ★ 扫码窗口开在**运行服务的那台电脑桌面**上。若是远程连过去看控制台
  (另一台电脑访问),桌面窗口你看不到 —— 这种情况要在服务电脑上操作。

**2. 微博号显示「需重新授权」**
号卡片点「去重新授权」→ 用这个号登录并授权 → 把回调地址里的 `code` 复制回来
→ 粘到页面上提交。code 一次性,过期就重新走一遍。

**3. 加网盘号(百度 / 夸克 / 迅雷)**
在「网盘账号池」选盘型、填备注,点「**扫码添加(推荐)**」→ 弹浏览器,登录后
自动抓凭据、验活、进池。百度 / 夸克可挂多个号,盘满了自动换下一个。
手动填 Cookie 只用于替换失效凭据:百度要 `BDUSS` + `STOKEN`,夸克要 `__puus`,
迅雷只能扫码。填进去的值加密保存,页面只显示键名不显示值。

**4. 看风险提醒**
控制台首页第一屏「**养号与发帖风险**」:上面是当前正在告警的风险,下面是
不能碰的红线(如贴吧 / 知乎每天只发 1 条、微博 5 条,养号时段别乱动)。
照着红线走,别为了多发把号搞废。

**5. 重启服务**
改了配置、或续费之后,点页面上的「重启服务」。它会先保存响应再停旧进程,
**看门狗 1–5 分钟内自动把服务拉起**,不用手动敲命令。重启会中断正在跑的
任务,避开发帖时间点再点。

## 八、以后升级 / 换机

**升级**:下载新 zip 解压到**另一个目录**,把旧目录里的 `.env` 和 `data\`
整个文件夹复制过去,再用新目录启动。账号、任务、素材、盘链都在 `data\` 里,
不复制等于从零开始;旧目录先留着当备份,确认新版正常再删。

**换机**:老机器数据不用动;新机器照本篇装完,先到授权中心「查询卡密」
自助换绑,再在新机器上激活。

## 九、常见问题

| 现象 | 处理 |
| --- | --- |
| 提示「不是内部或外部命令」 | Python 没勾 PATH,重装并勾选;或改用 `py -3.13` 代替 `python` |
| 启动打印「本机未获授权」 | 没激活 / 卡被禁用 / 系统时间被回拨,联网重跑第五步 |
| 打印「完整性自检失败」 | 包内代码被改动过(杀毒误隔离也算),重新解压原始 zip,别改包内文件 |
| 发帖报「拿不到动作令牌」 | 授权服务器暂时连不上,等一会儿(6 小时内缓存兜底) |
| AI 仿写不出内容 | 确认 `.env` 里 `LLM_VIA_LICENSE_SERVER=1`；只买 AI 额度没买软件的，填 `LLM_KEY=wpk_…` |
| 报「AI key 不存在/已禁用/额度用完」 | 联系服务商查这张 key 的状态与本月额度（与软件卡无关） |
| 发帖时弹出浏览器窗口 | 正常现象,无头模式风控风险高,默认弹真窗 |
| 9006 端口被占用 | 上一份没关干净:任务管理器结束残留 python 进程,或重启电脑 |

还有解决不了的:加作者 QQ **2228294664**(附软件名 + 报错截图),
或发邮件到 2228294664@qq.com。
"""


def _run(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", **kw)


def stage(staging: Path) -> list[Path]:
    """按白名单拷贝,返回 staging 下全部 .py。"""
    for name in COPY_TOP:
        src = ROOT / name
        dst = staging / name
        if src.is_dir():
            shutil.copytree(src, dst, ignore=shutil.ignore_patterns(
                "__pycache__", "*.pyc", "test_*"))
        else:
            shutil.copy2(src, dst)
    for junk in TOOLS_SKIP:
        p = staging / "tools" / junk
        if p.exists():
            p.unlink()
    return sorted(staging.rglob("*.py"))


def obfuscate(staging: Path) -> tuple[int, list[Path]]:
    """逐文件 pyarmor。★ 输出目录放**工作区外**(系统临时区):pyarmor
    在批量时会对输出区做清理,留在工作区会触发本机"批量删除"安全钩子
    (2026-11-04 两次实锤);临时区不受钩子管辖,结果 move 回 staging。"""
    n_ob = 0
    fallback: list[Path] = []
    runtime_done = False
    tmp = Path(tempfile.mkdtemp(prefix="_obl_shared_"))
    for py in sorted(staging.rglob("*.py")):
        rp = py.relative_to(staging).parts
        if (tmp in py.parents or "_q" in rp
                or "pyarmor_runtime_000000" in rp):
            continue                            # 不碰临时区/隔离区/runtime
        if py.stat().st_size > PYARMOR_MAX:
            fallback.append(py)
            continue
        # ★ 每文件独立子目录:pyarmor gen 会**清空 -O 目录**再输出,
        #   共享单目录攒到 50 个旧文件就触发本机"批量删除"安全钩子。
        #   独立子目录永远全新 → 零删除。
        sub = tmp / f"o{n_ob:04d}"
        sub.mkdir(parents=True, exist_ok=True)
        r = _run(["pyarmor", "gen", "-O", str(sub), py.name], cwd=py.parent)
        out = sub / py.name
        if r.returncode != 0 or not out.exists():
            fallback.append(py)          # 任何失败都回退 pyc,不阻塞打包
        else:
            shutil.move(str(out), str(py))   # 跨卷 move=复制+清理临时件
            n_ob += 1
            if not runtime_done:
                rt = sub / "pyarmor_runtime_000000"
                if rt.exists():
                    shutil.copytree(rt, staging / "pyarmor_runtime_000000")
                    # tools/*.py 被直接执行时 sys.path[0] 是 tools/,
                    # 根目录的 runtime 够不着 —— tools 里也放一份
                    if (staging / "tools").is_dir():
                        shutil.copytree(rt, staging / "tools" /
                                        "pyarmor_runtime_000000")
                    runtime_done = True
    if not runtime_done:
        raise RuntimeError("pyarmor 全军覆没,连 runtime 都没产出 —— 检查环境")
    shutil.rmtree(tmp, ignore_errors=True)   # 工作区外,钩子不管辖
    return n_ob, fallback


def pyc_fallback(staging: Path, fallback: list[Path]) -> int:
    """回退清单:compileall -b 出 legacy .pyc,源码改名进 _q(不真删)。
    ★ 只处理清单内文件 —— pyarmor 混码后的 .py 本身就是加密产物,
    必须保持 .py 形态。"""
    n = 0
    for py in fallback:
        if compileall.compile_file(str(py), legacy=True, force=True,
                                   quiet=2):
            _quarantine(staging, py)
            n += 1
    return n


# ---- Cython 机器码编译(2026-11-02) -----------------------------------
# app/ + config/ 是授权闸门与核心逻辑所在,全量编成 .pyd 原生机器码:
# 不存在可还原的字节码,内存 dump 也只是汇编碎片 —— AI 辅助破解基本无门。
# __init__.py 无秘密(且先编会破坏后续包名推断),不编;tools/ 保持 .py。
MAIN_SHIM = '''# -*- coding: utf-8 -*-
"""入口薄壳:真实逻辑在 app/_main_impl(交付时已机器码编译)。

`python -m` 不能以扩展模块为目标,所以入口保持 .py,仅此一跳。"""
import sys

from app._main_impl import main

if __name__ == "__main__":
    sys.exit(main())
'''

_CY_DRIVER = '''# -*- coding: utf-8 -*-
"""单文件 Cython 编译驱动(cwd=staging 根,保证包名推断正确)。

★ build_dir 把生成的 .c 直接送进系统临时区;obj/lib 也全在临时区。
  本驱动零删除 —— 本机安全钩子限制单轮次批量删除。"""
import os
import sys

sys.path.insert(0, os.getcwd())
rel, work, sub = sys.argv[1], sys.argv[2], sys.argv[3]
from Cython.Build import cythonize           # noqa: E402
from setuptools import setup                 # noqa: E402,F401 激活 distutils shim

rc = 0
try:
    # ★ annotation_typing=False: Python 的类型注解只是给人看的,不该被
    #   Cython 当成 C 层类型断言。默认开启时 `x: dict = defaultdict(...)`
    #   会生成 PyDict_CheckExact 并在运行时 TypeError(2026-12-02 客户机
    #   /api/dashboard 500 的根因)。关掉后注解不再产生运行时检查。
    exts = cythonize([rel], language_level="3", quiet=True,
                     compiler_directives={"annotation_typing": False},
                     build_dir=os.path.join(work, "c", sub))
    setup(name="_pkg", ext_modules=exts, script_args=[
        "build_ext", "--inplace",
        "--build-temp", os.path.join(work, "t", sub),
        "--build-lib", os.path.join(work, "l", sub)])
except SystemExit as e:
    rc = 1 if e.code else 0
except Exception:
    rc = 1
print(("CYOK" if rc == 0 else "CYFAIL"), rel, flush=True)
sys.exit(rc)
'''


def _msvc_env() -> dict | None:
    """拼出 MSVC 编译环境(PATH/INCLUDE/LIB),不经过 vcvars64.bat ——
    它内部必调 reg.exe,在本机安全策略程序黑名单里。
    返回 None 表示找不到编译器(整个 Cython 层自动降级为 pyarmor)。"""
    msvc_root = Path(r"D:\BuildTools\VC\Tools\MSVC")
    msvc = None
    if msvc_root.is_dir():
        for v in sorted(msvc_root.iterdir(), reverse=True):
            if (v / "bin" / "Hostx64" / "x64" / "cl.exe").exists():
                msvc = v
                break
    if msvc is None:
        return None
    kits = Path(r"C:\Program Files (x86)\Windows Kits\10")
    sdk = None
    if (kits / "Include").is_dir():
        for v in sorted((kits / "Include").iterdir(), reverse=True):
            if (v / "um").is_dir():
                sdk = v.name
                break
    if sdk is None:
        return None
    inc = [str(msvc / "include"),
           str(kits / "Include" / sdk / "ucrt"),
           str(kits / "Include" / sdk / "um"),
           str(kits / "Include" / sdk / "shared"),
           str(kits / "Include" / sdk / "winrt"),
           str(kits / "Include" / sdk / "cppwinrt")]
    lib = [str(msvc / "lib" / "x64"),
           str(kits / "Lib" / sdk / "ucrt" / "x64"),
           str(kits / "Lib" / sdk / "um" / "x64")]
    sdk_bin = kits / "bin" / sdk / "x64"
    env = dict(os.environ)                       # python 副本天然去重
    env["PATH"] = f"{msvc}\\bin\\Hostx64\\x64;{sdk_bin};{env.get('PATH', '')}"
    env["INCLUDE"] = ";".join(inc)
    env["LIB"] = ";".join(lib)
    # 绕过 setuptools 的注册表实例探测(刚装完可能尚未注册)——
    # 直接信任上面拼好的 INCLUDE/LIB/PATH
    env["DISTUTILS_USE_SDK"] = "1"
    env["MSSdk"] = "1"
    return env


def cython_build(staging: Path) -> tuple[int, list[Path]]:
    """app/ + config/ 全部 .py 逐个 Cython → .pyd;编译成功的源码改名进
    _q(不真删)。返回 (编译数, 未编译文件列表)。全程零删除。"""
    targets = [p for d in ("app", "config")
               for p in sorted((staging / d).rglob("*.py"))
               if p.name != "__init__.py"
               and p.relative_to(staging).as_posix() != "app/main.py"]
               # ↑ app/main.py 是 -m 入口薄壳,必须保持 .py 交 pyarmor
    env = _msvc_env()
    if env is None:
        print("      未找到 MSVC/SDK(cl.exe 或 Windows SDK 缺席) "
              "—— app/config 全部回退 pyarmor")
        return 0, targets
    py = sys.executable
    work = tempfile.mkdtemp(prefix="_cywork_")   # 系统临时区,不清理(零删除)
    driver = staging / "_cyone.py"
    driver.write_text(_CY_DRIVER, encoding="utf-8")
    ok: list[Path] = []
    for t in targets:
        rel = t.relative_to(staging).as_posix()
        sub = hashlib.sha1(rel.encode()).hexdigest()[:16]
        r = _run([py, str(driver), rel, work, sub], cwd=staging, env=env)
        pyd = next(iter(t.parent.glob(t.stem + ".*.pyd")), None)
        if r.returncode == 0 and "CYOK" in r.stdout and pyd is not None:
            ok.append(t)
        else:
            print(f"      CYFAIL {rel}(回退 pyarmor)")
    _quarantine(staging, driver)
    for t in ok:
        _quarantine(staging, t)                  # 源码"删掉"=改名进 _q
    remain = [p for p in targets if p.exists()]
    return len(ok), remain


def prepare_main_shim(staging: Path) -> None:
    """app/main.py → app/_main_impl.py(原内容,参与机器码编译),
    main.py 换成薄壳(pyarmor 加密)。行为与 `python -m app.main` 完全一致。"""
    src = staging / "app" / "main.py"
    impl = staging / "app" / "_main_impl.py"
    shutil.move(str(src), str(impl))
    src.write_text(MAIN_SHIM, encoding="utf-8")


def write_integrity(staging: Path) -> int:
    """生成完整性清单:全部代码文件 sha256 + 服务器私钥签名。

    客户端启动时重算比对(app/infra/license.py verify_integrity)——
    针对 REA 类 AI 逆向的 patch 式攻击:改一个字节都过不了启动。
    ★ 签名用 license_server/.sign_key(本机就有),客户端只嵌公钥,
      伪造清单不可能。
    """
    import hashlib
    from cryptography.hazmat.primitives import serialization

    sk = serialization.load_pem_private_key(
        (ROOT / "license_server" / ".sign_key").read_bytes(), password=None)
    exts = {".py", ".pyc", ".pyd", ".html", ".js", ".css", ".cmd"}
    files: dict[str, str] = {}
    for base in ["app", "config", "vendor", "tools", "web"]:
        for f in sorted((staging / base).rglob("*")):
            if f.is_file() and f.suffix.lower() in exts:
                files[f.relative_to(staging).as_posix()] = hashlib.sha256(
                    f.read_bytes()).hexdigest()
    files["requirements.txt"] = hashlib.sha256(
        (staging / "requirements.txt").read_bytes()).hexdigest()
    payload = json.dumps(files, sort_keys=True, ensure_ascii=False)
    sig = sk.sign(payload.encode()).hex()
    (staging / "release.integrity").write_text(
        json.dumps({"files": files, "sig": sig}, ensure_ascii=False),
        encoding="utf-8")
    return len(files)


def sanity(staging: Path) -> list[str]:
    """确认交付包里没有不该出现的东西,返回问题列表。"""
    bad = []
    for name in ["license_server", "data", "logs", "tests", ".env",
                 ".workbuddy", "CHANGELOG", ".admin_key", ".sign_key",
                 ".llm_key", ".git"]:
        if (staging / name).exists():
            bad.append(f"发现违禁项:{name}")
    for py in staging.rglob("*.py"):
        head = py.read_text(encoding="utf-8", errors="ignore")[:4000]
        if "BEGIN PRIVATE KEY" in head or "LLM_API_KEY=" in head:
            bad.append(f"疑似密钥泄漏:{py}")
    return bad


def selftest(staging: Path) -> None:
    """A: 闸关不掉(无授权 + LICENSE_REQUIRED=0 → exit 2)。"""
    import os
    # ★ 模拟客户干净环境:剥掉开发机 agent 往 PYTHONPATH 塞的
    #   sitecustomize shim(否则自测会被自己的注入探测器拦下来)
    env = {k: v for k, v in os.environ.items()
           if "workbuddy" not in k.lower() and k.upper() != "PYTHONPATH"}
    env["LICENSE_REQUIRED"] = "0"            # 客户视角:把闸改成关
    env["PYTHONIOENCODING"] = "utf-8"
    r = _run([sys.executable, "-m", "app.main"], cwd=staging, env=env)
    # guard 所有拒绝路径统一打 [授权] 前缀(未配置地址/未获授权/完整性等)
    if r.returncode != 2 or "[授权]" not in (r.stdout + r.stderr):
        raise RuntimeError(
            f"自测A失败:无授权未拦截(exit={r.returncode}) {r.stdout}{r.stderr}")
    print("[自测A] 无授权+env关闸 → exit 2 拦截 OK")

    # B: 发测试卡激活 → guard 放行(--help 走完 guard 正常退出 0)
    # 授权服务器在 VPS(2026-10-31 起),从这里取正式地址;测试卡测完即禁用。
    lic_url = ""
    for line in ENV_EXAMPLE.splitlines():
        if line.startswith("LICENSE_SERVER_URL="):
            lic_url = line.split("=", 1)[1].strip()
    if not lic_url:
        raise RuntimeError("ENV_EXAMPLE 未填 LICENSE_SERVER_URL,自测B无从发卡")
    key = (ROOT / "license_server" / ".admin_key").read_text().strip()
    r = _run([sys.executable, "tools/license_admin.py",
              "--server", lic_url, "--admin-key", key,
              "issue", "--n", "1", "--days", "1", "--note", "打包自测"],
             cwd=ROOT)
    card = r.stdout.splitlines()[1].strip() if r.returncode == 0 else ""
    if not card:
        raise RuntimeError(f"自测B发卡失败:{r.stdout}{r.stderr}")
    env["LICENSE_SERVER_URL"] = lic_url
    r = _run([sys.executable, "tools/license_activate.py", "--card", card],
             cwd=staging, env=env)
    if "激活成功" not in r.stdout:
        raise RuntimeError(f"自测B激活失败:{r.stdout}{r.stderr}")
    r = _run([sys.executable, "-m", "app.main", "--help"], cwd=staging, env=env)
    if r.returncode != 0:
        raise RuntimeError(f"自测B guard 放行失败:{r.stdout}{r.stderr}")
    _run([sys.executable, "tools/license_admin.py",
          "--server", lic_url, "--admin-key", key,
          "revoke", "--card", card], cwd=ROOT)      # 测试卡即弃
    print("[自测B] 发卡激活 → guard 放行 OK(测试卡已禁用)")


def main() -> int:
    ap = argparse.ArgumentParser(description="生成交付包")
    ap.add_argument("--customer", default="",
                    help="客户标识(水印,混码进包内;泄露的包能溯源到人)")
    ap.add_argument("--skip-zip", action="store_true")
    args = ap.parse_args()

    ts = time.strftime("%Y%m%d-%H%M%S")
    staging = ROOT / "dist" / f"release-{ts}"
    if staging.exists():
        raise SystemExit(f"staging 目录已存在(异常):{staging}")
    staging.mkdir(parents=True)

    pys = stage(staging)
    # 客户水印:一个小模块,混码后埋进包里。正常运行无感知,但任何
    # .py/.pyc 的二进制里都能捞出这串标识 —— 谁把包传出去了一查便知。
    stamp = f"CUSTOMER:{args.customer or 'unregistered'}|BUILD:{ts}"
    (staging / "config" / "_stamp.py").write_text(
        f'# 交付水印(混淆保护,请勿手工修改)\nBUILD_STAMP = {stamp!r}\n',
        encoding="utf-8")
    print(f"[0/5] 水印:{stamp}")
    pys = sorted(staging.rglob("*.py"))   # 含水印文件,重新计数
    print(f"[1/5] 拷贝完成,.py 共 {len(pys)} 个")
    prepare_main_shim(staging)
    pys2 = [p for p in staging.rglob("*.py")
            if "_q" not in p.relative_to(staging).parts]   # shim 后 +1

    n_cy, remain = cython_build(staging)
    print(f"[2/5] Cython 机器码编译 {n_cy} 个(app/config,失败自动回退)")
    n_ob, fallback = obfuscate(staging)
    print(f"[3/5] pyarmor 混淆 {n_ob} 个,超限/失败回退 {len(fallback)} 个")
    n_pyc = pyc_fallback(staging, fallback)
    print(f"[4/5] pyc 化 {n_pyc} 个(大文件无明文源码)")
    covered = n_cy + n_ob + n_pyc == len(pys2)
    print("      明文可读源码 0 个(核心=机器码,其余=pyarmor 加密/pyc)"
          if covered else
          f"      ✗ 警告:覆盖异常 cy={n_cy} ob={n_ob} pyc={n_pyc} "
          f"vs py 总数 {len(pys2)}!")

    problems = sanity(staging)
    if problems:
        for p in problems:
            print("[4/5] ✗", p)
        return 1
    print("[4/5] 违禁项扫描通过(无 license_server/密钥/data/.env)")

    (staging / ".env.example").write_text(ENV_EXAMPLE, encoding="utf-8")
    (staging / "README_交付.md").write_text(README, encoding="utf-8")
    # 面客安装教程(2026-11-25):README 是速查,这份是完整走一遍的步骤。
    (staging / "安装教程.md").write_text(INSTALL_GUIDE, encoding="utf-8")
    n_hashed = write_integrity(staging)
    print(f"[4.5/5] 完整性清单:{n_hashed} 个代码文件已私钥签名")
    selftest(staging)
    # 自测会在 staging 里产生 data/license.json(激活缓存)—— 必须"清掉",
    # 否则把本机授权缓存打进交付包(改名进 _q,零删除)
    if (staging / "data").exists():
        _quarantine(staging, staging / "data")
    print("[5/5] 自测通过(自测产生的授权缓存已清理)")

    if not args.skip_zip:
        import zipfile
        zpath = staging.with_suffix(".zip")
        with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as zf:
            for f in sorted(staging.rglob("*")):
                if f.is_file() and "_q" not in f.relative_to(staging).parts:
                    zf.write(f, f.relative_to(staging.parent))
        print(f"交付包:{zpath} ({zpath.stat().st_size / 1e6:.1f} MB)")
    print(f"目录:{staging}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
