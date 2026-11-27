#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把 qq_chat.py 的 HTTP 收报口换成能读 chunked 请求体的版本。

背景：NapCat 的上报端不总带 Content-Length，有的版本用
Transfer-Encoding: chunked。老代码只看 Content-Length，于是读到 0 字节就把
整条事件丢掉——不报错、不打日志，表现为「POST 收到了但机器人完全不理人」。

本脚本幂等：已经打过就直接退出（退出码 0），不会重复插。
任何一处对不上就中止并保持文件原样（退出码 1）。

用法（服务器上，1Panel 终端）：
    python3 /opt/qqbot/deploy/patch_http_body.py
然后：
    docker restart qq-chat
"""
import pathlib
import shutil
import sys
import time

TARGET = pathlib.Path("/opt/qqbot/app/qq_chat.py")
HEAD = "class Handler(BaseHTTPRequestHandler):"
TAIL = "    def do_GET(self):"
MARK = "def _read_body(self)"

NEW = '''class Handler(BaseHTTPRequestHandler):
    bot: Bot = None

    def _read_body(self) -> bytes:
        """读请求体。

        不能只看 Content-Length：NapCat 的上报端是 Node 写的，有些版本
        req.write(body) 之后不设长度，改用 Transfer-Encoding: chunked。
        这时候 Content-Length 为空，按老写法会读到 0 字节、把整条事件悄悄
        丢掉——既不报错也不打印，最难查的一类。
        """
        if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
            chunks = []
            while True:
                line = self.rfile.readline(65536).strip()
                if not line:
                    break
                try:
                    size = int(line.split(b";")[0], 16)
                except ValueError:
                    break
                if size == 0:
                    self.rfile.readline(65536)      # 吃掉结尾的空行
                    break
                chunks.append(self.rfile.read(size))
                self.rfile.read(2)                  # 每块末尾的 CRLF
            return b"".join(chunks)
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n) if n else b""

    def do_POST(self):
        raw = self._read_body()
        # 必须先回包：NapCat 等超时会重推同一条事件
        self.send_response(204)
        self.end_headers()
        if not raw:
            # 空体也留一行。没有这行，「事件到了但内容是空的」完全查不出来
            print(f"  [http] POST {self.path} 空体"
                  f"（CL={self.headers.get('Content-Length')}"
                  f" TE={self.headers.get('Transfer-Encoding')}）")
            return
        try:
            ev = json.loads(raw.decode("utf-8", "replace"))
        except Exception as e:
            print(f"[warn] 事件解析失败: {e}｜原文 {raw[:200]!r}")
            return

        def brief(one: dict) -> str:
            parts = [str(one.get("post_type") or "?")]
            if one.get("message_type"):
                parts.append(str(one["message_type"]))
            for k, tag in (("group_id", "群"), ("user_id", "号"),
                           ("self_id", "我"), ("sub_type", "子")):
                if one.get(k) not in (None, ""):
                    parts.append(f"{tag}{one[k]}")
            return " ".join(parts)

        def note(one: dict):
            # 心跳每几秒一条，打出来只会把有用的行淹掉
            if one.get("post_type") != "meta_event":
                print(f"  [http] 事件 {brief(one)}")

        if isinstance(ev, list):
            for one in ev:
                if isinstance(one, dict):
                    note(one)
                    self.bot.submit(one)
        elif isinstance(ev, dict):
            note(ev)
            self.bot.submit(ev)

'''


def main() -> int:
    if not TARGET.exists():
        print(f"✗ 找不到 {TARGET}")
        return 1
    src = TARGET.read_text(encoding="utf-8")

    if MARK in src:
        print("→ 已经是新版（_read_body 已存在），不用再打")
        return 0

    i = src.find(HEAD)
    j = src.find(TAIL, i + 1) if i >= 0 else -1
    if i < 0 or j < 0:
        print("✗ 没找到 class Handler / def do_GET 边界，代码版本不符，已中止（文件未改动）")
        return 1

    old = src[i:j]
    if "do_POST" not in old:
        print("✗ 边界之间没有 do_POST，位置不对，已中止（文件未改动）")
        return 1

    bak = TARGET.with_suffix(f".py.bak_{time.strftime('%m%d-%H%M%S')}")
    shutil.copy2(TARGET, bak)

    out = src[:i] + NEW + src[j:]
    TARGET.write_text(out, encoding="utf-8")

    import ast
    try:
        ast.parse(out, str(TARGET))
    except SyntaxError as e:
        shutil.copy2(bak, TARGET)
        print(f"✗ 语法检查失败，已回滚：{e}")
        return 1

    print(f"✓ 已替换（{len(old.splitlines())} 行 → {len(NEW.splitlines())} 行）")
    print(f"  备份：{bak}")
    print("  下一步：docker restart qq-chat")
    return 0


if __name__ == "__main__":
    sys.exit(main())
