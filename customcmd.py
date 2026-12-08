# -*- coding: utf-8 -*-
"""自定义关键词 → 图片（一个词可以挂多张，每次随机出一张）。

管理员自己往里加「说这个词就发这张图」，不需要改代码、不用重启。所以两块
东西都要落盘、都要能改：

  · 图片：内容哈希命名，存在 `<data>/custom/` 下（.webp/.png/.jpg/.gif 原样存，
    按魔法字节认格式——QQ 给的临时链接经常不带扩展名）；
  · 索引：`<data>/custom/index.json`，关键词 → {files: [...], by, at, hits}。

为什么不用 CQ 码存原图 URL：那个 URL 带 rkey，几小时后就 403。存字节才是唯一
靠得住的做法（和表情包缓存同一个理由）。

一个词挂多张：同一个关键词再加一张就是「追加」，不是覆盖——这样「测试」可以
攒七八张，谁 @ 就随机出一张，比每次都是同一张有意思得多。追加同一张（字节
完全一样）不算新增：内容哈希相同，落了也是同一个文件，只会让随机池里多一份
重复权重，看着像「老出这张」。

随机不连发同一张：记住上次给的是哪张，下次从其余的里挑。两个词各自独立记。

关键词的几条硬规矩（都在 add() 里拦）：
  · 1~12 个字，不许有空格 / # / @（QQ 里这些字符会把一句话切碎）；
  · 不许撞内置指令（今日菜价、屏蔽、解除屏蔽…）——撞了以后那句话会被两套
    逻辑同时认领，先命中谁全靠代码顺序，这种 bug 极难查；
  · 边界是严格的：整条消息就是这个词才算（见 qq_chat.match_custom）。
"""

from __future__ import annotations

import hashlib
import json
import os
import random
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

