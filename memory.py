#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""memkit — 给「纯接口调用、无框架托管」的场景加一层记忆。

零第三方依赖（只用标准库 + SQLite FTS5）。核心三件事：
  写：add / extract       —— 把原始对话提炼成结构化记忆
  取：search              —— 关键词(BM25) + 可选向量 的混合检索
  注：inject              —— 按 token 预算拼成一段可直接塞进 system prompt 的文本

配置（环境变量，均可用参数覆盖）：
  MEMKIT_BASE_URL   OpenAI 兼容网关，默认 https://api.deepseek.com/v1
  MEMKIT_API_KEY    提取/嵌入都要用它；没有则 extract 自动退化为启发式
  MEMKIT_MODEL      默认 deepseek-flash（deepseek-chat 已于 2026-07-24 下线）
  MEMKIT_THINKING   默认 disabled。V4 起思考模式默认开且按输出价计费，
                    还会抢 max_tokens 把正文截断，所以这里默认关。
                    第三方兼容端点（火山方舟等）不认这个字段时设 default
  MEMKIT_EMBED_MODEL 默认空（不开启向量检索）

常用：
  python memory.py add "客户张总只做 PLA，月产 3 吨" --kind fact --scope project:plastic
  python memory.py search "张总 产量" --scope project:plastic
  python memory.py inject --scope project:plastic --budget 400
  python memory.py extract --transcript chat.jsonl --scope project:plastic
  python memory.py consolidate --dry-run
  python memory.py demo
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.request
import uuid

DB_DEFAULT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "memories.db")

KINDS = ("fact", "preference", "decision", "todo", "note")

# 词法相关度的压缩尺度：bm25 的 goodness 达到这个量级就算「满分命中」。
# 实测群聊语料里同一查询内 goodness 落在 5~40，取 50 让两端都有分辨力。
LEX_SAT = 50.0
_LEX_SCALE = math.log1p(LEX_SAT)


# ───────────────────────── 分词：让 FTS5 认得中文 ─────────────────────────
# unicode61 按空格切词，中文整段会被当成一个 token，等于检索不到。
# 做法：把中文切成「单字 + 相邻二元组」，英文按单词，一起进索引；
# 查询时同样处理，用 OR 召回、用 bm25 排序。不需要 jieba。

_CJK = (
    (0x3400, 0x4DBF), (0x4E00, 0x9FFF), (0xF900, 0xFAFF),
    (0x3040, 0x30FF), (0xAC00, 0xD7AF),
)


def _is_cjk(ch: str) -> bool:
    o = ord(ch)
    return any(lo <= o <= hi for lo, hi in _CJK)


def tokenize(text: str) -> list[str]:
    """返回检索用的 token 列表：中文二元组+单字，英文小写单词。"""
    text = text.lower()
    tokens: list[str] = []
    run: list[str] = []          # 连续的中文字
    word: list[str] = []         # 连续的字母数字

    def flush_run():
        if not run:
            return
        # 单字 + 二元组
        tokens.extend(run)
        tokens.extend(run[i] + run[i + 1] for i in range(len(run) - 1))
        run.clear()

    def flush_word():
        if len(word) >= 2 or (word and word[0].isdigit()):
            tokens.append("".join(word))
        word.clear()

    for ch in text:
        if _is_cjk(ch):
            flush_word()
            run.append(ch)
        elif ch.isalnum() or ch in "_-.@":
            flush_run()
            word.append(ch)
        else:
            flush_run()
            flush_word()
    flush_run()
    flush_word()
    return tokens


def index_text(text: str) -> str:
    return " ".join(tokenize(text))


# 检索用的虚词表。中文「单字 + 二元组」方案下这几个字几乎出现在任何一句话里，
# 把它们塞进 OR 检索式，噪声（"怎么解决""不知道怎么解释"）会和真命中
# （"服务器崩了"）拿到差不多的 BM25 分——实测前者 0.83、后者 0.97，根本拉不开。
# 规则：一个 token 的字全部是虚字才丢。"怎么""解决""么解"丢；"崩了""拉线"留。
STOP_CHARS = frozenset(
    "的了是在我你他她它这那就都也还和与或吗呢啊吧嘛哦呀么怎啥谁个些过很太更又再才一"
    "解决说想问找办弄搞能会要没不上下前后里时候"
)


def prune_tokens(toks: list[str]) -> list[str]:
    """丢掉纯虚词的 token，保留含至少一个实字的。"""
    return [t for t in toks if not all(ch in STOP_CHARS for ch in t)]


def norm_key(text: str) -> str:
    """去重用的归一化键。"""
    return " ".join(sorted(set(tokenize(text)))).strip()


def _parse_meta(raw) -> dict:
    """meta 是自由 JSON；解析失败不报错，当作没有。"""
    if not raw:
        return {}
    if isinstance(raw, dict):
        return raw
    try:
        o = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return {}
    return o if isinstance(o, dict) else {}


def _meta_label(meta: dict) -> str:
    """从定位信息现场拼紧凑标签：[2023-04-08 14:14] 。
    必须带年份：同一个群的历史可能跨年度，只给 MM-DD 会让「03-15」无法判断是哪一年。
    不在库里预存 label，改格式时不用重导。"""
    ts = str(meta.get("ts") or "")
    if len(ts) >= 16:
        return f"[{ts[:10]} {ts[11:16]}] "
    return str(meta.get("label") or "")


