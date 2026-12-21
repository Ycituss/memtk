#!/usr/bin/env python3
"""把 memtk 打成一个可上传的更新包（Windows / Linux 都能跑，只用标准库）。

    python deploy/pack.py                      # 版本号读 VERSION 文件
    python deploy/pack.py --version 1.0.1      # 临时指定版本号（不改 VERSION）
    python deploy/pack.py --note "修了白饭归零"

产物：
    dist/memtk-<version>.tar.gz
    dist/memtk-<version>.tar.gz.sha256

包里只有「跑起来需要的东西」：根目录的 *.py、VERSION，以及 deploy/ 下的脚本。
数据库、备份、__pycache__ 一律不进包——那玩意儿几百 MB，而且服务器上有自己的一份。

两个 Windows 特有的坑，这里都顺手处理了：
  1. .sh 的行尾会把 CRLF 写成 LF。不处理的话上传后 bash 会报
     「/usr/bin/env: 'bash\\r': No such file or directory」。
  2. Windows 没有可执行位，包里 .sh 的权限会变成 644。这里显式写 755。
"""

from __future__ import annotations

import argparse
import hashlib
import io
import os
import sys
import tarfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DIST = ROOT / "dist"

# 进包的扩展名（deploy/ 下按同样规则筛）
CODE_EXT = {".py"}
# .py 也算文本：Windows 上的编辑器（和某些 AI 编辑工具）默认会写成 CRLF，
# 而 .gitattributes 已经把仓库锁成 LF。不在这里转一次，包里的 .py 就会带着
# CRLF 上服务器——Python 能跑，但和仓库内容不一致，以后 diff 全是假改动。
TEXT_EXT = {".sh", ".md", ".json", ".yml", ".yaml", ".txt", ".example", ".py"}

SKIP_DIRS = {"__pycache__", ".git", ".workbuddy", "dist", "venv", ".venv", "__MACOSX"}
SKIP_SUFFIX = {".db", ".db-wal", ".db-shm", ".pyc", ".log", ".bak"}
# 1Panel 的地址和密钥只留在本机，绝不能进包（包会传到服务器）
SKIP_NAMES = {"1panel.json"}


def read_version(explicit: str | None) -> str:
    if explicit:
        return explicit.strip()
    f = ROOT / "VERSION"
    if not f.exists():
        sys.exit("找不到 VERSION 文件。先建一个，内容只有一行版本号，例如 1.0.0")
    v = f.read_text(encoding="utf-8").strip().splitlines()
    if not v or not v[0].strip():
        sys.exit("VERSION 文件是空的。")
    return v[0].strip()


def collect() -> list[Path]:
    """列出要进包的文件，路径相对项目根。"""
    out: list[Path] = []
    for p in sorted(ROOT.glob("*.py")):
        if p.is_file() and p.suffix in CODE_EXT:
            out.append(p)
    if (ROOT / "VERSION").exists():
        out.append(ROOT / "VERSION")

    # 表情包的数据文件。它们是运行时要读的（meme_pack 启动时加载），
    # 不是文档，所以必须进包——漏了的话链路会静默降级成「只有 36 张」。
    # release_notes.json 给私聊 #版本 看「最近几次更新了什么新功能」，
    # 是运行时要读的数据文件，跟表情包数据一样必须进包——漏了的话
    # #版本 只能显示 update_history 里的「更新完成」，看不到功能简介。
    # meme_blocklist.txt 是要下发到数据卷 memes/blocked.txt 的全量屏蔽名单，
    # 由 update.sh 在部署阶段写入（rsync 不碰数据卷，只能靠脚本带过去）。
    for name in ("meme_catalog.txt", "meme_story.json", "glyphs.z",
                 "release_notes.json", "meme_blocklist.txt"):
        p = ROOT / name
        if p.exists():
            out.append(p)

    dep = ROOT / "deploy"
    if dep.is_dir():
        for p in sorted(dep.rglob("*")):
            if not p.is_file():
                continue
            if any(part in SKIP_DIRS for part in p.relative_to(ROOT).parts):
                continue
            if p.suffix in SKIP_SUFFIX or p.name.endswith(".sha256"):
                continue
            if p.name in SKIP_NAMES:
                continue
            out.append(p)
    return out


def payload(p: Path) -> bytes:
    """读出内容，文本类统一成 LF。"""
    raw = p.read_bytes()
    if p.suffix in TEXT_EXT or p.name == "VERSION":
        raw = raw.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    return raw


