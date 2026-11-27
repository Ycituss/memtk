#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""portrait.py — 谁是谁、谁跟谁熟、这个群怎么说话、我是谁

和另外两个存储的分工，先划清楚，不然很快就会互相打架：

  qq_memory.db   这个群四年来说过的话，208MB，按语义检索（「断丝怎么解决」）
  persona_state  此刻的状态：几碗饭、什么心情、刚才二十句（JSON，频繁改写）
  profiles.db    稳定的社会结构：谁是什么人、谁跟谁熟、群里常用的说法（本文件）

为什么单独一个库而不是塞进 persona_state.json：
  · 这里的写入是「每条消息都动」，而 persona_state 是每 20 秒整体重写成 JSON。
    几十个人的口头禅、几百个群术语塞进去，每次重写都要序列化一遍，白费 CPU。
  · 这些数据是「累计统计」，天然适合 SQL 聚合（谁最活跃、群里的说法有哪些），
    JSON 里做同样的事得先全部读进内存再排序。

成本约束（这是设计前提，不是优化项）：
  · observe() 每条消息只做几次 INSERT/UPDATE，**不调用任何模型**，成本为 0。
  · 注入给提示词的画像块控制在 100 token 上下，相对 1300 token 的基线不到 10%。
  · 唯一需要花 token 的是「自我认知」自我总结，默认关闭（portrait.self_enabled）。
  · 因此这套东西开着也不会让「一次回复变成三五次模型调用」——那正是另一套
    方案（MaiBot）贵的地方，这里刻意不学。
"""

import json
import os
import re
import sqlite3
import time
from datetime import datetime, timedelta, timezone

TZ = timezone(timedelta(hours=float(os.environ.get("QQ_TZ_OFFSET", "8"))))

SCHEMA = """
CREATE TABLE IF NOT EXISTS members_profile(
    gid      TEXT NOT NULL,
    qq       TEXT NOT NULL,
    nick     TEXT NOT NULL DEFAULT '',
    msg_n    INTEGER NOT NULL DEFAULT 0,
    char_n   INTEGER NOT NULL DEFAULT 0,
    first_at REAL NOT NULL DEFAULT 0,
    last_at  REAL NOT NULL DEFAULT 0,
    hours    INTEGER NOT NULL DEFAULT 0,   -- 24 位掩码：哪几个小时说过话
    feed_n   INTEGER NOT NULL DEFAULT 0,   -- 喂过机器人几次
    at_bot_n INTEGER NOT NULL DEFAULT 0,   -- 喊过机器人几次
    got_n    INTEGER NOT NULL DEFAULT 0,   -- 机器人回过他几次
    PRIMARY KEY(gid, qq)
);

CREATE TABLE IF NOT EXISTS member_terms(
    gid TEXT NOT NULL, qq TEXT NOT NULL, term TEXT NOT NULL,
    n INTEGER NOT NULL DEFAULT 1, last_at REAL NOT NULL DEFAULT 0,
    PRIMARY KEY(gid, qq, term)
);

CREATE TABLE IF NOT EXISTS relations(
    gid TEXT NOT NULL, a TEXT NOT NULL, b TEXT NOT NULL,
    n INTEGER NOT NULL DEFAULT 1, last_at REAL NOT NULL DEFAULT 0,
    PRIMARY KEY(gid, a, b)
);

CREATE TABLE IF NOT EXISTS group_terms(
    gid TEXT NOT NULL, term TEXT NOT NULL,
    n INTEGER NOT NULL DEFAULT 1, first_at REAL NOT NULL DEFAULT 0,
    last_at REAL NOT NULL DEFAULT 0,
    PRIMARY KEY(gid, term)
);