# ───────────────────────────────── 存储 ───────────────────────────────────

SCHEMA = """
CREATE TABLE IF NOT EXISTS memories (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    kind        TEXT    NOT NULL DEFAULT 'fact',
    text        TEXT    NOT NULL,
    norm        TEXT    NOT NULL,
    scope       TEXT    NOT NULL DEFAULT 'global',
    alias       TEXT    NOT NULL DEFAULT '',
    meta        TEXT    NOT NULL DEFAULT '',
    importance  REAL    NOT NULL DEFAULT 0.5,
    hits        INTEGER NOT NULL DEFAULT 0,
    created_at  REAL    NOT NULL,
    updated_at  REAL    NOT NULL,
    last_used_at REAL   NOT NULL,
    embed       BLOB
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_mem_norm_scope ON memories(norm, scope);
CREATE INDEX IF NOT EXISTS ix_mem_scope ON memories(scope);
-- 按「某个 scope、某段时间」翻消息（#发言、统计、清理）都要这个组合索引，
-- 只有 scope 单列索引时，40 万条的老库每次都要把整个 scope 扫一遍。
CREATE INDEX IF NOT EXISTS ix_mem_scope_time ON memories(scope, created_at);
CREATE VIRTUAL TABLE IF NOT EXISTS mem_fts USING fts5(
    body, tokenize="unicode61"
);
"""


