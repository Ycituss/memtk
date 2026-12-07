# -*- coding: utf-8 -*-
"""把一段文字排成一张 PNG 卡片——不依赖任何第三方库。

为什么不用 Pillow：这个机器人跑在 python:3.11-slim 里，编排文件明确写了
「不加任何 pip 依赖」，镜像里既没有 Pillow 也没有中文字体。为了发一张菜价图
去装 30MB 的依赖、再往镜像里塞字体，代价比这个功能本身大得多。

做法是把字体「预先烤成位图」：
  · 构建阶段（开发机）用 Noto Sans SC（SIL OFL，可再分发）生成
    `glyphs.z`：3850 个字（ASCII + GB2312 一级字库）的 32px 灰度位图，
    每像素 4 bit（16 级灰度），连同每个字的步进宽度一起 zlib 压缩。
  · 运行阶段只做两件事：zlib 解压、把位图逐像素混到画布上，然后手写 PNG。

所以这里没有字体解析、没有抗锯齿算法，只有一个查表和混色。代价是字号固定
（32px）——对「一张价目表」够用；要更大就画两遍做出加粗效果。
"""

from __future__ import annotations

import os
import struct
import zlib

CELL = 32          # 字模格子（px）
BASE = 25          # 基线在格子里的 y
CHAR_RE = None

_FONT = {"atlas": None, "adv": None, "bits": None, "index": None}


def _chars() -> list[str]:
    """字库里的字符顺序。必须和构建脚本完全一致，否则每个字都会错位。

    构建脚本按「ASCII 0x20~0x7E，然后 GB2312 一级字库 0xB0~0xD7」生成，
    这里用同一套规则重建这个列表，省得再存一份字符表。
    """
    out = [chr(c) for c in range(0x20, 0x7F)]
    for hi in range(0xB0, 0xD8):
        for lo in range(0xA1, 0xFF):
            try:
                ch = bytes([hi, lo]).decode("gb2312")
            except UnicodeDecodeError:
                continue
            if ch not in out:
                out.append(ch)
    return out


def _load() -> bool:
    if _FONT["atlas"] is not None:
        return True
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "glyphs.z")
    try:
        with open(path, "rb") as f:
            raw = zlib.decompress(f.read())
    except (OSError, zlib.error) as e:
        print(f"[card] 读不到字模 {path}（{e}），只能发文字")
        return False
    chars = _chars()
    n = len(chars)
    adv = raw[:n]
    bits = raw[n:]
    _FONT.update(atlas=len(raw), adv=adv, bits=bits,
                 index={c: i for i, c in enumerate(chars)})
    return True


def has_glyphs(text: str) -> bool:
    """字库认不认识这句话。有生僻字就退回发文字——缺字画出来是一排空白，
    比不发图更糟。"""
    if not _load():
        return False
    idx = _FONT["index"]
    return all(ch in idx for ch in text if ch not in "\r\n")


# ── 画布 ────────────────────────────────────────────────
class Canvas:
    """一块 RGB 画布。像素用 bytearray 存，主色是「浅底深字」，所以不做 alpha。"""

    def __init__(self, w: int, h: int, bg=(250, 249, 245)):
        self.w, self.h = int(w), int(h)
        self.buf = bytearray(bytes(bg) * (self.w * self.h))

    def fill(self, x: int, y: int, w: int, h: int, color) -> None:
        x0, y0 = max(0, x), max(0, y)
        x1, y1 = min(self.w, x + w), min(self.h, y + h)
        if x1 <= x0 or y1 <= y0:
            return
        row = bytes(color) * (x1 - x0)
        for yy in range(y0, y1):
            off = (yy * self.w + x0) * 3
            self.buf[off:off + len(row)] = row

    def text(self, x: int, baseline: int, s: str, color=(36, 36, 39),
             bold: bool = False) -> int:
        """在 (x, baseline) 写字，返回结尾的 x。bold 是「画两遍错开 1px」，
        没有真加粗字重可用，但在这个字号上够看。"""
        if not _load() or not s:
            return x
        adv, bits, idx = _FONT["adv"], _FONT["bits"], _FONT["index"]
        half = CELL // 2
        cur = x
        for ch in s:
            if ch == "\n":
                continue
            i = idx.get(ch)
            if i is None:
                cur += CELL // 2
                continue
            base = i * (CELL * half)
            top = baseline - BASE
            for gy in range(CELL):
                yy = top + gy
                if yy < 0 or yy >= self.h:
                    continue
                rowoff = base + gy * half
                for gx in range(0, CELL, 2):
                    v = bits[rowoff + gx // 2]
                    for k, a in ((gx, v >> 4), (gx + 1, v & 0x0F)):
                        if not a:
                            continue
                        px = cur + k
                        if px < 0 or px >= self.w:
                            continue
                        o = (yy * self.w + px) * 3
                        buf = self.buf
                        if a == 15:
                            buf[o:o + 3] = bytes(color)
                        else:
                            m = a / 15.0
                            buf[o] = int(buf[o] * (1 - m) + color[0] * m)
                            buf[o + 1] = int(buf[o + 1] * (1 - m) + color[1] * m)
                            buf[o + 2] = int(buf[o + 2] * (1 - m) + color[2] * m)
            cur += adv[i]
        if bold:
            return self.text(x + 1, baseline, s, color, False)
        return cur

    def width(self, s: str) -> int:
        if not _load():
            return 0
        adv, idx = _FONT["adv"], _FONT["index"]
        return sum(adv[idx[c]] for c in s if c in idx)

    def png(self) -> bytes:
        """手写 PNG：IHDR + 单块 IDAT（filter 0）+ IEND。"""
        raw = bytearray()
        stride = self.w * 3
        for y in range(self.h):
            raw.append(0)
            raw += self.buf[y * stride:(y + 1) * stride]

        def chunk(tag: bytes, data: bytes) -> bytes:
            return (struct.pack(">I", len(data)) + tag + data
                    + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

        ihdr = struct.pack(">IIBBBBB", self.w, self.h, 8, 2, 0, 0, 0)
        return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
                + chunk(b"IDAT", zlib.compress(bytes(raw), 9)) + chunk(b"IEND", b""))