-- 机器人对自己的认知。低频、由模型总结、默认关闭。
CREATE TABLE IF NOT EXISTS self_notes(
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    gid     TEXT NOT NULL,
    text    TEXT NOT NULL,
    made_at REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_self_gid ON self_notes(gid, made_at DESC);
"""

# 按标点和空白切短语。切完的片段本身就是候选「说法」——群里的黑话几乎都是
# 逗号之间那几个字（「搞不定」「含水率超标」），不需要分词器。
PHRASE_SPLIT = re.compile(r"[，。！？、；：\s,.!?;:~…\[\]（）()\"'“”‘’【】《》<>]+")

# 纯套话，出现再多也不值得当成这个群的特色
STOP_PHRASES = {
    "哈哈", "哈哈哈", "哈哈哈哈", "呵呵", "嗯嗯", "好的", "收到", "在吗", "你好",
    "可以", "没有", "什么", "怎么", "这个", "那个", "我们", "你们", "他们",
    "不是", "就是", "还是", "然后", "所以", "但是", "因为", "如果", "已经",
    "今天", "现在", "时候", "问题", "东西", "事情", "知道", "觉得", "应该",
}


def phrases(text: str, lo: int = 2, hi: int = 10) -> list[str]:
    """切出候选短语。太短的没信息量，太长的塞不进预算。"""
    out = []
    for seg in PHRASE_SPLIT.split(text or ""):
        seg = seg.strip()
        if not (lo <= len(seg) <= hi):
            continue
        if seg.isdigit() or seg in STOP_PHRASES:
            continue
        # 纯符号/纯英文字母的片段对判断「怎么说话」没帮助
        if not any("\u4e00" <= ch <= "\u9fff" for ch in seg):
            continue
        out.append(seg)
    return out


def subphrases(seg: str, lo: int = 2, hi: int = 3) -> list[str]:
    """把片段切成 2~3 字的滑窗，用来抓「嵌在句子里」的口头禅。

    只按标点切是不够的：张总说「我这边搞不定」「还是搞不定就找你」，真正的口头禅
    「搞不定」横跨两种上下文，整段短语统计永远抓不到它。

    噪音靠阈值挡：真实口头禅会重复十几次，「边搞定」「还是搞」这类只出现一两次，
    在 member_term_min（默认 3）下面自然被过滤。所以不做更聪明的切分——中文没有
    分词器时，滑窗 + 高阈值是最省事又够准的做法。
    """
    if len(seg) > 12:
        return []          # 更长的片段本身已经不像口头禅了
    out = []
    for n in range(lo, min(hi, len(seg)) + 1):
        for i in range(len(seg) - n + 1):
            piece = seg[i:i + n]
            if piece in STOP_PHRASES:
                continue
            # 「70」「0度」这种带数字的碎片不进词表，灌进去只会污染统计
            if not any("\u4e00" <= ch <= "\u9fff" for ch in piece):
                continue
            out.append(piece)
    return out


def _hour_bit(ts: float) -> int:
    return 1 << datetime.fromtimestamp(ts, TZ).hour


def _span_text(first: float, last: float, now: float) -> str:
    """把「认识多久、还在不在」说成一句人话。"""
    if not first:
        return ""
    days = (now - first) / 86400
    if days < 1:
        return "今天刚冒头"
    if days < 7:
        return f"认识 {int(days)} 天"
    if days < 60:
        return f"认识 {int(days // 7)} 周"
    if days < 730:
        return f"认识 {int(days // 30)} 个月"
    return f"认识 {int(days // 365)} 年"


def _active_hours(mask: int) -> str:
    """24 位掩码 → 「常在下午/晚上」这种说法。"""
    if not mask:
        return ""
    buckets = {"凌晨": (0, 6), "上午": (6, 12), "下午": (12, 18), "晚上": (18, 24)}
    best, best_n = "", -1
    for name, (lo, hi) in buckets.items():
        n = sum(1 for h in range(lo, hi) if mask & (1 << h))
        if n > best_n:
            best, best_n = name, n
    return f"常在{best}" if best_n > 0 else ""


def _dedupe_terms(rows, limit: int) -> list[str]:
    """按次数排序后压掉互为子串的碎片。

    滑窗会把「搞不定」和「不定」「搞不」同时记进去。如果短的是已选长词的子串、
    且次数没明显更多，说明它只是碎片，丢掉——否则会输出「搞不定/不定/搞不」，
    看着像程序坏了。反过来，如果短词次数远高于长词，说明长词才是偶然组合，替换掉。
    """
    picked: list[tuple[str, int]] = []
    for r in rows:
        t, n = r["term"], int(r["n"])
        if any(t != p and t in p and n <= pn * 1.5 for p, pn in picked):
            continue
        picked = [(p, pn) for p, pn in picked if not (p in t and pn <= n)]
        picked.append((t, n))
        if len(picked) >= int(limit):
            break
    return [t for t, _ in picked]


class Portrait:
    """一个群一份画像。所有方法都在 worker 线程里调用，单线程访问 SQLite。"""

    def __init__(self, path: str, cfg, now: float | None = None):
        self.path = path
        self.cfg = cfg
        self._ready = False       # 库打开成功才算可用
        self._pending = 0
        self._batch = 20          # 攒 20 次改动提交一次，别每条消息都 fsync
        self.conn = None
        # 构造时就明确关掉的话，连库都不建——不落一个空文件让人以为它在工作
        if cfg is not None and not cfg.get("portrait.enabled", True):
            return
        try:
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            self.conn = sqlite3.connect(path)
            self.conn.row_factory = sqlite3.Row
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.executescript(SCHEMA)
            self.conn.commit()
            self._ready = True
        except Exception as e:
            # 画像挂了不能让机器人起不来：它只是让回复更像人，不是主流程
            print(f"[portrait] 打不开 {path}（{e}），本次运行不记画像")
            self.conn = None

    @property
    def enabled(self) -> bool:
        """动态读开关。

        不能在构造时把配置快照下来：那样 `#设置 画像 关` 要重启才生效，
        而这个项目的所有设置都是「改完立刻生效」，多一个例外就多一个坑。
        """
        if not self._ready or self.conn is None:
            return False
        if self.cfg is None:
            return True
        return bool(self.cfg.get("portrait.enabled", True))

    # ── 采集 ─────────────────────────────────────────────
    def observe(self, gid: str, qq: str, nick: str, text: str, ts: float,
                at_list: list[str] | None = None, to_qq: str = "") -> None:
        """每条群消息调一次。纯 SQL，不调模型，正常耗时在 1 毫秒以内。

        at_list  这条消息 @ 了谁（关系的最强信号）
        to_qq    这条消息在回复谁（引用回复，次强信号）
        """
        if not self.enabled or not self.conn or not qq:
            return
        try:
            self._observe(gid, qq, nick, text, ts, at_list or [], to_qq)
            self._pending += 1
            if self._pending >= self._batch:
                self.conn.commit()
                self._pending = 0
        except Exception as e:
            # 画像是附加价值，出错只打一行，绝不打断回复
            print(f"  [portrait] 记录失败（不影响回复）: {type(e).__name__}: {e}")

    def _observe(self, gid, qq, nick, text, ts, at_list, to_qq):
        gid, qq = str(gid), str(qq)
        text = (text or "").strip()
        c = self.conn
        # 单条 UPSERT：第一次出现就插，之后累加。用 ON CONFLICT 而不是先查再写，
        # 少一次往返，也不会在两个分支里写两份字段。
        c.execute(
            "INSERT INTO members_profile(gid,qq,nick,msg_n,char_n,first_at,last_at,hours)"
            " VALUES(?,?,?,1,?,?,?,?)"
            " ON CONFLICT(gid,qq) DO UPDATE SET"
            "  nick=CASE WHEN excluded.nick<>'' THEN excluded.nick ELSE members_profile.nick END,"
            "  msg_n=msg_n+1, char_n=char_n+?,"
            "  first_at=CASE WHEN first_at=0 THEN excluded.first_at ELSE first_at END,"
            "  last_at=MAX(last_at, excluded.last_at),"
            "  hours=hours|?",
            (gid, qq, nick or "", len(text), ts, ts, _hour_bit(ts),
             len(text), _hour_bit(ts)))

        # 这个人的口头禅：整段短语 + 2~3 字滑窗，前者抓「含水率超标」，后者抓
        # 「搞不定」这种嵌在句子里的短词。两者都进同一张表，展示时再去重。
        ps = phrases(text)
        cands = set(ps)
        for p in ps:
            cands.update(subphrases(p))

        for p in cands:
            c.execute(
                "INSERT INTO member_terms(gid,qq,term,n,last_at) VALUES(?,?,?,1,?)"
                " ON CONFLICT(gid,qq,term) DO UPDATE SET n=n+1, last_at=MAX(last_at,excluded.last_at)",
                (gid, qq, p, ts))

        # 群表达：全群共用一份，用来知道「这个群说话是什么调调」
        for p in cands:
            c.execute(
                "INSERT INTO group_terms(gid,term,n,first_at,last_at) VALUES(?,?,1,?,?)"
                " ON CONFLICT(gid,term) DO UPDATE SET n=n+1, last_at=MAX(last_at,excluded.last_at)",
                (gid, p, ts, ts))

        # 关系：@ 是显式的，引用回复也是显式的，两者都记。机器人的号不记（那是
        # 另一个维度，走 at_bot_n，混进来会把「谁跟谁熟」算歪）。
        self_id = str(getattr(self.cfg, "self_qq", "") or "")
        for target in at_list:
            target = str(target)
            if target and target != qq and target != self_id:
                self._bump_relation(gid, qq, target, ts)
                self._bump_relation(gid, target, qq, ts)   # 互动的对称性
        if to_qq and to_qq != qq and to_qq != self_id:
            self._bump_relation(gid, qq, to_qq, ts)

    def _bump_relation(self, gid, a, b, ts):
        self.conn.execute(
            "INSERT INTO relations(gid,a,b,n,last_at) VALUES(?,?,?,1,?)"
            " ON CONFLICT(gid,a,b) DO UPDATE SET n=n+1, last_at=MAX(last_at,excluded.last_at)",
            (gid, a, b, ts))

    def note_feed(self, gid: str, qq: str, ts: float) -> None:
        if not self.enabled or not self.conn or not qq:
            return
        try:
            self.conn.execute(
                "UPDATE members_profile SET feed_n=feed_n+1 WHERE gid=? AND qq=?", (str(gid), str(qq)))
            self.conn.commit()
        except Exception as e:
            print(f"  [portrait] 记投喂失败: {e}")

    def note_at_bot(self, gid: str, qq: str) -> None:
        if not self.enabled or not self.conn or not qq:
            return
        try:
            self.conn.execute(
                "UPDATE members_profile SET at_bot_n=at_bot_n+1 WHERE gid=? AND qq=?", (str(gid), str(qq)))
        except Exception as e:
            print(f"  [portrait] 记喊人失败: {e}")

    def note_got(self, gid: str, qq: str) -> None:
        """机器人回过他一次。用来判断「他是不是常跟我说话的人」。"""
        if not self.enabled or not self.conn or not qq:
            return
        try:
            self.conn.execute(
                "UPDATE members_profile SET got_n=got_n+1 WHERE gid=? AND qq=?", (str(gid), str(qq)))
        except Exception as e:
            print(f"  [portrait] 记回复失败: {e}")

    def flush(self) -> None:
        if self.conn:
            try:
                self.conn.commit()
            except Exception:
                pass

    # ── 取用（拼注入块）───────────────────────────────────
    def member_card(self, gid: str, qq: str, now: float | None = None) -> str:
        """这个人的一句话介绍。没有记录时返回空串，绝不编。"""
        if not self.enabled or not self.conn or not qq:
            return ""
        now = time.time() if now is None else now
        try:
            r = self.conn.execute(
                "SELECT * FROM members_profile WHERE gid=? AND qq=?", (str(gid), str(qq))).fetchone()
            if not r:
                return ""
            rel = self._rel_text(r)
            bits = []
            # 只说过一两句的人，硬写「今天刚冒头、常在上午」等于什么都没说，
            # 白占预算还容易让模型编出「这是老朋友」。这类人只在有关系时才提。
            if int(r["msg_n"] or 0) >= 3:
                bits.append(f"说过 {r['msg_n']} 次话")
                span = _span_text(r["first_at"], r["last_at"], now)
                if span:
                    bits.append(span)
                act = _active_hours(r["hours"])
                if act:
                    bits.append(act)
                terms = self._top_terms(
                    gid, qq, limit=2,
                    min_n=int(self.cfg.get("portrait.member_term_min", 3)))
                if terms:
                    bits.append("口头禅「" + "」「".join(terms) + "」")
            out = "，".join(bits)
            if rel:
                out = (out + "。" if out else "") + rel
            return out
        except Exception as e:
            print(f"  [portrait] 取画像失败: {e}")
            return ""

    def _top_terms(self, gid: str, qq: str, limit: int = 3, min_n: int = 3) -> list[str]:
        """取口头禅，压掉「搞不定/不定/搞不」这类互为子串的碎片。

        长度卡在 6 字以内：口头禅是词不是句子。整句高频通常说明他在反复说同一件事
        （测试里 20 条一样的话会把「今天那个料又断丝了」顶上来），那是话题不是口癖，
        塞进「口头禅」里很别扭。
        """
        rows = self.conn.execute(
            "SELECT term, n FROM member_terms WHERE gid=? AND qq=? AND n>=?"
            " AND length(term)<=6"
            " ORDER BY n DESC, length(term) DESC LIMIT 24",
            (str(gid), str(qq), int(min_n))).fetchall()
        return _dedupe_terms(rows, int(limit))

    def _rel_text(self, row) -> str:
        """把「喂过几次、喊过几次」说成一句关系判断。"""
        feed = int(row["feed_n"] or 0)
        got = int(row["got_n"] or 0)
        atb = int(row["at_bot_n"] or 0)
        bits = []
        if feed >= 5:
            bits.append(f"喂过你 {feed} 碗饭，是老朋友了")
        elif feed > 0:
            bits.append(f"喂过你 {feed} 碗饭")
        if got >= 20:
            bits.append("跟你说话最多的人之一")
        elif got >= 5:
            bits.append("跟你挺熟")
        if atb >= 10:
            bits.append(f"喊过你 {atb} 次")
        return "，".join(bits)

    def relationship(self, gid: str, a: str, b: str) -> tuple[str, int]:
        """a 跟 b 的互动次数与说法。用于「你俩熟不熟」和 #人物 命令。"""
        if not self.enabled or not self.conn:
            return "", 0
        try:
            r = self.conn.execute(
                "SELECT n FROM relations WHERE gid=? AND a=? AND b=?", (str(gid), str(a), str(b))).fetchone()
            n = int(r["n"]) if r else 0
            if n >= 30:
                return "很熟", n
            if n >= 8:
                return "认识", n
            if n >= 1:
                return "打过照面", n
            return "", 0
        except Exception:
            return "", 0

    def group_style(self, gid: str, limit: int = 4) -> list[str]:
        """这个群反复出现的说法。数量够了才算「这个群的调调」。

        长度卡 8 字：再长的基本是某句完整发言，占预算又不像「说法」。
        """
        if not self.enabled or not self.conn:
            return []
        try:
            min_n = int(self.cfg.get("portrait.term_min", 5))
            rows = self.conn.execute(
                "SELECT term, n FROM group_terms WHERE gid=? AND n>=? AND length(term)<=8"
                " ORDER BY n DESC, length(term) DESC LIMIT 40",
                (str(gid), min_n)).fetchall()
            return _dedupe_terms(rows, int(limit))
        except Exception:
            return []

    def inject(self, gid: str, qq: str, nick: str = "",
               now: float | None = None, budget: int | None = None) -> str:
        """拼成提示词里的一段。没有内容就返回空串，让调用方保持原样。

        预算按字符粗控（中文 1 字≈1 token），超了宁可少说一条，也不截半个词。
        """
        if not self.enabled or not self.cfg.get("portrait.inject", True):
            return ""
        now = time.time() if now is None else now
        budget = int(self.cfg.get("portrait.budget", 120) if budget is None else budget)
        parts, used = [], 0

        card = self.member_card(gid, qq, now)
        if card:
            line = f"这个人：{card}"
            if len(line) <= budget:
                parts.append(line)
                used += len(line)

        style = self.group_style(gid)
        if style:
            line = "群里常这么说：" + " / ".join(style)
            if used + len(line) <= budget:
                parts.append(line)

        selftxt = self.self_card(gid)
        if selftxt and used + len(selftxt) + 8 <= budget:
            parts.append(selftxt)

        return "\n".join(parts)

    # ── 自我认知（唯一花 token 的部分，默认关闭）──────────────
    def self_card(self, gid: str) -> str:
        if not self.enabled or not self.conn:
            return ""
        try:
            rows = self.conn.execute(
                "SELECT text FROM self_notes WHERE gid=? ORDER BY made_at DESC LIMIT ?",
                (str(gid), int(self.cfg.get("portrait.self_keep", 3)))).fetchall()
            if not rows:
                return ""
            return "关于我自己：" + "；".join(r["text"] for r in rows)
        except Exception:
            return ""

    def maybe_reflect(self, gid: str, chat_fn, llm_args, now: float | None = None) -> str:
        """攒够消息就让模型总结一次「我在这个群是什么处境」。

        chat_fn / llm_args 由调用方传进来，本模块不直接依赖网络层——这样
        测试时可以塞一个假模型，也避免 portrait 与 memory 互相 import。

        默认关闭（portrait.self_enabled=false）：这是一天一次的低频调用，
        但开着就一定有成本，值不值得由使用者自己定。
        """
        if not self.enabled or not self.conn:
            return ""
        if not self.cfg.get("portrait.self_enabled", False):
            return ""
        now = time.time() if now is None else now
        try:
            # 门槛看「有没有足够的料」：至少两个人、至少 20 句。
            # 只看人数会把小群永远排除（三个人的群照样有自己的氛围），
            # 只看句数又会让一个人在自言自语时总结出「他们」。
            row = self.conn.execute(
                "SELECT COUNT(*) c, COALESCE(SUM(msg_n),0) m FROM members_profile WHERE gid=?",
                (str(gid),)).fetchone()
            people, msgs = int(row["c"] or 0), int(row["m"] or 0)
            last = self.conn.execute(
                "SELECT made_at FROM self_notes WHERE gid=? ORDER BY made_at DESC LIMIT 1",
                (str(gid),)).fetchone()
            # 硬冷却：就算调用方算错了频率，也不会短时间内反复烧 token
            if last and now - float(last["made_at"]) < 6 * 3600:
                return ""
            if people < 2 or msgs < 20:
                return ""
        except Exception:
            return ""

        try:
            terms = self.group_style(gid, limit=8)
            top = self.conn.execute(
                "SELECT nick,msg_n,feed_n,got_n FROM members_profile WHERE gid=?"
                " ORDER BY msg_n DESC LIMIT 5", (str(gid),)).fetchall()
            who = "、".join(f"{r['nick'] or '某人'}({r['msg_n']}句)" for r in top)
            prompt = (
                f"你在一个 QQ 群里当「大肥鱼」。群里常出现的说法：{'、'.join(terms) or '（还没摸清）'}。\n"
                f"说话最多的人：{who or '（没有）'}。\n"
                "用三句话总结：你在这些人里是什么处境、他们对你的态度、你该怎么跟他们相处。\n"
                "每句不超过 20 字，只输出三句，用「；」分隔，不要编号，不要解释。"
            )
            out = chat_fn([{"role": "user", "content": prompt}], llm_args,
                          temperature=0.6, max_tokens=120)
            text = " ".join((out or "").split())
            if not text:
                return ""
            pieces = [p.strip() for p in text.replace("\n", "；").split("；") if p.strip()][:3]
            if not pieces:
                return ""
            self.conn.execute("DELETE FROM self_notes WHERE gid=?", (str(gid),))
            for p in pieces:
                self.conn.execute(
                    "INSERT INTO self_notes(gid,text,made_at) VALUES(?,?,?)", (str(gid), p[:60], now))
            self.conn.commit()
            print(f"  [portrait] 自我认知更新：{'；'.join(pieces)}")
            return "；".join(pieces)
        except Exception as e:
            print(f"  [portrait] 自我总结失败（不影响回复）: {type(e).__name__}: {e}")
            return ""

    # ── 运维 ─────────────────────────────────────────────
    def stats(self, gid: str) -> str:
        if not self.enabled or not self.conn:
            return "画像：关"
        try:
            r = self.conn.execute(
                "SELECT COUNT(*) c, SUM(msg_n) m FROM members_profile WHERE gid=?", (str(gid),)).fetchone()
            t = self.conn.execute("SELECT COUNT(*) c FROM group_terms WHERE gid=?", (str(gid),)).fetchone()
            rel = self.conn.execute("SELECT COUNT(*) c FROM relations WHERE gid=?", (str(gid),)).fetchone()
            people = int(r["c"] or 0)
            msgs = int(r["m"] or 0)
            return (f"画像：{people} 人 / {msgs} 句 / 群说法 {t['c']} 个 / 关系 {rel['c']} 对"
                    f" / 自我认知{'开' if self.cfg.get('portrait.self_enabled') else '关'}")
        except Exception as e:
            return f"画像：读取失败（{type(e).__name__}）"

    def top_members(self, gid: str, limit: int = 5) -> list[dict]:
        if not self.enabled or not self.conn:
            return []
        try:
            rows = self.conn.execute(
                "SELECT nick,qq,msg_n,feed_n,got_n FROM members_profile WHERE gid=?"
                " ORDER BY msg_n DESC LIMIT ?", (str(gid), int(limit))).fetchall()
            return [dict(r) for r in rows]
        except Exception:
            return []

    def find_member(self, gid: str, kw: str) -> dict | None:
        """按 QQ 号精确找，否则按昵称模糊找（取说话最多的那个）。

        昵称不唯一是常态——群里三个「小王」很正常，所以模糊匹配按发言量排序，
        取最活跃的那个，并在命令回显里带上 QQ 号让人自己核对。
        """
        if not self.enabled or not self.conn or not kw:
            return None
        try:
            kw = kw.strip()
            r = self.conn.execute(
                "SELECT nick,qq FROM members_profile WHERE gid=? AND qq=?",
                (str(gid), kw)).fetchone()
            if r:
                return dict(r)
            r = self.conn.execute(
                "SELECT nick,qq FROM members_profile WHERE gid=? AND nick LIKE ?"
                " ORDER BY msg_n DESC LIMIT 1", (str(gid), f"%{kw}%")).fetchone()
            return dict(r) if r else None
        except Exception:
            return None

    def prune(self, gid: str, keep_terms: int = 400, min_n: int = 2) -> str:
        """清理只出现过一次的长尾短语。群说法会无限增长，得定期收。"""
        if not self.enabled or not self.conn:
            return "画像未启用"
        try:
            cut = self.conn.execute(
                "DELETE FROM group_terms WHERE gid=? AND n<? AND term NOT IN ("
                " SELECT term FROM group_terms WHERE gid=? ORDER BY n DESC LIMIT ?)",
                (str(gid), int(min_n), str(gid), int(keep_terms)))
            cut2 = self.conn.execute(
                "DELETE FROM member_terms WHERE gid=? AND n<?", (str(gid), int(min_n)))
            self.conn.commit()
            return f"清理：群说法 -{cut.rowcount if cut.rowcount > 0 else 0}，个人词 -{cut2.rowcount if cut2.rowcount > 0 else 0}"
        except Exception as e:
            return f"清理失败：{e}"

    def close(self) -> None:
        if self.conn:
            try:
                self.conn.commit()
                self.conn.close()
            except Exception:
                pass