class Store:
    def __init__(self, path: str = DB_DEFAULT):
        self.path = path
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row
        self._require_fts5()
        self.conn.executescript(SCHEMA)
        self._migrate()
        # 批量写入开关：0=逐条提交；N=每 N 条提交一次（大批量导入快一个量级）
        self.batch = 0
        self._pending = 0

    def _require_fts5(self):
        """整套检索都建在 FTS5 上，模块缺失就必须立刻停下。

        不查这个的话，用户看到的是建表时一句 "no such module: fts5"，
        很难联想到「基础镜像里的 SQLite 没编译 fts5」——所以这里把原因和
        处置办法一并说清楚。
        """
        try:
            probe = self.conn.execute(
                "SELECT sqlite_compileoption_used('ENABLE_FTS5')").fetchone()[0]
        except sqlite3.Error:
            probe = 0
        if probe:
            return
        try:
            self.conn.execute("CREATE VIRTUAL TABLE temp._fts5_probe USING fts5(x)")
            self.conn.execute("DROP TABLE temp._fts5_probe")
        except sqlite3.OperationalError as e:
            raise RuntimeError(
                f"这个 SQLite（{sqlite3.sqlite_version}）没有 FTS5 全文索引模块：{e}\n"
                "记忆库的检索完全依赖 FTS5，缺了它跑不起来。\n"
                "Docker 部署请用 python:3.11-slim-bookworm；alpine 版通常不带 FTS5。"
            ) from e

    def _commit_maybe(self):
        if self.batch:
            self._pending += 1
            if self._pending >= self.batch:
                self.conn.commit()
                self._pending = 0
        else:
            self.conn.commit()

    def flush(self):
        self.conn.commit()
        self._pending = 0

    def _migrate(self):
        """轻量迁移：老库缺列就补，不丢数据。"""
        have = {r["name"] for r in self.conn.execute("PRAGMA table_info(memories)")}
        for col, ddl in (
            ("alias", "ALTER TABLE memories ADD COLUMN alias TEXT NOT NULL DEFAULT ''"),
            ("meta", "ALTER TABLE memories ADD COLUMN meta TEXT NOT NULL DEFAULT ''"),
        ):
            if col not in have:
                self.conn.execute(ddl)
                self.conn.commit()

    def close(self):
        self.conn.close()

    # —— 写 ——
    def add(self, text: str, kind: str = "fact", scope: str = "global",
            importance: float = 0.5, embed: bytes | None = None,
            alias: str = "", meta: str = "", dedup: bool = True,
            created_at: float | None = None) -> tuple[int, bool]:
        """写入一条；同 scope 下归一化键相同则合并（取更高重要度、更新文本）。
        alias 是可选的检索别名（通常是英文/术语同义词），只进索引不进正文。
        meta  是定位信息（JSON 字符串，如 {"sid":3,"seq":7}），原样存、检索时带回。
        dedup=False 时不做合并——用于日志/群聊这类「同一句话在不同时间出现要各算一条」
        的场景，此时用 meta 派生唯一键，重复导入同一批数据仍是幂等的。
        created_at 是这条内容真正发生的时间（秒）。导入历史时必传——原来一律用
        time.time()，四十万条 2022~2024 的聊天记录全变成「导入那一刻」，画像只会
        说「认识 3 天」，半衰期衰减也全部失效（三年前的口癖和昨天的等价）。
        只影响 created_at：updated_at / last_used_at 保留写入时刻，否则老消息
        会在下一次 consolidate 里被当成「久未使用」直接清掉。
        返回 (id, 是否新建)。"""
        text = " ".join(text.split())
        if not text:
            raise ValueError("text 不能为空")
        if kind not in KINDS:
            raise ValueError(f"kind 必须是 {KINDS}")
        now = time.time()
        key = norm_key(text)
        if not dedup:
            # dedup=False 只靠 salt 保证唯一，不拼 token 前缀。
            # 拼上去会让 norm 变成 200+ 字符的长串，把唯一索引从几 MB 撑到 20MB，
            # 而 dedup 模式本来就不参与相似合并，这些 token 前缀一次都用不到。
            # salt 必须用完整 128bit md5：截断到 10 位 hex(40bit) 时，12 万条规模下
            # 碰撞概率约 0.7%，一旦碰撞就是两条不同记忆被悄悄合并。
            # salt 里要带上正文：只按 meta(uid+ts) 算的话，同一个人在同一秒发的
            # 两条不同消息会拿到同一个键，后者被当成重复丢掉（实测丢了 4 条）。
            salt = (hashlib.md5((meta + "\x1e" + text).encode("utf-8")).hexdigest()
                    if meta else uuid.uuid4().hex)
            key = "\x1f" + salt
        cur = self.conn.execute(
            "SELECT id, importance FROM memories WHERE norm=? AND scope=?", (key, scope)
        ).fetchone()
        if cur:
            mid = cur["id"]
            # 别名为空时不要覆盖已有的（否则重复写入会把别名抹掉）
            self.conn.execute(
                "UPDATE memories SET text=?, importance=MAX(importance,?), updated_at=?,"
                " embed=COALESCE(?,embed), alias=CASE WHEN ?='' THEN alias ELSE ? END"
                " WHERE id=?",
                (text, importance, now, embed, alias, alias, mid),
            )
            self._reindex(mid)
            self._commit_maybe()
            return mid, False

        mid = self.conn.execute(
            "INSERT INTO memories(kind,text,norm,scope,importance,created_at,updated_at,"
            "last_used_at,embed,alias,meta) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (kind, text, key, scope, importance,
             float(created_at) if created_at else now, now, now, embed, alias, meta),
        ).lastrowid
        self._reindex(mid)
        self._commit_maybe()
        return mid, True

    def _reindex(self, mid: int):
        row = self.conn.execute(
            "SELECT text, alias FROM memories WHERE id=?", (mid,)).fetchone()
        self.conn.execute("DELETE FROM mem_fts WHERE rowid=?", (mid,))
        if row:
            # 正文 + 别名一起进索引：正文保证中文召回，别名让英文/术语也能命中。
            body = index_text(row["text"] + " " + (row["alias"] or ""))
            self.conn.execute(
                "INSERT INTO mem_fts(rowid, body) VALUES(?,?)", (mid, body)
            )

    def bump(self, ids: list[int]):
        if not ids:
            return
        now = time.time()
        self.conn.executemany(
            "UPDATE memories SET hits=hits+1, last_used_at=? WHERE id=?",
            [(now, i) for i in ids],
        )
        self.conn.commit()

    def delete(self, mid: int) -> bool:
        ok = self.conn.execute("DELETE FROM memories WHERE id=?", (mid,)).rowcount > 0
        self.conn.execute("DELETE FROM mem_fts WHERE rowid=?", (mid,))
        self.conn.commit()
        return ok

    # —— 取 ——
    def search(self, query: str, scope: str | None = None, k: int = 8,
               qvec: list[float] | None = None, exclude_bot: bool = False) -> list[dict]:
        toks = tokenize(query)
        pruned = prune_tokens(toks)
        if pruned:            # 整句都是虚词时退回原样，别把检索式清空
            toks = pruned
        rows: dict[int, dict] = {}

        if toks:
            fts_q = " OR ".join('"' + t.replace('"', "") + '"' for t in toks[:60])
            sql = ("SELECT m.id,m.kind,m.text,m.scope,m.importance,m.hits,m.last_used_at,"
                   " m.embed,m.meta,bm25(mem_fts) AS rank FROM mem_fts"
                   " JOIN memories m ON m.id=mem_fts.rowid"
                   " WHERE mem_fts MATCH ?")
            args: list = [fts_q]
            if scope:
                sql += " AND m.scope=?"
                args.append(scope)
            # 要滤掉机器人回复时多取些候选，保证过滤后仍能凑满 k 条
            pool = max(k * (14 if exclude_bot else 6), 40)
            sql += f" ORDER BY rank LIMIT {pool}"
            for r in self.conn.execute(sql, args):
                rows[r["id"]] = dict(r)
                # SQLite 的 bm25() 返回负值，且越负表示越相关。
                # 先取相反数得到「相关度 goodness>=0」，再做单调压缩。
                #
                # 这里不能用 x/(1+x)：实测 goodness 能到 40+，该函数在 x=8 时就
                # 已给出 0.89、x=40 给 0.98，40 倍的差距被压成 0.08，排序看起来
                # 「全都一样」。改对数压缩：goodness=LEX_SAT 时约满分，量级间
                # 仍可分辨，且保持单调、跨查询可比。
                good = max(0.0, -(r["rank"] or 0.0))
                rows[r["id"]]["lex"] = math.log1p(good) / _LEX_SCALE

        # 向量侧（可选）：召回关键词没覆盖到的语义近邻
        if qvec:
            sql = ("SELECT id,kind,text,scope,importance,hits,last_used_at,embed,meta"
                   " FROM memories")
            args = []
            if scope:
                sql += " WHERE scope=?"
                args.append(scope)
            for r in self.conn.execute(sql, args):
                if not r["embed"]:
                    continue
                cos = _cosine(qvec, _unpack(r["embed"]))
                if cos > 0.30 and r["id"] not in rows:
                    rows[r["id"]] = dict(r)
                    rows[r["id"]]["lex"] = cos
                elif cos > 0.30:
                    rows[r["id"]]["lex"] = max(rows[r["id"]].get("lex", 0), cos)

        now = time.time()
        out = []
        for m in rows.values():
            recency = math.exp(-(now - (m.get("last_used_at") or now)) / (86400 * 30))
            m["score"] = (
                0.70 * m.get("lex", 0.0)
                + 0.22 * float(m.get("importance") or 0)
                + 0.08 * recency
            )
            m["meta"] = _parse_meta(m.get("meta"))
            m["label"] = _meta_label(m["meta"])
            out.append(m)
        out.sort(key=lambda x: x["score"], reverse=True)
        if exclude_bot:
            out = [m for m in out if not is_bot_reply(m.get("text") or "")]
        out = out[:k]
        self.bump([m["id"] for m in out])
        return out

    def all(self, scope: str | None = None) -> list[dict]:
        sql = ("SELECT id,kind,text,scope,alias,meta,importance,hits,created_at,"
               "last_used_at FROM memories")
        args = []
        if scope:
            sql += " WHERE scope=?"
            args.append(scope)
        rows = [dict(r) for r in self.conn.execute(sql + " ORDER BY importance DESC", args)]
        for m in rows:
            m["meta"] = _parse_meta(m.get("meta"))
            m["label"] = _meta_label(m["meta"])
        return rows

    # —— 整理 ——
    def consolidate(self, half_life_days: float = 30.0, floor: float = 0.12,
                    dry_run: bool = False, merge: bool = True,
                    max_short: int = 12) -> dict:
        """按重要度与新鲜度衰减，清理长期未用的低价值记忆；再合并高度相似项。

        merge=False 只做衰减清理。运行时定时任务必须传 False——相似合并是
        两两比较，O(n²)，四十万条要跑几个小时，挂上去等于把机器人卡死。
        合并留给命令行，一次跑一次、可以先 --dry-run 看结果。
        """
        now = time.time()
        dropped, merged = [], []

        if not merge:
            # 只做衰减清理。这条路径会在运行时的定时任务里跑，库里四十万条，
            # 所以：① 不取 text（只取长度）② 只把要删的 id 记下来，最后分批删。
            # 逐条 delete 每条 commit 一次，四十万条能把一次整理拖成几分钟。
            #
            # 只清「短碎话」是刻意的：原始消息删了就永远找不回来，而「嗯」
            # 「哈哈」「[图片]」这类既没有检索价值、又占着 top-k 名额。长内容
            # 哪怕很久没被用到也留着——那是语料，不是垃圾。
            for r in self.conn.execute(
                    "SELECT id, importance, hits, last_used_at, length(text) AS len"
                    " FROM memories"):
                if int(r["hits"] or 0) > 0 or int(r["len"] or 0) > max_short:
                    continue
                age_days = (now - (r["last_used_at"] or now)) / 86400
                decayed = float(r["importance"] or 0) * (
                    0.5 ** (age_days / max(0.1, half_life_days)))
                if decayed < floor:
                    dropped.append(r["id"])
            if dropped and not dry_run:
                for i in range(0, len(dropped), 500):
                    chunk = dropped[i:i + 500]
                    ph = ",".join("?" * len(chunk))
                    self.conn.execute(f"DELETE FROM mem_fts WHERE rowid IN ({ph})", chunk)
                    self.conn.execute(f"DELETE FROM memories WHERE id IN ({ph})", chunk)
                self.conn.commit()
            return {"dropped": dropped, "merged": merged}

        rows = [dict(r) for r in self.conn.execute(
            "SELECT id,text,scope,importance,hits,last_used_at FROM memories")]

        for r in rows:
            age_days = (now - r["last_used_at"]) / 86400
            decayed = r["importance"] * (0.5 ** (age_days / half_life_days)) + min(r["hits"], 10) * 0.02
            if decayed < floor and r["hits"] == 0:
                dropped.append(r["id"])
                if not dry_run:
                    self.delete(r["id"])

        # 相似合并：同 scope 内 Jaccard(token 集) >= 0.85 视为重复
        if not dry_run:
            rows = [r for r in rows if r["id"] not in dropped]
        seen: dict[str, list[dict]] = {}
        for r in rows:
            seen.setdefault(r["scope"], []).append(r)
        for scope, group in seen.items():
            for i in range(len(group)):
                for j in range(i + 1, len(group)):
                    a, b = group[i], group[j]
                    if a.get("_dead") or b.get("_dead"):
                        continue
                    ta, tb = set(tokenize(a["text"])), set(tokenize(b["text"]))
                    if not ta or not tb:
                        continue
                    jac = len(ta & tb) / len(ta | tb)
                    # 中文单字+二元组会把分母撑大，纯 Jaccard 判不出「短句是长句
                    # 加了个后缀」这类情况，所以补一条包含关系判据。
                    small, big = (ta, tb) if len(ta) <= len(tb) else (tb, ta)
                    contains = bool(small) and (small <= big) and len(small) >= 8
                    if jac >= 0.85 or contains:
                        keep, kill = (a, b) if len(a["text"]) >= len(b["text"]) else (b, a)
                        merged.append((kill["id"], keep["id"]))
                        kill["_dead"] = True
                        if not dry_run:
                            self.delete(kill["id"])
        return {"dropped": dropped, "merged": merged}


