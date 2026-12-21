#!/usr/bin/env python3
"""发版后把本仓库同步到 GitHub（Ycituss/memtk，公开仓库）。

只用标准库。凭据从本机凭据文件读，绝不进仓库、绝不打印。

    python deploy/github_sync.py                 # 提交所有改动并推送
    python deploy/github_sync.py --no-commit     # 只推已有的 commit，不提交
    python deploy/github_sync.py --version 1.28.0

由 deploy/pack.py 在打包上传成功后自动调用；也可单独跑。

为什么逐 commit 推：本机走 7890 代理，一次性推多个 commit（约 10MB）会被
代理以 HTTP 408 掐断；逐个推稳定。远端已是最新时什么也不做。

凭据定位（都不会被提交）：
  · GH_TOKEN 环境变量（最高优先）
  · GITHUB_HOME/credentials/github.token（默认 C:/Ycitus/git/MyGit）
token 只出现在临时拼出的 push URL 里，不写进 .git/config，不落盘。
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REPO_URL = "https://github.com/Ycituss/memtk.git"
BRANCH = "main"
DEFAULT_TOKEN = Path(os.environ.get(
    "GITHUB_HOME", r"C:/Ycitus/git/MyGit")) / "credentials" / "github.token"
PUSH_RETRIES = 3


def run(args: list[str], *, check: bool = True, env: dict | None = None):
    """在仓库根目录跑 git；返回 CompletedProcess。"""
    return subprocess.run(args, cwd=str(ROOT), env=env, capture_output=True,
                          text=True, encoding="utf-8", errors="replace",
                          check=check)


def token() -> str:
    """取 GitHub token：环境变量优先，其次本机凭据文件。"""
    t = (os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or "").strip()
    if t:
        return t
    if DEFAULT_TOKEN.exists():
        return DEFAULT_TOKEN.read_text(encoding="utf-8").strip()
    return ""


def push_url(tok: str) -> str:
    """把 token 拼进 URL（仅内存里，不落盘、不打印）。"""
    return REPO_URL.replace("https://", f"https://x-access-token:{tok}@")


def ensure_remote() -> None:
    """没有 origin 就设一个；有但不是本仓库就告警（不擅自改）。"""
    r = run(["git", "remote", "get-url", "origin"], check=False)
    if r.returncode == 0 and "Ycituss/memtk" in (r.stdout or ""):
        return
    if r.returncode == 0:
        print(f"  [github] origin 指向别处（{r.stdout.strip()}），跳过同步")
        raise SystemExit(0)
    run(["git", "remote", "add", "origin", REPO_URL])


def remote_head(url: str) -> str:
    r = run(["git", "ls-remote", url, f"refs/heads/{BRANCH}"], check=False)
    if r.returncode:
        return ""
    return r.stdout.split()[0].strip() if r.stdout.strip() else ""


def local_head() -> str:
    return run(["git", "rev-parse", "HEAD"]).stdout.strip()


def commit_pending(version: str) -> bool:
    """有改动就提交，返回是否产生了新提交。"""
    # diff --quiet 返回 0 表示无差异、非 0 表示有差异
    staged = run(["git", "diff", "--quiet", "--cached"], check=False).returncode != 0
    wt = run(["git", "diff", "--quiet"], check=False).returncode != 0
    untracked = run(["git", "ls-files", "--others", "--exclude-standard"]).stdout.strip()
    if not (staged or wt or untracked):
        return False
    run(["git", "add", "-A"])
    msg = f"chore(release): 发版同步 {version} — {time.strftime('%Y-%m-%d %H:%M')}"
    run(["git", "commit", "-m", msg])
    return True


def push_commits(url: str, since: str) -> bool:
    """把 since..HEAD 之间的 commit 逐个推上去，带重试。"""
    if not since:
        todo = run(["git", "rev-list", "HEAD"]).stdout.split()
    else:
        todo = run(["git", "rev-list", f"{since}..HEAD"]).stdout.split()
    if not todo:
        return True
    # rev-list 是新→旧，反转为旧→新
    for c in reversed(todo):
        ok = False
        for attempt in range(1, PUSH_RETRIES + 1):
            r = run(["git", "-c", "http.version=HTTP/1.1",
                     "-c", "pack.windowMemory=16m",
                     "push", url, f"{c}:refs/heads/{BRANCH}"], check=False)
            if r.returncode == 0:
                ok = True
                break
            if attempt < PUSH_RETRIES:
                time.sleep(2 * attempt)
        if not ok:
            print(f"  [github] 推送 {c[:7]} 失败（重试 {PUSH_RETRIES} 次），停止")
            return False
    return True


def main() -> int:
    ap = argparse.ArgumentParser(description="发版同步到 GitHub")
    ap.add_argument("--version", help="版本号（用于提交信息）")
    ap.add_argument("--no-commit", action="store_true", help="只推已有 commit")
    a = ap.parse_args()

    # 必须在 git 仓库里
    if run(["git", "rev-parse", "--is-inside-work-tree"], check=False).returncode:
        print("  [github] 不是 git 仓库，跳过同步")
        return 0

    tk = token()
    if not tk:
        print("  [github] 找不到凭据（GH_TOKEN 或 ~/.workbuddy 凭据文件），跳过同步")
        return 0

    try:
        ensure_remote()
        ver = a.version or (ROOT / "VERSION").read_text(encoding="utf-8").strip()
        if not a.no_commit:
            if commit_pending(ver):
                print(f"  [github] 已提交本地改动（v{ver}）")
        url = push_url(tk)
        head = remote_head(url)
        if head == local_head():
            print("  [github] 已是最新，无需推送")
            return 0
        if push_commits(url, head):
            print(f"  [github] 已同步到 {REPO_URL}（{BRANCH}）")
            return 0
        print("  [github] 同步未完成，可稍后手动重跑本脚本")
        return 1
    except Exception as e:  # 同步失败绝不影响发版主流程
        print(f"  [github] 同步异常：{type(e).__name__}: {str(e)[:160]}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
