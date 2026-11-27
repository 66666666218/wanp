"""命令行冒烟测试(全离线, 不真跑任何命令)。

为什么要有这一层: `main.py` 是 1500 行的上帝模块, 30 个命令全挤在一个函数里,
**之前没有任何测试**。漏写一行 `p.set_defaults(fn=...)`、改参数名忘了改调用、
或者新增命令忘了注册, 都只会在用户敲下命令那一刻炸 AttributeError。

这里只验证"接线对不对", 不验证业务逻辑(业务各有专门测试):
  1. 所有命令都注册了;
  2. 每个子命令都能解析出自己的参数, 且解析结果带 `fn`;
  3. `fn` 是可调用的、确实存在于 main 模块;
  4. 关键命令的**位置参数/选项名不许悄悄改名** —— 改了用户脚本全废。
"""
from __future__ import annotations

import argparse

import pytest

import main

#: 命令 → 必填位置参数名(没有就空元组)
#: ★ 这张表是"对外契约": 改名/删除会让用户的历史命令失效, 只能加不能改。
COMMANDS: dict[str, tuple[str, ...]] = {
    "list": (),
    "run": (),
    "pick": ("id", "variant"),
    "push": ("id",),
    "push-pending": (),
    "nurture": (),
    "account": (),
    "status": (),
    "report": (),
    "memory": (),
    "stats": (),
    "rm": ("id",),
    "cron": (),
    "publish": (),
    "clean": (),
    "rescan": (),
    "decide": (),
    "ref": ("title",),
    "cover": ("id",),
    "cover-audit": (),
    "cover-fix": (),
    "image-fix": (),
    "burst": (),
    "cache": (),
    "check": (),
    "ip": (),
    "onboard": (),
    "source": (),
    "links": (),
    "mplogin": (),
    "mpadopt": (),
    "mpls": (),
    "mpimport": (),
    "mpimport-haoxu": (),
    "mpexport": (),
    "mpkeepalive": (),
    "login-sync": (),
    "login-watch": (),
    "mprenew-report": (),
    "cloud-license": (),
    "mprefresh-profile": (),
    "mpproxy": (),
    "mpidentity": (),
    "mpprobe": (),
    "mpdraft": ("html",),
    "mpdel": (),
    "mplist": (),
    "mpscan": (),
    "acctbackfill": (),
    "douyin": (),
    "heat": (),
    "trend": (),
}


#: 有位置参数的命令, 各给一个能解析的样例值(名字≠值, 分开维护才不容易混)
SAMPLE_POSITIONAL: dict[str, list[str]] = {
    "pick": ["1", "1"],
    "push": ["1"],
    "rm": ["1"],
    "mpdraft": ["outputs/demo.html"],
    "ref": ["2026工作计划Excel模板"],
    "cover": ["3373"],
}


def _subparsers() -> dict[str, argparse.ArgumentParser]:
    ap = main.build_parser()
    for a in ap._actions:
        if isinstance(a, argparse._SubParsersAction):
            return dict(a.choices)
    raise AssertionError("没有找到子命令解析器")


# ---------------------------------------------------------------- 注册完整性
def test_parser_builds():
    assert _subparsers(), "build_parser() 没构建出子命令"


def test_all_documented_commands_exist():
    """表里列的命令必须都在 —— 少了就是被误删了。"""
    got = set(_subparsers())
    missing = sorted(set(COMMANDS) - got)
    assert not missing, f"这些命令不见了: {missing}"


def test_no_undocumented_commands():
    """反过来: 新增命令必须同步进这张表, 否则说明没想清楚对外契约。"""
    got = set(_subparsers())
    extra = sorted(got - set(COMMANDS))
    assert not extra, f"这些命令没登记到 COMMANDS: {extra}"


def test_every_command_has_a_handler():
    """每个子命令都必须 set_defaults(fn=...)。

    ★ 这是最容易犯又最难发现的错: 解析器认命令, 一执行就
      AttributeError: 'Namespace' object has no attribute 'fn'。
    """
    broken = []
    for name, sp in _subparsers().items():
        fn = sp.get_default("fn")
        if fn is None:
            broken.append(f"{name}(没挂 fn)")
        elif not callable(fn):
            broken.append(f"{name}(fn 不可调用)")
        elif not getattr(fn, "__module__", "").startswith("main"):
            broken.append(f"{name}(fn 不在 main 里: {fn!r})")
    assert not broken, "命令接线有问题: " + ", ".join(broken)


def test_positional_args_keep_their_names():
    """位置参数改名 = 破坏用户已有脚本, 必须显式改测试才能过。"""
    wrong = []
    for name, want in COMMANDS.items():
        if not want:
            continue
        sp = _subparsers()[name]
        got = tuple(a.dest for a in sp._actions
                    if a.dest not in ("help",)
                    and not a.dest.startswith("-")
                    and not a.option_strings)
        if got != want:
            wrong.append(f"{name}: 期望 {want}, 实际 {got}")
    assert not wrong, "; ".join(wrong)


# ---------------------------------------------------------------- 能解析
@pytest.mark.parametrize("name", sorted(COMMANDS))
def test_command_parses_with_minimum_args(name):
    """用最小参数跑一遍解析 —— 能过说明必填项和默认值都是自洽的。"""
    argv = [name, *SAMPLE_POSITIONAL.get(name, [])]
    ap = main.build_parser()
    ns = ap.parse_args(argv)
    assert ns.cmd == name
    assert callable(getattr(ns, "fn", None))


def test_unknown_command_is_rejected():
    ap = main.build_parser()
    with pytest.raises(SystemExit):
        ap.parse_args(["no-such-command"])


def test_push_accepts_force_and_variant():
    """`push` 是最高频也最容易改坏的命令, 单独钉参数名。"""
    ns = main.build_parser().parse_args(
        ["push", "2039", "--variant", "5", "--account", "2", "--force"])
    assert (ns.id, ns.variant, ns.account, ns.force) == (2039, 5, 2, True)


def test_douyin_run_flag_semantics():
    """--run 是"真出稿 N 篇", 不给就只列候选。默认必须是 0(只列)。"""
    ns = main.build_parser().parse_args(["douyin"])
    assert ns.run == 0
    ns2 = main.build_parser().parse_args(["douyin", "--run", "2", "--account", "2"])
    assert (ns2.run, ns2.account) == (2, 2)


def test_trend_subaction_defaults_to_report():
    ns = main.build_parser().parse_args(["trend"])
    assert ns.trend_action == "report"
    with pytest.raises(SystemExit):
        main.build_parser().parse_args(["trend", "bogus"])