# ───────────────────────────── 向量小工具 ──────────────────────────────────

def _pack(v: list[float]) -> bytes:
    return b"".join(struct_f(i) for i in v)


def struct_f(x: float) -> bytes:
    import struct
    return struct.pack("<f", x)


def _unpack(b: bytes) -> list[float]:
    import struct
    n = len(b) // 4
    return list(struct.unpack("<" + "f" * n, b[: n * 4]))


def _cosine(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = na = nb = 0.0
    for x, y in zip(a, b):
        dot += x * y
        na += x * x
        nb += y * y
    if na <= 0 or nb <= 0:
        return 0.0
    return dot / (na ** 0.5 * nb ** 0.5)


# ───────────────────────────── LLM 调用 ────────────────────────────────────

def _cfg(args) -> tuple[str, str, str]:
    base = (getattr(args, "base_url", None) or os.environ.get("MEMKIT_BASE_URL")
            or "https://api.deepseek.com/v1").rstrip("/")
    key = getattr(args, "api_key", None) or os.environ.get("MEMKIT_API_KEY") or ""
    model = getattr(args, "model", None) or os.environ.get("MEMKIT_MODEL") or "deepseek-flash"
    return base, key, model


def _thinking_body() -> dict:
    """是否让模型先思考（DeepSeek V4 起的参数，默认是开的）。

    这个机器人要的只是「看几段群聊原话，用几百字回答」，思考纯属浪费：

      · 费钱：reasoning 内容按**输出**价计费（4 元/百万），实测通常是正文的
        3-8 倍，等于同样的回答多花好几倍钱。
      · 更致命：思考跟正文抢 max_tokens。设 800 时思考仍可能吃掉 500+，正文被
        截成半句话，甚至 content 返回空——群里就收到一条空消息。

    所以默认关掉。MEMKIT_THINKING 的含义：
      未设 / disabled / off / 0   → {"thinking": {"type": "disabled"}}（默认）
      enabled / on / 1 / high    → 显式开（想要思考时用）
      default                    → 这个字段干脆不传，交给服务端默认。
                                   火山方舟等第三方兼容端点不认这个字段，传了
                                   可能直接 400，那种情况用 default。
    """
    v = (os.environ.get("MEMKIT_THINKING") or "disabled").strip().lower()
    if v in ("default", "unset"):
        return {}
    if v in ("enabled", "on", "1", "true", "high", "max"):
        return {"thinking": {"type": "enabled"}}
    return {"thinking": {"type": "disabled"}}


def chat(messages: list[dict], args, temperature: float = 0.0,
         max_tokens: int = 700) -> str:
    base, key, model = _cfg(args)
    if not key:
        raise RuntimeError("缺少 MEMKIT_API_KEY，无法调用模型")
    body = {"model": model, "messages": messages,
            "temperature": temperature, "max_tokens": max_tokens}
    body.update(_thinking_body())
    req = urllib.request.Request(
        base + "/chat/completions", data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "Authorization": "Bearer " + key},
    )
    with urllib.request.urlopen(req, timeout=90) as r:
        data = json.loads(r.read().decode())
    # 记一笔真实账。usage 是 API 返回的计量，不自己数 token——估算再准也是错的。
    # 整段包 try：账单是附加价值，绝不能因为记账失败就让群里这条回复没了。
    try:
        import token_ledger
        bill_db = getattr(args, "bill_db", "") or ""
        if bill_db and data.get("usage"):
            token_ledger.record(bill_db, data["usage"], model,
                                getattr(args, "bill_cfg", None))
    except Exception as e:
        print(f"  [bill] 记账失败（不影响回复）：{type(e).__name__}: {e}")
    msg = data["choices"][0]["message"]
    content = msg.get("content") or ""
    if not content.strip() and msg.get("reasoning_content"):
        # 静默返回空串会长出「机器人发了条空消息」这种极难查的现象，
        # 不如直接把原因说出来
        raise RuntimeError(
            f"模型把 {max_tokens} 个 max_tokens 全用在思考上了，正文是空的。"
            f"设 MEMKIT_THINKING=disabled（默认就是），或调大 reply.max_tokens")
    return content


