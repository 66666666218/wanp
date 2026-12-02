# -*- coding: utf-8 -*-
"""把本仓库（qqqindao 项目）的最新提交同步到整合仓库 66666666218/wanp 的 qqqindao/ 子目录。

用法：
    python tools/sync_monorepo.py --dry-run   # 只看要合并什么
    python tools/sync_monorepo.py             # 真合并 + 推送

原理：整合仓库当初用 `git subtree add --prefix=qqqindao <本项目 main>` 接入，
其 merge 提交里记了 `git-subtree-split`（本项目的某个提交）。之后每次同步都在
镜像克隆里执行 `git subtree merge --prefix=qqqindao <本项目 main>` —— 以上次
split 为 base 做三方合并，再把镜像的 main 推回 GitHub。

认证走 SSH（HTTPS 在本机会被代理拦成 502）。镜像目录放在 .workbuddy/ 下
（已被 .gitignore 忽略），不会污染工作区。
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

REPO_URL = "git@github.com:66666666218/wanp.git"
PREFIX = "qqqindao"
ROOT = Path(__file__).resolve().parents[1]
MIRROR = ROOT / ".workbuddy" / "monorepo_mirror"


def _run(args: list[str], cwd: Path, check: bool = True) -> subprocess.CompletedProcess:
    env = dict(os.environ, GIT_SSH_COMMAND="ssh -o BatchMode=yes",
               GIT_TERMINAL_PROMPT="0")
    proc = subprocess.run(args, cwd=str(cwd), capture_output=True, env=env)
    if check and proc.returncode != 0:
        sys.stderr.write(proc.stdout.decode("utf-8", "replace"))
        sys.stderr.write(proc.stderr.decode("utf-8", "replace"))
        raise SystemExit(f"[FAIL] {' '.join(args)}")
    return proc


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="只合并到本地镜像，不推送")
    args = ap.parse_args()

    local_head = _run(["git", "rev-parse", "HEAD"], ROOT).stdout.decode().strip()
    local_branch = _run(["git", "rev-parse", "--abbrev-ref", "HEAD"], ROOT).stdout.decode().strip()
    print(f"本项目 {local_branch} @ {local_head[:10]}")

    if not (MIRROR / ".git").is_dir():
        print(f"首次同步：克隆整合仓库到 {MIRROR}")
        MIRROR.parent.mkdir(parents=True, exist_ok=True)
        _run(["git", "clone", REPO_URL, str(MIRROR)], ROOT)
    else:
        _run(["git", "fetch", "origin"], MIRROR)
    # 镜像克隆不带提交身份，创建 merge 提交前必须补上（幂等）
    _run(["git", "config", "user.name", "zhouwanpeng"], MIRROR)
    _run(["git", "config", "user.email", "2391957313@qq.com"], MIRROR)

    _run(["git", "checkout", "main"], MIRROR, check=False)
    _run(["git", "reset", "--hard", "origin/main"], MIRROR)

    # 上次同步到哪个提交：读最近一条 merge 提交结尾的 git-subtree-split
    last_msg = _run(["git", "log", "-1", "--format=%B"], MIRROR).stdout.decode("utf-8", "replace")
    for line in last_msg.splitlines():
        if line.startswith("git-subtree-split:"):
            if line.split(":", 1)[1].strip() == local_head:
                print("子目录已是最新，无需同步。")
                return 0

    # 把本项目 main 抓进镜像的一个临时分支，再子树合并
    _run(["git", "fetch", str(ROOT), f"{local_branch}:refs/heads/_sync_src"], MIRROR)
    before = _run(["git", "rev-parse", "HEAD"], MIRROR).stdout.decode().strip()

    proc = _run(
        ["git", "subtree", "merge", f"--prefix={PREFIX}", "_sync_src",
         "-m", f"chore: 同步 qqqindao {local_head[:10]}"],
        MIRROR, check=False,
    )
    if proc.returncode != 0:
        out = (proc.stdout + proc.stderr).decode("utf-8", "replace")
        if "already up to date" in out.lower() or "already up-to-date" in out.lower():
            print("子目录已是最新，无需同步。")
            return 0
        # 两边都会往 CHANGELOG 顶部插记录 ⇒ 这一处固定冲突，取同步源（本项目）版本。
        conflicts = _run(["git", "diff", "--name-only", "--diff-filter=U"], MIRROR).stdout.decode().split()
        if conflicts and all(c == f"{PREFIX}/CHANGELOG" for c in conflicts):
            print(f"CHANGELOG 冲突（{len(conflicts)} 处），取同步源版本继续合并")
            _run(["git", "checkout", "--theirs", "--", f"{PREFIX}/CHANGELOG"], MIRROR)
            _run(["git", "add", f"{PREFIX}/CHANGELOG"], MIRROR)
            _run(["git", "commit", "-q", "--no-edit"], MIRROR)
            # subtree 手工收尾时不会自动打 trailer，补上（下次运行的短路判断依赖它）
            _run(["git", "commit", "--amend", "-q", "-m",
                  f"chore: 同步 qqqindao {local_head[:10]}\n\n"
                  f"git-subtree-dir: {PREFIX}\n"
                  f"git-subtree-mainline: {before}\n"
                  f"git-subtree-split: {local_head}"], MIRROR)
        else:
            sys.stderr.write(out)
            if conflicts:
                sys.stderr.write(f"未自动处理的冲突文件：{conflicts}\n")
            return 1

    after = _run(["git", "rev-parse", "HEAD"], MIRROR).stdout.decode().strip()
    changed = _run(["git", "diff", "--stat", before, after], MIRROR).stdout.decode("utf-8", "replace")
    print(changed or "（内容无变化，仅记录合并）")

    if args.dry_run:
        print(f"--dry-run：不推送（镜像 HEAD {after[:10]}" + "）")
        return 0

    _run(["git", "push", "origin", "main"], MIRROR)
    print(f"[PASS] 已推送整合仓库 {after[:10]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