# 一个词最多挂几张。不是技术上不行，是随机池太大之后「指定某张」就没意义了，
# 而且每次 4MB 上限×50 张 = 200MB 数据卷，容易把服务器塞满。
FILES_MAX = 50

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
        # 每个词上次发的是哪张。只为「不连发同一张」，不落盘：重启后第一次
        # 随机抽到上次那张也无所谓，没人会记得。
        self._last: dict[str, str] = {}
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
        if not isinstance(raw, dict):
            return
        for k, v in raw.items():
            if not isinstance(v, dict):
                continue
            files = self._files_of(v)
            if not files:
                continue
            v["files"] = files
            v.pop("file", None)          # 老格式的单个 file 字段，迁移完就删
            self.data[k] = v

    @staticmethod
    def _files_of(item: dict) -> list[str]:
        """把一条记录里的图片列表读出来，兼容三种历史形状。

        1）`{files: [...]}`   —— 当前格式
        2）`{file: "x.png"}`  —— 1.9.0/1.9.1 的单图格式。**必须兼容**：用户
           很可能已经挂了一些词，升级不能让它们凭空消失。
        3）`{files: "x.png"}` —— 万一有人手改过 JSON 写成字符串
        """
        f = item.get("files")
        if isinstance(f, list):
            out = [str(x) for x in f if x]
        elif isinstance(f, str) and f:
            out = [f]
        else:
            one = item.get("file")
            out = [str(one)] if one else []
        # 去重但保序：同名字重复出现只会让随机池里多一份重复权重
        seen, uniq = set(), []
        for x in out:
            if x not in seen:
                seen.add(x)
                uniq.append(x)
        return uniq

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
        """给这个词再加一张图。返回 (是否成功, 说明)。

        同一个词重复加 = 追加。字节完全相同的那张不重复加：它落的是同一个
        哈希文件，加了只会让随机池里多一份它的权重（表现是「总是出这张」）。
        """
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
        key = normalize(key)
        name = hashlib.sha1(data).hexdigest()[:16] + ext
        item = self.data.get(key) or {"files": [], "by": str(by or ""),
                                      "at": time.time(), "hits": 0}
        files = list(item.get("files") or [])
        if name in files:
            n = len(files)
            return True, (f"这张已经在「{key}」里了（一共 {n} 张）" if n > 1
                          else f"「{key}」现在就是这张，再加别的才算多张")
        if len(files) >= FILES_MAX:
            return False, f"「{key}」已经有 {FILES_MAX} 张了，够随机了，删几张再加"
        try:
            os.makedirs(self.root, exist_ok=True)
            with open(os.path.join(self.root, name), "wb") as f:
                f.write(data)
        except OSError as e:
            return False, f"存图失败：{e}"
        files.append(name)
        item["files"] = files
        item["by"] = str(by or "") or item.get("by") or ""
        item["at"] = time.time()
        item["hits"] = int(item.get("hits") or 0)
        self.data[key] = item
        self.save()
        n = len(files)
        # 只有一张时别说「随机出」：人听懂了之后会以为还有别的张，
        # 再测两次发现都一样，反而觉得功能坏了。
        return True, (f"记下了（「{key}」现在 {n} 张，每次随机出一张）" if n > 1
                      else f"记下了（「{key}」现在 1 张，再发一张图加同一个词就能随机出）")

    def delete(self, key: str) -> tuple[bool, str]:
        """整个词摘掉（连同它下面的所有图）。"""
        key = normalize(key)
        item = self.data.pop(key, None)
        if not item:
            return False, f"没有「{key}」这个词"
        # 图不删：可能还有别的关键词指着同一份字节（同图不同词很常见），
        # 而且删错了想恢复就得重新找原图。
        self._last.pop(key, None)
        self.save()
        return True, f"删掉了「{key}」（{len(item.get('files') or [])} 张图还留在目录里）"

    def undo(self, key: str) -> tuple[bool, str]:
        """撤掉最后一次加的那张。

        为什么需要它：加错了（引用错图、或把表情当成素材）时，要是只能整个词
        删掉重加，攒了八张的就得全部再加一遍。撤一张是最小的修正动作。
        """
        key = normalize(key)
        item = self.get(key)
        if not item:
            return False, f"没有「{key}」这个词"
        files = list(item.get("files") or [])
        if not files:
            return False, f"「{key}」下面没有图"
        gone = files.pop()
        if files:
            item["files"] = files
            self._last.pop(key, None)
            self.save()
            return True, f"撤掉了最后加的那张，「{key}」还剩 {len(files)} 张"
        # 最后一张也撤掉 → 词本身没意义了，一起删
        self.data.pop(key, None)
        self._last.pop(key, None)
        self.save()
        return True, f"撤掉了「{key}」最后一张，这个词也一并删了（{gone} 还在目录里）"

    def get(self, key: str) -> dict | None:
        return self.data.get(normalize(key))

    def files_of(self, key: str) -> list[str]:
        item = self.get(key) or {}
        return list(item.get("files") or [])

    def count_of(self, key: str) -> int:
        return len(self.files_of(key))

    def file_of(self, key: str) -> str:
        """这个词下的**第一张**的路径，没有则空串。

        只为了「文件还在不在」这类检查用，**发送不要用它**——发送要随机，
        走 pick()。留这个方法是因为原来那个「索引里有、文件没了」的判断
        需要它，改成多图之后那个判断仍然要针对每一张做。
        """
        files = self.files_of(key)
        if not files:
            return ""
        p = os.path.join(self.root, files[0])
        return p if os.path.exists(p) else ""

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

    def pick(self, key: str) -> str:
        """随机挑一张的**本地路径**。没有可用文件时返回空串。

        两件事和普通 random.choice 不一样：
          · 跳过文件已经不在的（手动清了目录、或者磁盘出问题）。选到一张读不
            出来的是最差的结果——图发不出去，人还以为词失效了；
          · 不和上一次重复。只有一张时无所谓，两张以上才看得出差别：「@ 两次
            给两张不同的」才像随机，同一张连着来两次会被当成坏了。
        """
        files = self.files_of(key)
        if not files:
            return ""
        alive = []
        for n in files:
            p = os.path.join(self.root, n)
            if os.path.exists(p):
                alive.append(n)
        if not alive:
            print(f"  [custom] 「{key}」的图全都不在目录里了：{self.root}")
            return ""
        last = self._last.get(key)
        pool = [n for n in alive if n != last] or alive
        name = random.choice(pool)
        self._last[key] = name
        return os.path.join(self.root, name)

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
            used = {n for v in self.data.values() for n in (v.get("files") or [])}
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