def embed(texts: list[str], args) -> list[list[float]] | None:
    model = getattr(args, "embed_model", None) or os.environ.get("MEMKIT_EMBED_MODEL") or ""
    if not model:
        return None
    base, key, _ = _cfg(args)
    if not key:
        return None
    lm = (getattr(args, "embed_model", None) or os.environ.get("MEMKIT_EMBED_MODEL"))
    body = json.dumps({"model": lm, "input": texts}).encode()
    req = urllib.request.Request(
        base + "/embeddings", data=body,
        headers={"Content-Type": "application/json", "Authorization": "Bearer " + key},
    )
    with urllib.request.urlopen(req, timeout=90) as r:
        data = json.loads(r.read().decode())
    return [d["embedding"] for d in data["data"]]


EXTRACT_PROMPT = """你是记忆抽取器。从下面的对话片段中，抽出**值得长期保留**的信息。

只抽这五类，没有就给空数组：
- fact：客观事实（人物、项目、参数、环境、版本号）
- preference：用户的偏好与习惯（沟通方式、技术选型、审美）
- decision：已经定下来的结论（「就用 A 不用 B」），要带理由
- todo：明确的待办与截止
- note：其它可能有用的上下文

硬规则：
1. 每条一句话，不超过 60 字，必须自包含——脱离这段对话也能看懂。不要写「他」「上面说的」。
2. 不许臆测，不许补全，不许把模型自己的猜测当事实。
3. 一次性的过程性内容（打招呼、试跑、报错原文）不要抽。
4. importance 取 0.0~1.0：影响后续所有工作的给 0.8+，局部细节给 0.3~0.5。
5. 只输出 JSON 数组，不要解释，不要 markdown 代码围栏。格式：
[{"kind":"fact","text":"...","importance":0.7,"alias":"..."}]

alias 规则（可选但推荐）：给每条再配一组 2~6 个英文关键词（分号或空格分隔即可），
用于索引召回；只做同义扩展，不要翻译成整句，不要写中文。

对话片段：
<<<
{transcript}
>>>"""


