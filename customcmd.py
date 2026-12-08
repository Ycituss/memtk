# -*- coding: utf-8 -*-
"""自定义关键词 → 图片。

管理员自己往里加「说这个词就发这张图」，不需要改代码、不用重启。所以两块
东西都要落盘、都要能改：

  · 图片：内容哈希命名，存在 `<data>/custom/` 下（.webp/.png/.jpg/.gif 原样存，
    按魔法字节认格式——QQ 给的临时链接经常不带扩展名）；
  · 索引：`<data>/custom/index.json`，关键词 → {file, by, at, hits}。

为什么不用 CQ 码存原图 URL：那个 URL 带 rkey，几小时后就 403。存字节才是唯一
靠得住的做法（和表情包缓存同一个理由）。

关键词的几条硬规矩（都在 add() 里拦）：
  · 1~12 个字，不许有空格 / # / @（QQ 里这些字符会把一句话切碎）；
  · 不许撞内置指令（今日菜价、屏蔽、解除屏蔽…）——撞了以后那句话会被两套
    逻辑同时认领，先命中谁全靠代码顺序，这种 bug 极难查；
  · 同一个词重复加 = 覆盖（管理员想换图，直接再加一次就是），不另外发明命令。
"""

from __future__ import annotations

import hashlib
import json
import os
import time

# 魔法字节 → 扩展名。QQ 的图片链接经常没有扩展名，只能看字节。
MAGIC = (
    (b"\x89PNG\r\n\x1a\n", ".png"),
    (b"\xff\xd8\xff", ".jpg"),
    (b"GIF87a", ".gif"),
    (b"GIF89a", ".gif"),
    (b"RIFF", ".webp"),
)

RESERVED = {"今日菜价", "星布谷地今日菜价", "屏蔽", "解除屏蔽"}

KEY_MAX = 12

# 上限 4MB 而不是 8：发送时整张图要 base64 内联进 NapCat 的请求体，
# base64 会膨胀 1/3，8MB 的图就是 11MB 的 JSON，十有八九被上游拒掉，
# 而且失败的样子是「没发出去」，看不出是体积问题。
MAX_BYTES = 4 * 1024 * 1024

# 零宽字符。肉眼完全看不见，但会让「测试」变成「测试\u200b」——整句比较
# 就永远不相等。QQ 客户端复制粘贴、以及从网页带过来的文字经常夹这些。
# 归一时一律剔掉，不是只剔首尾：夹在字中间的零宽同样应该被无视，
# 因为「测\u200b试」和「测试」在屏幕上长得一模一样。
_ZW = "\u200b\u200c\u200d\u2060\ufeff"


def normalize(text: str) -> str:
    """去掉零宽字符和首尾空白。关键词入库和消息匹配共用这一份口径。

    两处必须用同一个函数：要是入库时留着零宽、匹配时又清掉（或者反过来），
    存进去的词就永远匹配不上，而界面上看到的字完全一样，没法排查。
    """
    t = text or ""
    for c in _ZW:
        t = t.replace(c, "")
    return t.strip()


def sniff_ext(data: bytes) -> str:
    for magic, ext in MAGIC:
        if data.startswith(magic):
            return ext
    return ""


def check_key(key: str, reserved: set | None = None) -> str:
    """返回错误说明，合法则返回空串。

    reserved 由调用方补：这里只列「一定会撞」的内置指令，管理命令那套动词
    （状态/设置/群…）在 bot_admin 里，模块之间不互相 import，所以由调用方传。
    """
    key = normalize(key)
    if not key:
        return "关键词不能为空"
    if len(key) > KEY_MAX:
        return f"关键词最多 {KEY_MAX} 个字"
    if any(c in key for c in " \t\r\n#＃@／/"):
        return "关键词里不能有空格、#、@、/"
    if key in RESERVED or key in (reserved or ()):
        return f"「{key}」是内置指令，换一个"
    return ""