def main() -> int:
    ap = argparse.ArgumentParser(description="打 memtk 更新包")
    ap.add_argument("--version", help="覆盖 VERSION 文件里的版本号")
    ap.add_argument("--note", default="", help="写进包注释，方便以后对账")
    a = ap.parse_args()

    ver = read_version(a.version)
    files = collect()
    if not files:
        sys.exit("没找到任何要打包的文件，检查一下是不是在项目根目录跑的。")

    DIST.mkdir(exist_ok=True)
    name = f"memtk-{ver}.tar.gz"
    out = DIST / name

    # mtime 千万不能用固定值（原来写的 0）。两个地方靠它判断「文件变没变」：
    #   1) rsync 的快速检查是「大小 + mtime」，VERSION 这种 1.0.5 → 1.0.8
    #      字节数完全相同的文件会被判成未修改，直接跳过传输，
    #      表现是「代码更新了、版本号不动」；
    #   2) Python 的 pyc 失效判断也是「源文件 mtime + 大小」，恒定 mtime 会让
    #      容器继续加载旧字节码。
    # 所以默认写构建时刻；确实需要「同样输入打两次包 sha 一致」时再显式设
    # SOURCE_DATE_EPOCH=<unix 秒>，把可复现性变成一次性选择。
    stamp = int(os.environ.get("SOURCE_DATE_EPOCH") or time.time())
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for p in files:
            rel = p.relative_to(ROOT).as_posix()
            data = payload(p)
            info = tarfile.TarInfo(rel)
            info.size = len(data)
            info.mtime = stamp
            info.mode = 0o755 if p.suffix == ".sh" else 0o644
            info.uname = info.gname = "root"
            tar.addfile(info, io.BytesIO(data))
        if a.note:
            note = f"# {a.note}\n".encode("utf-8")
            info = tarfile.TarInfo("NOTE")
            info.size, info.mtime, info.mode = len(note), stamp, 0o644
            tar.addfile(info, io.BytesIO(note))

    import gzip

    with open(out, "wb") as f, gzip.GzipFile(
        filename="", mode="wb", fileobj=f, mtime=0
    ) as gz:
        gz.write(buf.getvalue())

    digest = hashlib.sha256(out.read_bytes()).hexdigest()
    # newline="\n" 不能省：Windows 上 write_text 会把 \n 翻成 \r\n，服务器
    # sha256sum -c 读到的文件名就带着 \r，报「'memtk-x.tar.gz'$'\r': No such
    # file or directory」，看着像包坏了，其实是行尾。GNU coreutils 的
    # --check 不做行尾容错。
    with open(DIST / (name + ".sha256"), "w", encoding="utf-8", newline="\n") as f:
        f.write(f"{digest}  {name}\n")

    size = out.stat().st_size
    print(f"版本   {ver}")
    print(f"文件   {out}")
    print(f"大小   {size/1024:.1f} KB / {len(files)} 个文件")
    print(f"sha256 {digest}")
    print()
    print("服务器更新：自动触发，无需手动执行")
    print(f"  # 包已传到 /tmp/memtk，自动选版本号最高的（本次 {name}）")
    print()

    # 配置填好后自动传到服务器 /tmp/memtk；包和 .sha256 一起传，服务器那边能直接
    # sha256sum -c 校验。上传成功后自动触发更新（写信箱请求，cron 领走执行），
    # 不再需要 QQ 私聊 #更新。没填配置、传失败、触发失败都不影响本地打包本身。
    import subprocess
    up = ROOT / "deploy" / "upload_1panel.py"
    uploaded = False
    if up.exists():
        r = subprocess.run([sys.executable, str(up), str(out),
                            str(DIST / (name + ".sha256"))],
                           capture_output=True, text=True,
                           encoding="utf-8", errors="replace")
        if r.stdout.strip():
            print(r.stdout.rstrip())
        if r.returncode:
            print("  [pack] 上传失败，包已在本地：" + (r.stderr or "").strip()[:200])
        else:
            uploaded = "已上传到" in (r.stdout or "")
    # 上传成功后自动触发（--trigger 只写信箱文件，不直接执行更新，安全可重试）
    trig = ROOT / "deploy" / "setup_update_bridge.py"
    if uploaded and trig.exists():
        t = subprocess.run([sys.executable, str(trig), "--trigger"],
                           capture_output=True, text=True,
                           encoding="utf-8", errors="replace")
        if t.stdout.strip():
            print(t.stdout.rstrip())
        elif t.returncode:
            print("  [pack] 自动触发失败，可私聊 #更新 补触发：" + (t.stderr or "").strip()[:160])
    print("（首次部署用 bootstrap.sh，见 deploy/DEPLOY.md）")

    # 先把 README 树图段的版本号改到本次版本（纯本地文件改动），
    # 这样下面的 github_sync 提交时就能把它一起带上，不会出现 README 慢一拍。
    pages = ROOT / "deploy" / "pages_sync.py"
    if pages.exists():
        try:
            r = subprocess.run([sys.executable, str(pages), "--version", ver,
                                "--readme-only"],
                               capture_output=True, text=True, timeout=60,
                               encoding="utf-8", errors="replace")
            if r.stdout.strip():
                print(r.stdout.rstrip())
        except Exception as e:
            print(f"  [pack] README 版本更新跳过：{type(e).__name__}: {str(e)[:120]}")

    # 发版同步到公开仓库：提交本地改动并推送。凭据读本机、不进仓库；
    # 失败只告警，绝不影响已经完成的打包与服务器更新主流程。
    sync = ROOT / "deploy" / "github_sync.py"
    if sync.exists():
        try:
            s = subprocess.run([sys.executable, str(sync), "--version", ver],
                               capture_output=True, text=True, timeout=600,
                               encoding="utf-8", errors="replace")
            if s.stdout.strip():
                print(s.stdout.rstrip())
            if s.returncode:
                print("  [pack] GitHub 同步未完成（不影响本次发版）："
                      + (s.stderr or "").strip()[:160])
        except Exception as e:
            print(f"  [pack] GitHub 同步跳过：{type(e).__name__}: {str(e)[:120]}")

    # 发版同步功能树图到个人站仓库（www.ycitus.cn/other/memtk/）。
    # README 版本行已在最前面 --readme-only 更新并随 github_sync 提交，
    # 这里只管树图文件。同样失败只告警，不影响打包与服务器更新。
    if pages.exists():
        try:
            p = subprocess.run([sys.executable, str(pages), "--version", ver],
                               capture_output=True, text=True, timeout=600,
                               encoding="utf-8", errors="replace")
            if p.stdout.strip():
                print(p.stdout.rstrip())
            if p.returncode:
                print("  [pack] 个人站树图同步未完成（不影响本次发版）："
                      + (p.stderr or "").strip()[:160])
        except Exception as e:
            print(f"  [pack] 个人站树图同步跳过：{type(e).__name__}: {str(e)[:120]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