def parse_json_array(s: str) -> list[dict]:
    s = s.strip()
    s = re.sub(r"^```(?:json)?\s*", "", s)
    s = re.sub(r"\s*```$", "", s)
    i, j = s.find("["), s.rfind("]")
    if i < 0 or j < 0:
        return []
    try:
        data = json.loads(s[i:j + 1])
    except json.JSONDecodeError:
        return []
    out = []
    for d in data if isinstance(data, list) else []:
        if isinstance(d, dict) and isinstance(d.get("text"), str) and d["text"].strip():
            k = d.get("kind", "note")
            out.append({
                "kind": k if k in KINDS else "note",
                "text": d["text"].strip()[:200],
                "importance": min(1.0, max(0.0, float(d.get("importance", 0.5) or 0.5))),
                "alias": str(d.get("alias") or "").strip()[:120],
            })
    return out


def heuristic_extract(transcript: str) -> list[dict]:
    """没有 API key 时的兜底：只抓「明确陈述句」，宁少勿多。"""
    cues = ("记住", "以后都", "我的", "我们用", "就用", "不要", "必须", "默认",
            "习惯", "偏好", "定下来", "结论")
    items = []
    for line in transcript.splitlines():
        line = re.sub(r"^(user|assistant|system|tool|\?):\s*", "", line.strip())
        if not line or len(line) < 8 or len(line) > 200:
            continue
        if any(c in line for c in cues):
            items.append({"kind": "note", "text": line[:60], "importance": 0.4})
    return items[:10]


# ───────────────────────────── token 预算 ──────────────────────────────────

def est_tokens(text: str) -> int:
    """粗估：中文 1 字≈1 token，英文约 4 字符≈1 token。够用来做预算，不必引 tiktoken。"""
    cjk = sum(1 for ch in text if _is_cjk(ch))
    other = len(text) - cjk
    return int(cjk + other / 3.2) + 1


MAX_ITEM_TOK = 150      # 单条注入上限：群里有人发几千字同人文，不截断会吃光整个预算

# 机器人/插件输出特征。群聊里这类内容是「代码写死的模板回复」，不承载对话信息，
# 实测占 2.7%（机器人回复 1.6% + 群友刷的指令 1.1%）。
# 不按账号过滤：机器人号和真人号常是同一个（挂插件的号也在正常聊天）。
BOT_REPLY_RE = re.compile(
    r"---==.+?==-*"
    r"|已开始你的\d+.*睡眠"
    r"|已更新 .+ 词条！"
    r"|正在写回复，请稍后"
    r"|请稍后再拨"
    r"|你重新@一下"
    r"|语音发送错误|图片发送错误"
)


def is_bot_reply(text: str) -> bool:
    return bool(BOT_REPLY_RE.search(text))