class Store:
    """图片库 + 关键词索引。所有路径都相对构造时给的目录。"""

    def __init__(self, root: str):
        self.root = root
        self.path = os.path.join(root, "index.json")
        self.data: dict[str, dict] = {}
        self._hits_n = 0
        self._hits_saved = time.time()
        self.load()

    # ── 索引 ────────────────────────────────────────────
    def load(self) -> None:
        self.data = {}
        try:
            with open(self.path, encoding="utf-8") as f:
                raw = json.load(f)
        except (OSError, ValueError):
            return
        if isinstance(raw, dict):
            self.data = {k: v for k, v in raw.items()
                         if isinstance(v, dict) and v.get("file")}

    def save(self) -> bool:
        """写盘失败不抛：内存里已经生效，下一轮再写；但必须吼一声，
        否则重启后「明明加过的图没了」完全无法解释。"""
        try:
            os.makedirs(self.root, exist_ok=True)
            tmp = self.path + ".part"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.data, f, ensure_ascii=False, indent=1)
            os.replace(tmp, self.path)
            return True
        except OSError as e:
            print(f"[custom] 索引写盘失败（本次仍生效）：{e}")
            return False

    # ── 增删查 ──────────────────────────────────────────
    def add(self, key: str, data: bytes, by: str = "",
            reserved: set | None = None) -> tuple[bool, str]:
        err = check_key(key, reserved)
        if err:
            return False, err
        if not data:
            return False, "图片是空的"
        ext = sniff_ext(data)
        if not ext:
            return False, "认不出格式（只收 PNG / JPG / GIF / WebP）"
        if len(data) > MAX_BYTES:
            return False, f"图太大了（上限 {MAX_BYTES // (1024 * 1024)}MB），压小一点再发"
        name = hashlib.sha1(data).hexdigest()[:16] + ext
        try:
            os.makedirs(self.root, exist_ok=True)
            with open(os.path.join(self.root, name), "wb") as f:
                f.write(data)
        except OSError as e:
            return False, f"存图失败：{e}"
        key = normalize(key)
        replaced = key in self.data
        self.data[key] = {"file": name, "by": str(by or ""), "at": time.time(),
                          "hits": int((self.data.get(key) or {}).get("hits") or 0)}
        self.save()
        return True, ("换好了" if replaced else "记下了")

    def delete(self, key: str) -> tuple[bool, str]:
        key = normalize(key)
        item = self.data.pop(key, None)
        if not item:
            return False, f"没有「{key}」这个词"
        # 图不删：可能还有别的关键词指着同一份字节（同图不同词很常见），
        # 而且删错了想恢复就得重新找原图。
        self.save()
        return True, f"删掉了「{key}」"

    def get(self, key: str) -> dict | None:
        return self.data.get(normalize(key))

    def bump(self, key: str) -> None:
        """命中次数 +1。

        不立刻写盘：这是纯统计，每发一张图就落一次盘不值当（群里连着刷
        十张就是十次 fsync）。攒够 5 分钟或 20 次再落一次，重启最多丢几分钟
        的计数，不影响任何功能。
        """
        item = self.get(key)
        if not item:
            return
        item["hits"] = int(item.get("hits") or 0) + 1
        self._hits_n += 1
        if self._hits_n >= 20 or time.time() - self._hits_saved > 300:
            self._hits_n = 0
            self._hits_saved = time.time()
            self.save()

    def file_of(self, key: str) -> str:
        item = self.get(key)
        if not item:
            return ""
        p = os.path.join(self.root, str(item.get("file") or ""))
        return p if os.path.exists(p) else ""

    def keys(self) -> list[str]:
        return sorted(self.data)

    def has(self, key: str) -> bool:
        return normalize(key) in self.data

    def orphan_files(self) -> list[str]:
        """目录里没有任何关键词指着、体积还占着的图。

        删词时刻意不删图（同图多词、删错了想恢复），代价是目录会一直长。
        这里只报告不自动清：清错了找不回来，得让人看一眼再决定。
        """
        try:
            used = {str((v or {}).get("file") or "") for v in self.data.values()}
            out = []
            for n in os.listdir(self.root):
                if n.endswith(".part") or n in used:
                    continue
                p = os.path.join(self.root, n)
                if os.path.isfile(p) and sniff_ext(open(p, "rb").read(16)):
                    out.append(n)
            return sorted(out)
        except OSError:
            return []
