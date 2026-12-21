#!/usr/bin/env python3
"""发版后把功能树图同步到个人站仓库（Ycituss/Ycituss.github.io）。

做两件事：
  1. 把 docs/memtk-功能树图.html 复制到 Pages 仓库的 other/memtk/index.html
     （线上地址 https://www.ycitus.cn/other/memtk/）
  2. 把 memtk 仓库 README.md 里 memtk-tree 标记块中的「当前版本」改成新版本号

只改树图文件和 README 版本行，不碰 Pages 仓库的其它内容。提交前先
git pull --ff-only 到最新，避免覆盖别人在个人站上的改动；有改动才提交，
逐 commit push（本机 7890 代理一次性推大仓库会 408，Pages 仓库 .git 有 249M）。
凭据从本机凭据文件读，绝不进仓库、绝不打印。失败只告警，不影响发版主流程。

    python deploy/pages_sync.py                 # 用 VERSION 里的版本
    python deploy/pages_sync.py --version 1.29.0
    python deploy/pages_sync.py --dry-run        # 只检查、不提交不推送

由 deploy/pack.py 在 github_sync 之后自动调用；也可单独跑。
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent                                   # memtk 仓库根
TREE_SRC = ROOT.parent / "docs" / "memtk-功能树图.html"
README = ROOT / "README.md"

PAGES = Path(os.environ.get("PAGES_REPO", r"C:/Ycitus/git/Ycituss.github.io"))
PAGES_TREE = PAGES / "other" / "memtk" / "index.html"
REPO_URL = "https://github.com/Ycituss/Ycituss.github.io.git"
BRANCH = "main"
DEFAULT_TOKEN = Path(os.environ.get(
    "GITHUB_HOME", r"C:/Ycitus/git/MyGit")) / "credentials" / "github.token"
PUSH_RETRIES = 3

START = "<!-- memtk-tree:start -->"
END = "<!-- memtk-tree:end -->"


def run(args: list[str], *, cwd: Path, check: bool = True):
    return subprocess.run(args, cwd=str(cwd), capture_output=True, text=True,
                          encoding="utf-8", errors="replace", check=check)


def token() -> str:
    t = (os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or "").strip()
    if t:
        return t
    if DEFAULT_TOKEN.exists():
        return DEFAULT_TOKEN.read_text(encoding="utf-8").strip()
    return ""


def push_url(tok: str) -> str:
    return REPO_URL.replace("https://", f"https://x-access-token:{tok}@")


def update_readme_version(ver: str) -> bool:
    """改 README 标记块里的「当前版本」行，返回是否改动。"""
    if not README.exists():
        return False
    s = README.read_text(encoding="utf-8")
    m = re.search(re.escape(START) + r"(.*?)" + re.escape(END), s, re.S)
    if not m:
        print("  [pages] README 没有 memtk-tree 标记块，跳过版本更新")
        return False
    block = m.group(1)
    new_block = re.sub(r"(- \*\*当前版本\*\*：)[^\n]+", rf"\g<1>{ver}", block)
    if new_block == block:
        return False
    README.write_text(s[:m.start(1)] + new_block + s[m.end(1):], encoding="utf-8")
    return True


def sync_tree() -> bool:
    """复制树图到 Pages 仓库，返回是否改动。"""
    if not TREE_SRC.exists():
        print(f"  [pages] 找不到树图源文件：{TREE_SRC}")
        return False
    PAGES_TREE.parent.mkdir(parents=True, exist_ok=True)
    src_hash = __import__("hashlib").sha256(TREE_SRC.read_bytes()).hexdigest()
    dst_hash = (__import__("hashlib").sha256(PAGES_TREE.read_bytes()).hexdigest()
                if PAGES_TREE.exists() else "")
    if src_hash == dst_hash:
        return False
    shutil.copyfile(TREE_SRC, PAGES_TREE)
    return True


def pages_changed() -> bool:
    if run(["git", "diff", "--quiet"], cwd=PAGES, check=False).returncode != 0:
        return True
    if run(["git", "diff", "--quiet", "--cached"], cwd=PAGES, check=False).returncode != 0:
        return True
    return bool(run(["git", "ls-files", "--others", "--exclude-standard"],
                    cwd=PAGES, check=False).stdout.strip())


def remote_head(url: str) -> str:
    r = run(["git", "ls-remote", url, f"refs/heads/{BRANCH}"], cwd=PAGES, check=False)
    if r.returncode or not r.stdout.strip():
        return ""
    return r.stdout.split()[0].strip()


def local_head() -> str:
    return run(["git", "rev-parse", "HEAD"], cwd=PAGES).stdout.strip()


def push_commits(url: str, since: str) -> bool:
    revs = run(["git", "rev-list", f"{since}..HEAD" if since else "HEAD"],
               cwd=PAGES).stdout.split()
    for c in reversed(revs):
        ok = False
        for attempt in range(1, PUSH_RETRIES + 1):
            r = run(["git", "-c", "http.version=HTTP/1.1",
                     "-c", "pack.windowMemory=16m",
                     "push", url, f"{c}:refs/heads/{BRANCH}"],
                    cwd=PAGES, check=False)
            if r.returncode == 0:
                ok = True
                break
            if attempt < PUSH_RETRIES:
                time.sleep(2 * attempt)
        if not ok:
            print(f"  [pages] 推送 {c[:7]} 失败，停止")
            return False
    return True


def main() -> int:
    ap = argparse.ArgumentParser(description="同步功能树图到个人站仓库")
    ap.add_argument("--version", help="版本号（写进 README 标记块）")
    ap.add_argument("--dry-run", action="store_true", help="只检查、不提交不推送")
    ap.add_argument("--readme-only", action="store_true",
                    help="只更新 memtk README 的版本行，不碰树图不推送（供 github_sync 之前调用）")
    a = ap.parse_args()

    ver = a.version or (ROOT / "VERSION").read_text(encoding="utf-8").strip()

    if a.readme_only:
        try:
            changed = update_readme_version(ver)
            print(f"  [pages] README 版本行：{'已更新' if changed else '已是最新'}（v{ver}）")
        except Exception as e:
            print(f"  [pages] README 版本更新异常：{type(e).__name__}: {str(e)[:120]}")
        return 0

    if not PAGES.exists():
        print(f"  [pages] 找不到 Pages 仓库：{PAGES}，跳过")
        return 0

    try:
        tree_changed = sync_tree()
        readme_changed = update_readme_version(ver)
        if a.dry_run:
            print(f"  [pages] dry-run：树图改动={tree_changed} README改动={readme_changed}")
            return 0
        if not tree_changed and not readme_changed and not pages_changed():
            print("  [pages] 树图与 README 均已最新，无需同步")
            return 0

        # 先拉到最新，避免覆盖个人站上别人的改动
        pull = run(["git", "pull", "--ff-only", "origin", BRANCH],
                   cwd=PAGES, check=False)
        if pull.returncode:
            print(f"  [pages] pull 失败，跳过本次同步：{pull.stderr.strip()[:160]}")
            return 1
        # pull 可能带来远端新树图，重新比对一次
        tree_changed = sync_tree()

        if pages_changed():
            run(["git", "add", "-A"], cwd=PAGES)
            run(["git", "commit", "-m",
                 f"chore(memtk): 同步功能树图 v{ver} — {time.strftime('%Y-%m-%d %H:%M')}"],
                cwd=PAGES)

        tk = token()
        if not tk:
            print("  [pages] 找不到凭据，已提交到本地但未推送，可稍后手动 push")
            return 1
        url = push_url(tk)
        head = remote_head(url)
        if head == local_head():
            print("  [pages] 远端已是最新，无需推送")
            return 0
        if push_commits(url, head):
            print(f"  [pages] 已同步树图到 {REPO_URL}（{BRANCH}，v{ver}）")
            return 0
        print("  [pages] 推送未完成，可稍后手动重跑本脚本")
        return 1
    except Exception as e:  # 同步失败绝不影响发版主流程
        print(f"  [pages] 同步异常：{type(e).__name__}: {str(e)[:160]}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