def render_block(items: list[dict], budget: int = 400,
                 header: str | None = None) -> str:
    if not items:
        return ""
    # 默认口径是「用户长期记忆」，那是给通用助手的。群聊检索要换个说法，
    # 否则模型会把一份跨四年的群聊摘录当成「关于这个提问者本人的资料」。
    # 显式传空字符串表示「不要标题」——角色化提示词里已经自己写了小标题，
    # 再来一行 markdown 的 ## 会很出戏。
    default_head = "## 关于用户的长期记忆（自动检索，供参考；与当前事实冲突时以当前为准）"
    head = default_head if header is None else header
    head = (head + "\n") if head else ""
    used = est_tokens(head)
    lines = []
    for m in items:
        label = m.get("label") or ""
        # 段内定位的记忆自带「时间+发言人」标签，比 kind 更有信息量
        prefix = f"- {label}" if label else f"- [{m['kind']}] "
        text = m["text"]
        t = est_tokens(prefix + text)
        room = budget - used
        # 单条超长必须截断：否则第一条就超预算，整块注入直接返回空（什么都给不到）。
        # 截断目标取「单条上限」和「剩余空间」的较小值，预算很小时也能塞进去一小段。
        cap = min(MAX_ITEM_TOK, room)
        if t > cap and cap > 15:
            suffix = f"…（原文 {len(m['text'])} 字）"
            # 先按比例截到 cap 以内（留出 prefix 与省略号的开销）
            allow = max(10, cap - est_tokens(prefix + suffix) - 6)
            keep = max(10, int(len(text) * allow / max(1, t)))
            text = text[:keep] + suffix
            t = est_tokens(prefix + text)
            # 估算有误差时再兜底缩减两次，保证真的能塞进剩余空间
            for _ in range(2):
                if t <= budget - used:
                    break
                text = text[:max(10, keep // 2)] + suffix
                keep //= 2
                t = est_tokens(prefix + text)
        if t > budget - used:
            continue        # 这条放不下，试后面更短的；不要 break 掉整块
        lines.append(prefix + text)
        used += t
        if used >= budget - 20:
            break
    if not lines:
        return ""
    return head + "\n".join(lines)


# ─────────────────────────────── CLI ──────────────────────────────────────

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="memory.py", description="memkit — 纯 API 场景的记忆层")
    p.add_argument("--db", default=DB_DEFAULT, help="SQLite 路径")
    p.add_argument("--base-url", help="OpenAI 兼容网关")
    p.add_argument("--api-key", help="覆盖 MEMKIT_API_KEY")
    p.add_argument("--model", help="对话模型")
    p.add_argument("--embed-model", help="启用向量检索的嵌入模型")
    sub = p.add_subparsers(dest="cmd", required=True)

    a = sub.add_parser("add", help="写入一条记忆")
    a.add_argument("text")
    a.add_argument("--kind", default="fact", choices=KINDS)
    a.add_argument("--scope", default="global")
    a.add_argument("--importance", type=float, default=0.5)
    a.add_argument("--alias", default="", help="检索别名/英文同义词，只进索引不进正文")
    a.add_argument("--meta", default="", help="定位信息（JSON），检索时原样带回")
    a.add_argument("--no-dedup", action="store_true",
                   help="不做合并：同一句话在不同时间出现要各算一条时使用")

    s = sub.add_parser("search", help="混合检索")
    s.add_argument("query")
    s.add_argument("--scope")
    s.add_argument("-k", type=int, default=8)
    s.add_argument("--min-score", type=float, default=0.0,
                   help="低于该分数的结果丢弃（实测 <0.65 多为单字命中的噪声）")
    s.add_argument("--no-bot", action="store_true",
                   help="排除机器人/插件模板回复（--== 系统 ==--、已更新词条、精致睡眠等）")
    s.add_argument("--json", action="store_true")

    i = sub.add_parser("inject", help="渲染成可塞进 system prompt 的文本块")
    i.add_argument("query", nargs="?", default="")
    i.add_argument("--scope")
    i.add_argument("--budget", type=int, default=400)
    i.add_argument("--min-score", type=float, default=0.0, help="低于该分数不注入")
    i.add_argument("--no-bot", action="store_true", help="排除机器人/插件模板回复")

    e = sub.add_parser("extract", help="从对话记录里提炼记忆")
    e.add_argument("--transcript", required=True, help="jsonl / txt / json 文件，或 - 读 stdin")
    e.add_argument("--scope", default="global")
    e.add_argument("--no-llm", action="store_true", help="不调模型，用启发式兜底")
    e.add_argument("--dry-run", action="store_true")

    c = sub.add_parser("consolidate", help="衰减清理 + 相似合并")
    c.add_argument("--half-life", type=float, default=30.0)
    c.add_argument("--floor", type=float, default=0.12)
    c.add_argument("--dry-run", action="store_true")

    l = sub.add_parser("list", help="列出记忆")
    l.add_argument("--scope")

    d = sub.add_parser("del", help="按 id 删除")
    d.add_argument("id", type=int)

    st = sub.add_parser("stats", help="统计")
    sub.add_parser("demo", help="用临时库跑一遍完整演示")
    return p


def read_transcript(path: str) -> str:
    raw = sys.stdin.read() if path == "-" else open(path, encoding="utf-8").read()
    if path.endswith(".jsonl") or raw.lstrip().startswith("{") and "\n{" in raw:
        msgs = []
        for line in raw.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                o = json.loads(line)
            except json.JSONDecodeError:
                continue
            role = o.get("role") or o.get("type") or "?"
            if isinstance(o.get("content"), list):
                txt = "".join(c.get("text", "") for c in o["content"] if isinstance(c, dict))
            else:
                txt = str(o.get("content") or o.get("text") or "")
            if txt.strip():
                msgs.append(f"{role}: {txt.strip()}")
        return "\n".join(msgs)
    try:
        o = json.loads(raw)
        if isinstance(o, list):
            return "\n".join(
                f"{m.get('role','?')}: {m.get('content','')}" for m in o if isinstance(m, dict)
            )
    except json.JSONDecodeError:
        pass
    return raw


def cmd_demo() -> int:
    import tempfile
    db = os.path.join(tempfile.mkdtemp(prefix="memtk_"), "demo.db")
    st = Store(db)
    seed = [
        ("客户张总只做 PLA，月产量 3 吨，最头疼线材易断", "fact", "project:plastic", 0.9,
         "Zhang PLA 3tons filament brittle"),
        ("塑料米出厂含水率标准 ≤1500ppm", "fact", "project:plastic", 0.85,
         "pellet moisture 1500ppm"),
        ("烘干必须 70℃/4h，且顺序是先混色母再烘干", "decision", "project:plastic", 0.8,
         "dry 70C 4h masterbatch order"),
        ("沟通偏好：中文、直接给结论、少铺垫", "preference", "global", 0.8,
         "Chinese reply direct conclusion"),
        ("打单工具用 Python，标签走 XMbangliang_print", "fact", "project:print", 0.7,
         "Python label printing XMbangliang"),
        ("客户嫌线材易断时主推改性料", "decision", "project:plastic", 0.75,
         "brittle modified compound recommend"),
    ]
    for text, kind, scope, imp, alias in seed:
        st.add(text, kind, scope, imp, alias=alias)

    print("── 写入 6 条 ──")
    for text, *_ in seed:
        print("  •", text)

    for q, sc in [("张总 产量", "project:plastic"), ("易断 怎么办", "project:plastic"),
                  ("烘干 顺序", None), ("brittle filament", "project:plastic")]:
        print(f"\n── 检索「{q}」scope={sc} ──")
        for m in st.search(q, sc, k=3):
            print(f"  {m['score']:.3f}  [{m['kind']}] {m['text']}")

    print("\n── 注入（budget=300）──")
    block = render_block(st.search("客户 张总 塑料米", "project:plastic", k=6), 300)
    print(block)
    print(f"\n[估算 {est_tokens(block)} tokens]")

    print("\n── consolidate（dry-run）──")
    print(json.dumps(st.consolidate(dry_run=True), ensure_ascii=False))
    st.close()
    return 0


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if args.cmd == "demo":
        return cmd_demo()
    st = Store(args.db)
    try:
        if args.cmd == "add":
            emb = None
            if (os.environ.get("MEMKIT_EMBED_MODEL") or args.embed_model):
                vs = embed([args.text], args)
                if vs:
                    emb = _pack(vs[0])
            mid, new = st.add(args.text, args.kind, args.scope, args.importance, emb,
                              alias=args.alias, meta=args.meta,
                              dedup=not args.no_dedup)
            print(f"{'新增' if new else '合并'} id={mid}")

        elif args.cmd == "search":
            qvec = None
            if (os.environ.get("MEMKIT_EMBED_MODEL") or args.embed_model):
                vs = embed([args.query], args)
                qvec = vs[0] if vs else None
            rows = st.search(args.query, args.scope, args.k, qvec,
                             exclude_bot=args.no_bot)
            if args.min_score > 0:
                rows = [m for m in rows if m["score"] >= args.min_score]
            if args.json:
                print(json.dumps(rows, ensure_ascii=False, indent=2))
            else:
                for m in rows:
                    tag = m.get("label") or f"[{m['kind']}] "
                    print(f"{m['score']:.3f}  {tag}{m['text']}  ({m['scope']})")

        elif args.cmd == "inject":
            if args.query.strip():
                rows = st.search(args.query, args.scope, k=12,
                                 exclude_bot=args.no_bot)
                if args.min_score > 0:
                    rows = [m for m in rows if m["score"] >= args.min_score]
            else:
                rows = st.all(args.scope)
            block = render_block(rows, args.budget)
            print(block)
            if block:
                print(f"\n[估算 {est_tokens(block)} tokens / 预算 {args.budget}]", file=sys.stderr)

        elif args.cmd == "extract":
            tr = read_transcript(args.transcript)
            if args.no_llm or not (args.api_key or os.environ.get("MEMKIT_API_KEY")):
                items = heuristic_extract(tr)
                src = "启发式"
            else:
                items = parse_json_array(chat(
                    [{"role": "user", "content": EXTRACT_PROMPT.replace("{transcript}", tr)}], args
                ))
                src = "模型"
            print(f"[{src}] 抽出 {len(items)} 条", file=sys.stderr)
            for it in items:
                if args.dry_run:
                    print(f"  ~ [{it['kind']}] {it['text']}  ({it['importance']})")
                else:
                    mid, new = st.add(it["text"], it["kind"], args.scope,
                                      it["importance"], alias=it.get("alias", ""))
                    print(f"  {'+' if new else '='} id={mid} [{it['kind']}] {it['text']}")

        elif args.cmd == "consolidate":
            r = st.consolidate(args.half_life, args.floor, args.dry_run)
            tag = "(dry-run) " if args.dry_run else ""
            print(f"{tag}清理 {len(r['dropped'])} 条, 合并 {len(r['merged'])} 条")
            if r["dropped"]:
                print("  dropped ids:", r["dropped"])

        elif args.cmd == "list":
            for m in st.all(args.scope):
                tag = m.get("label") or f"[{m['kind']}] "
                print(f"{m['id']:>4} {tag}imp={m['importance']:.2f} "
                      f"hits={m['hits']:<3} ({m['scope']}) {m['text']}"
                      + (f"   <<{m['alias']}>>" if m.get("alias") else ""))

        elif args.cmd == "del":
            print("已删除" if st.delete(args.id) else "未找到")

        elif args.cmd == "stats":
            n = st.conn.execute("SELECT COUNT(*) c FROM memories").fetchone()["c"]
            by = st.conn.execute(
                "SELECT scope, COUNT(*) c FROM memories GROUP BY scope").fetchall()
            print(f"总记忆 {n} 条, 库 {args.db}")
            for r in by:
                print(f"  {r['scope']}: {r['c']}")
        return 0
    finally:
        st.close()


if __name__ == "__main__":
    import struct  # noqa: E402  (供 _pack 使用)
    sys.exit(main())
