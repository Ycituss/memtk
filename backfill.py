#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""backfill.py — 把记忆库里的历史消息灌进画像，顺便回填向量

为什么需要它：
  画像是「每来一条消息记一笔」长出来的。但升级到 1.2.0 之前，那些消息早就
  躺在 qq_memory.db 里了（一个群四年、几十万条），画像却只能从部署那天开始
  从零长。等于手上有一整柜档案，却从头认识每个人。

它只做三件事，都不动记忆库的正文：
  1) 扫历史消息 → members_profile（说话次数、活跃时段、首末时间）
  2) 扫历史消息 → relations（@ 谁、回复谁；引用关系历史里还原不出来，只算 @）
  3) 可选：给 memories 批量生成向量（--embed），让语义检索真正可用

词表（口头禅、群说法）默认只从最近一段时间的消息里学：
  四十万条消息做 2~3 字滑窗，会产生上千万行绝大多数只出现一次的碎片，
  既慢又污染统计。要全量就显式 --terms-all。

用法：
  python backfill.py --config /data/bot_config.json
  python backfill.py --config /data/bot_config.json --scope group:123456 --limit 50000
  python backfill.py --config /data/bot_config.json --dry-run
  python backfill.py --config /data/bot_config.json --embed-only --embed-limit 2000
"""

import argparse
import json
import os
import re
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone

TZ_CN = timezone(timedelta(hours=8))

# 记忆库里的原始格式是 "A: 内容"。开头那个不是 QQ 号，是 qq_import.make_uid()
# 生成的极短代号（A、B、…、AA）——真正的 QQ 号在 members 表里，必须反查。
# 这一点很容易看错：库里写着 "B: 艹，2/2"，B 只是第 2 个进群的人。
UID_RE = re.compile(r"^\s*([A-Z]{1,3})\s*[:：]\s*(.*)$", re.S)
# 历史语料里的 @ 大多已经被转成纯文本（"@五月 啊，咋了"），不是 CQ 码，
# 所以还要按昵称反查一次。同名的人只能取最活跃的那个，关系本来就是近似。
CQ_AT_RE = re.compile(r"\[CQ:at,qq=(\d{5,12})[^\]]*\]")
AT_NICK_RE = re.compile(r"@([^\s@，,。！？!?]{1,16})")
# 机器人自己的回复在库里用同一个 uid 体系，只能靠 --self-id 显式排掉


def _row_ts(row) -> float:
    """这条记忆真正发生的时间。

    1.2.5 之前 memory.add() 只会写 time.time()，于是 2022~2024 的四十万条
    聊天记录 created_at 全等于「导入那一刻」：画像对每个老成员都说「认识
    3 天」，半衰期衰减也算不出谁早谁晚（三年前的口癖和昨天的等价）。
    真实时间一直躺在 meta{"ts": "2022-02-16 21:33:45"} 里，导入时写进去的，
    只是从来没被读过。
    """
    try:
        d = json.loads(row["meta"] or "{}")
        s = str(d.get("ts") or "").strip()
        if s:
            return datetime.strptime(s, "%Y-%m-%d %H:%M:%S").replace(
                tzinfo=TZ_CN).timestamp()
    except Exception:
        pass
    return float(row["created_at"] or 0)


def _fix_time(db: str, dry_run: bool = False) -> tuple[int, int]:
    """把 memories.created_at 按 meta.ts 重写成「这条消息真正发生的时间」。

    只改 created_at，last_used_at / updated_at 一律不动。这不是保守，是必须：
    consolidate 删「短碎话」的唯一依据是 last_used_at，四十万条老消息如果被
    标成「2022 年就没再用过」，下一次每日整理会按衰减阈值把它们成批删掉——
    那是原始语料，删了就永远找不回来。

    返回值 (扫了多少条 note, 改了多少条)。
    """
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    n = fixed = 0
    try:
        rows = conn.execute("SELECT id, created_at, meta FROM memories WHERE kind='note'")
        for r in rows:
            n += 1
            ts = _row_ts(r)
            if not ts or abs(ts - float(r["created_at"] or 0)) < 1:
                continue
            fixed += 1
            if not dry_run:
                conn.execute("UPDATE memories SET created_at=? WHERE id=?", (ts, r["id"]))
                if fixed % 5000 == 0:
                    conn.commit()
                    print(f"  已修 {fixed} 条…", flush=True)
        if not dry_run:
            conn.commit()
    finally:
        conn.close()
    return n, fixed


def _data_dir(cfg_path: str) -> str:
    return os.path.dirname(os.path.abspath(cfg_path)) or "."


class _ForcePortraitCfg:
    """回填时强制认为画像开着。

    有人可能把 portrait.enabled 关了（只想记录不想注入）。那不该妨碍回填——
    回填恰恰是「把过去的料补上」，补完他想开就开。所以这里包一层，
    只对 portrait.enabled 恒返回 True，其余照原样。
    """

    def __init__(self, cfg):
        self._c = cfg

    def get(self, path, default=None):
        if path == "portrait.enabled":
            return True
        return self._c.get(path, default)

    def __getattr__(self, name):
        return getattr(self._c, name)


def _members(members_db: str) -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
    """从成员库拿三张表：uid→QQ、uid→昵称、昵称→QQ。"""
    uid2qq: dict[str, str] = {}
    uid2nick: dict[str, str] = {}
    nick2qq: dict[str, str] = {}
    if not members_db or not os.path.exists(members_db):
        return uid2qq, uid2nick, nick2qq
    try:
        conn = sqlite3.connect(f"file:{members_db}?mode=ro", uri=True)
        for r in conn.execute(
                "SELECT uid, qq, nick_last, msg_count FROM members"
                " ORDER BY msg_count ASC"):
            uid, qq, nick = str(r[0] or ""), str(r[1] or ""), str(r[2] or "")
            if not uid or not qq:
                continue
            uid2qq[uid] = qq
            uid2nick[uid] = nick
            # 按 msg_count 升序写入，后写的覆盖先写的 → 重名时保留最活跃的那个
            if nick:
                nick2qq[nick] = qq
        conn.close()
    except Exception as e:
        print(f"  成员库读不了（不影响计数）：{type(e).__name__}: {e}")
    return uid2qq, uid2nick, nick2qq


_WARNED: set[str] = set()


def _pick_gid(scope: str, cfg, override: str = "") -> str:
    """决定这条 scope 的数据该记到哪个 gid 上。

    这里原来写的是 scope.split(":")[-1]，也就是「把 scope 名当群号用」。
    默认 scope 是 group:bt（qq_chat.py 的 --scope 默认值），于是四十万条历史
    全记在 gid='bt' 名下；运行时用的却是 QQ 事件里的真实 group_id。两边永远
    对不上，表现是回填日志说「482 人」、#状态 说「画像：0 人」。

    现在的顺序，从最可信到最不可信：
      1. --gid 显式指定
      2. 配置 record.group（#设置 归属群，一次填好，以后都对）
      3. groups + listen_only 合起来只有一个群 —— 唯一没有歧义的情况
      4. 以上都没有，退回 scope 末段；它若不是群号，明确警告

    第 4 步不再「猜第一个群」：主群常常是只听不说的那个，按顺序取第一个
    恰好会取到测试群，比不猜更糟。
    """
    if override:
        return str(override).strip()

    declared = ""
    try:
        declared = str(cfg.get("record.group", "") or "").strip()
    except Exception:
        declared = ""
    if declared:
        return declared

    gs: list[str] = []
    try:
        gs = [str(x).strip() for x in (cfg.groups() or [])]
        gs += [str(x).strip() for x in (cfg.listen_only() or [])]
    except Exception:
        gs = []
    # 去重但不打乱顺序；groups 和 listen_only 可能都写着同一个号
    gs = [x for x in dict.fromkeys(gs) if x]
    if len(gs) == 1:
        return gs[0]

    tail = scope.split(":", 1)[-1] if ":" in scope else scope
    if not tail.isdigit() and scope not in _WARNED:
        _WARNED.add(scope)
        print(f"警告：scope「{scope}」的 {tail!r} 不是群号，这些数据会记到 gid={tail!r} 上，"
              f"而运行时查的是真实群号——#状态 会显示「画像：0 人」，看起来像回填没跑。")
        if len(gs) > 1:
            # 两个群都在看时绝不替用户挑：主群往往是只听不说的那个，
            # 按顺序取「第一个」多半取到的是测试群，比不猜更糟。
            print(f"      你现在看着 {len(gs)} 个群（{'、'.join(gs)}），回填分不出这批历史"
                  f"属于哪个，得你指定：")
            print(f"        · 群里发「#设置 归属群 <主群号>」，以后回填自动认")
            print(f"        · 这次加 --gid <主群号>")
        else:
            print(f"      修法（二选一）：")
            print(f"        · 群里发「#设置 归属群 {gs[0] if gs else '<主群号>'}」，以后回填自动认")
            print(f"        · 这次直接加 --gid {gs[0] if gs else '<主群号>'}")
    return tail



def _all_nicks(members_db: str) -> set[str]:
    """成员库里出现过的**全部**昵称，含历史。

    为什么不能只用 nick_last：实测 66.9% 的号换过名字，最多的换过 69 个。
    2022 年的聊天记录里 @ 的是当年的名字，拿今天的昵称表去剥，一个都剥不掉。
    nick_history 里恰好留着每个号用过的所有名字，正好拿来当剥离词典。
    """
    out: set[str] = set()
    if not members_db or not os.path.exists(members_db):
        return out
    try:
        conn = sqlite3.connect(f"file:{members_db}?mode=ro", uri=True)
        for r in conn.execute("SELECT DISTINCT nick FROM nick_history"):
            n = str(r[0] or "").strip()
            # 一个字以内的「昵称」没有辨识度，拿它剥会把正文里的同字一起删掉
            if len(n) >= 2:
                out.add(n)
        conn.close()
    except Exception as e:
        print(f"  历史昵称读不了（不影响计数）：{type(e).__name__}: {e}")
    return out


# 引用块被切开以后会产生的碎片。它们本身不是人话，是 [回复 张三] 的残骸。
_SCRUB_WORDS = {"回复", "回复消息", "回复内容", "图片", "表情", "语音", "视频", "文件"}

# 切短语用的分隔符，和 portrait.PHRASE_SPLIT 同一套口径
_SEG_SPLIT = re.compile(r"[，。！？、；：\s,.!?;:~…/\[\]（）()\"'“”‘’【】《》<>]+")


def _nick2qq(members_db: str) -> dict[str, str]:
    """昵称 → QQ。同名多号时取用得最多的那个（cnt），再并列取最近出现的。"""
    out: dict[str, str] = {}
    if not members_db or not os.path.exists(members_db):
        return out
    try:
        conn = sqlite3.connect(f"file:{members_db}?mode=ro", uri=True)
        rows = conn.execute(
            "SELECT nick,qq,cnt,seen_at FROM nick_history"
            " ORDER BY cnt DESC, seen_at DESC").fetchall()
        conn.close()
        for nick, qq, _cnt, _seen in rows:
            n = str(nick or "").strip()
            if len(n) >= 2 and n not in out:
                out[n] = str(qq)
    except Exception as e:
        print(f"  昵称历史读不了：{type(e).__name__}: {e}")
    return out


def _mine_alias(pf, src, scope: str, gid: str, nick2qq: dict[str, str],
                dry_run: bool = False, min_n: int = 3, show: int = 20) -> int:
    """从历史里挖「互相怎么叫」。

    原理只有一条：**@ 了谁，紧跟在他名字后面那几个字，往往就是叫他的另一
    种方式**。
        @老张 印刷佬你这批料不行   → 「印刷佬」是老张的称呼
        @印刷佬 老张你看看这个     → 「老张」是印刷佬的称呼
    这一段是纯字符串统计，不调模型。

    三道过滤，缺一个结果就会全是噪音：
      1. 候选必须已经是这个群里反复出现的说法（group_terms n>=2）。
         「你这批」「这个料」这类一次性的词进不来。
      2. 同一个人对同一个候选至少出现 min_n 次。一次算巧合。
      3. **这个候选有 70% 以上都指向同一个人**。「老哥」会同时 @ 七八个人，
         这种泛称一律丢掉——它本来就不是某个人的名字。

    挖出来只当候选：conf 给到 0.55 以上，注入提示词时够用；#人物 称呼 里
    会标「挖出来的」，删错了发一句命令就好。
    """
    from portrait import COMMON_WORDS, STOP_PHRASES, nick_hit

    if not pf.conn:
        print("画像库没打开")
        return 1
    if not nick2qq:
        print("成员库没有昵称历史，挖不了（需要 <db>.members.db）")
        return 1

    # 已有的称呼先读进来，别重复挖
    known = {(r["alias"], r["qq"]) for r in pf.conn.execute(
        "SELECT alias,qq FROM aliases WHERE gid=?", (str(gid),))}
    try:
        terms = {r[0]: int(r[1]) for r in pf.conn.execute(
            "SELECT term,n FROM group_terms WHERE gid=? AND n>=2", (str(gid),))}
    except Exception:
        terms = {}
    if not terms:
        print("这个群还没有群说法表，先跑一遍回填（--terms-all）再挖")
        return 1

    max_len = max((len(k) for k in nick2qq), default=0)
    pairs: dict[str, dict[str, int]] = {}
    scanned = 0
    for r in src.execute(
            "SELECT text FROM memories WHERE kind='note' AND scope=? AND text LIKE '%@%'",
            (scope,)):
        scanned += 1
        body = r["text"] or ""
        body = body.split(":", 1)[1] if ":" in body else body
        for seg in body.split(" / "):
            if seg.count("@") + seg.count("＠") != 1:
                continue          # 一条消息里 @ 了两个人，指代不清，跳过
            i = seg.find("@") if "@" in seg else seg.find("＠")
            if i < 0:
                continue
            # 从长到短试，找回 @ 的是谁（昵称里可能有空格、可能有别人的前缀）
            qq, used = "", 0
            for L in range(min(max_len, len(seg) - i - 1), 0, -1):
                hit = nick2qq.get(seg[i + 1:i + 1 + L])
                if hit:
                    qq, used = hit, L
                    break
            if not qq:
                continue
            tail = seg[i + 1 + used:]
            first = _SEG_SPLIT.split(tail.lstrip(), 1)[0]
            # 紧跟名字的那几个字：从长到短找「群里真出现过的说法」
            for L in range(min(4, len(first)), 1, -1):
                cand = first[:L]
                if cand in terms and not nick_hit(cand, nick2qq) \
                        and cand not in COMMON_WORDS and cand not in STOP_PHRASES:
                    pairs.setdefault(cand, {})
                    pairs[cand][qq] = pairs[cand].get(qq, 0) + 1
                    break

    picked = []
    for cand, dist in pairs.items():
        total = sum(dist.values())
        if total < int(min_n):
            continue
        qq, n = max(dist.items(), key=lambda kv: kv[1])
        if n / total < 0.7:
            continue          # 泛称，谁都指
        if (cand, qq) in known:
            continue
        conf = round(min(0.85, 0.55 + 0.05 * (total - int(min_n))), 2)
        picked.append((cand, qq, n, total, conf))
    picked.sort(key=lambda x: (-x[3], x[0]))

    print(f"扫了 {scanned:,} 条带 @ 的记忆，候选 {len(picked)} 个"
          f"（扫描全量，判定看共现）")
    for cand, qq, n, total, conf in picked[:int(show)]:
        nm = pf.nick_of(gid, qq) or "?"
        print(f"  {cand:6s} → {nm}（{qq}）  指向率 {n}/{total}  conf {conf}")
    if len(picked) > int(show):
        print(f"  …还有 {len(picked) - int(show)} 个")

    if dry_run:
        print("\n（--dry-run，没写库。去掉它就真写进去）")
        return 0
    for cand, qq, _n, _t, conf in picked:
        pf.add_alias(gid, cand, qq, source="cooccur", conf=conf)
    print(f"\n写进 {len(picked)} 条称呼。查看：#人物 称呼；删错：#人物 称呼 删 某某")
    return 0


def _scrub(pf, nicks: set[str], dry_run: bool = False, show: int = 12) -> int:
    """清掉词表里已经混进去的昵称和引用块残渣。

    为什么要单独一个命令：清洗规则改了，存量数据不会自己变干净。四十万条
    回填跑完，group_terms 里有几万个词，其中一部分就是群昵称——「群里常这么说：
    小王 / 老李 / 阿晴」不是说话方式，是把花名册抄了一遍。重跑一遍回填要一个
    多小时，删几万行只要几秒。

    判定条件宁可宽一点：昵称、昵称的任意片段、带 @ 或方括号的残渣、引用块
    碎片。误删一条真口头禅的代价只是少一个词，留着一条昵称的代价是每次回复
    都在喊人名字。
    """
    from portrait import nick_hit

    if not pf.conn:
        print("画像库没打开，没法清洗")
        return 1

    def bad(t: str) -> bool:
        if not t:
            return True
        if "@" in t or "＠" in t or "CQ:" in t or "[" in t or "]" in t:
            return True
        if t in _SCRUB_WORDS or t.lstrip().startswith("回复"):
            return True
        return nick_hit(t, nicks)

    report = []
    for tbl in ("group_terms", "member_terms"):
        try:
            terms = [r[0] for r in pf.conn.execute(f"SELECT DISTINCT term FROM {tbl}")]
        except Exception as e:
            print(f"  {tbl} 读不了：{e}")
            continue
        hit = [t for t in terms if bad(t)]
        rows = 0
        for t in hit:
            if dry_run:
                rows += int(pf.conn.execute(
                    f"SELECT COUNT(*) FROM {tbl} WHERE term=?", (t,)).fetchone()[0])
            else:
                rows += pf.conn.execute(f"DELETE FROM {tbl} WHERE term=?", (t,)).rowcount
        report.append((tbl, len(terms), len(hit), rows))
        if hit and show:
            print(f"\n  {tbl} 前 {min(show, len(hit))} 个可疑词："
                  + "、".join(sorted(hit)[:show]))

    # 学出来的「表达」也可能整句带昵称（「@张三 你又说这个」），一并清掉：
    # 留着的话每次注入都会教模型喊一个具体的人。
    exp_hit = 0
    try:
        rows = pf.conn.execute("SELECT id, text FROM expressions").fetchall()
        for r in rows:
            body = str(r["text"] or "")
            if any(n and len(n) >= 2 and n in body for n in nicks) or "@" in body:
                exp_hit += 1
                if not dry_run:
                    pf.conn.execute("DELETE FROM expressions WHERE id=?", (r["id"],))
    except Exception:
        pass          # 老库没有 expressions 表，正常

    if not dry_run:
        pf.conn.commit()

    print("\n清洗结果：")
    for tbl, total, n_hit, rows in report:
        print(f"  {tbl:14s} {total:>7} 个词 → 命中 {n_hit:>5} 个，删除 {rows:>7} 行")
    if exp_hit:
        print(f"  {'expressions':14s} 命中 {exp_hit} 条" + ("（未删）" if dry_run else "，已删"))
    if dry_run:
        print("\n--dry-run：什么都没删，去掉这个参数才会真删")
    else:
        print("\n接着可以跑 #说法 / #人物 看效果，不用重跑回填。")
    return 0


def _fix_count(pf, src, uid2qq, scopes, cfg, override="", dry_run=False) -> int:
    """把「说话 N 条」从记忆块数改成真实消息条数。

    一条记忆是一个 chunk：同一个人连着说的几句被 " / " 拼在一起（见
    qq_import.build_chunk_text）——检索单元要比单条消息长一点才有上下文。
    回填最初每块只 +1，于是 msg_n 数的是「记忆块」而不是「发言」：实测某人
    341 块对应 424 条，少两成。#人物 读到 360 就觉得「我不可能只说这么点」。

    块内分隔符是固定的 " / "，数它就能还原条数。正文本身偶尔带 " / "
    （路径、日期）会让结果偏高一点点，但比系统性少两成好得多。
    """
    if not pf.conn:
        print("画像库没打开，没法修正")
        return 1

    from collections import defaultdict
    n_msg: dict[tuple[str, str], int] = defaultdict(int)
    n_block: dict[tuple[str, str], int] = defaultdict(int)
    skipped = 0
    for scope in scopes:
        gid = _pick_gid(scope, cfg, override)
        for r in src.execute(
                "SELECT text FROM memories WHERE scope=? AND kind='note'", (scope,)):
            m = UID_RE.match(r["text"] or "")
            if not m:
                skipped += 1
                continue
            qq = uid2qq.get(m.group(1), "")
            if not qq:
                skipped += 1
                continue
            n_msg[(gid, qq)] += m.group(2).count(" / ") + 1
            n_block[(gid, qq)] += 1

    if not n_msg:
        print("记忆库里没有可统计的块")
        return 1

    before: dict[tuple[str, str], int] = {}
    for k in n_msg:
        row = pf.conn.execute(
            "SELECT msg_n FROM members_profile WHERE gid=? AND qq=?", (k[0], k[1])).fetchone()
        before[k] = int(row["msg_n"] or 0) if row else 0

    if not dry_run:
        for (gid, qq), n in n_msg.items():
            pf.conn.execute(
                "UPDATE members_profile SET msg_n=? WHERE gid=? AND qq=?", (n, gid, qq))
        pf.conn.commit()

    tot_b, tot_a = sum(before.values()), sum(n_msg.values())
    print(f"\n修正结果（{'未写入' if dry_run else '已写入'}）：")
    print(f"  {sum(n_block.values()):,} 个记忆块 → 还原成 {tot_a:,} 条消息")
    if tot_b:
        print(f"  msg_n 合计 {tot_b:,} → {tot_a:,}（+{(tot_a - tot_b) / tot_b * 100:.1f}%）")
    if skipped:
        print(f"  跳过 {skipped:,} 条（解析不出 uid，或反查不到 QQ）")

    print("\n  差得最多的几个人：")
    for b, a, (gid, qq) in sorted(((before[k], n_msg[k], k) for k in n_msg),
                                 key=lambda x: x[1] - x[0], reverse=True)[:8]:
        row = pf.conn.execute(
            "SELECT nick FROM members_profile WHERE gid=? AND qq=?", (gid, qq)).fetchone()
        nm = (row["nick"] if row and row["nick"] else qq)[:14]
        print(f"    {nm:16s} {b:>6} → {a:>6} 条")
    if dry_run:
        print("\n--dry-run：什么都没写，去掉这个参数才会真改")
    return 0


def _regid(pf, old: str, new: str) -> int:
    """把画像库里 old 这个 gid 的全部数据改成 new。

    为什么需要它：1.2.1 及更早的回填把 scope 名（默认 bt）当 gid 写进库，
    而运行时查的是真实群号，两边对不上。数据本身是对的（482 人四十万句都在），
    只是挂错了门牌——改个名就能用，没必要重跑一个多小时。

    new 上如果已经有实时数据，先删掉：回填覆盖的是同一批人，留着会和
    UPDATE 撞主键。实时数据最多几条消息，回填的四十万条显然更值。
    """
    tables = ("members_profile", "member_terms", "relations", "group_terms",
              "self_notes", "expressions", "backfill_state")
    if not pf.conn:
        print("画像库没打开，没法改名")
        return 1
    old, new = str(old).strip(), str(new).strip()
    if not old or not new or old == new:
        print("--regid 要写成 旧:新，例如 bt:966348161")
        return 1
    try:
        pf.conn.execute("BEGIN")
        for t in tables:
            had = pf.conn.execute(f"SELECT COUNT(*) FROM {t} WHERE gid=?", (new,)).fetchone()[0]
            if had:
                print(f"  {t:16s} {new} 上原有 {had} 行实时数据，先清掉")
                pf.conn.execute(f"DELETE FROM {t} WHERE gid=?", (new,))
            n = pf.conn.execute(f"UPDATE {t} SET gid=? WHERE gid=?", (new, old)).rowcount
            print(f"  {t:16s} {old} → {new}：{n} 行")
        pf.conn.commit()
    except Exception as e:
        pf.conn.rollback()
        print(f"改名失败，已回滚（数据没动）: {type(e).__name__}: {e}")
        return 1
    print(f"\n{new}: {pf.stats(new)}")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="把历史消息灌进画像")
    ap.add_argument("--config", default="/data/bot_config.json")
    ap.add_argument("--db", default="", help="记忆库，默认 /data/qq_memory.db")
    ap.add_argument("--members", default="", help="成员库，默认 <db>.members.db")
    ap.add_argument("--scope", default="", help="只处理某个群，如 group:123456")
    # scope 是记忆库里的命名空间（默认 group:bt），画像是按「哪个群」存的。
    # 两者一旦不等（自定义 scope、从别处导入的库），回填的数据就全落到一个
    # 运行时永远查不到的 gid 上，表现为「回填说 482 人，#状态 说 0 人」。
    # 所以这里给一个直说「写到哪个群」的开关，默认还会自动认配置里的应答群。
    ap.add_argument("--gid", default="",
                    help="画像写到哪个群号（默认取配置里唯一的应答群）")
    # 已经按错的 gid 回填过（1.2.1 及更早），用这个改名，不重跑。
    ap.add_argument("--regid", default="",
                    help="把画像库里某个 gid 的数据改名，格式 旧:新，例如 bt:966348161")
    ap.add_argument("--since", default="", help="只处理这个时间之后的，如 2025-01-01")
    ap.add_argument("--limit", type=int, default=0, help="最多处理多少条（0=全部）")
    ap.add_argument("--self-id", default="", help="机器人自己的 QQ，给了就跳过它的发言")
    ap.add_argument("--terms-days", type=int, default=60,
                    help="词表只从最近多少天的消息里学（0=不学词表）")
    ap.add_argument("--terms-all", action="store_true", help="词表也对全部历史生效（很慢）")
    ap.add_argument("--batch", type=int, default=500, help="每多少条打印一次进度")
    ap.add_argument("--no-prune", dest="prune", action="store_false",
                    help="回填后不清理只出现过一次的短语（不建议）")
    ap.set_defaults(prune=True)
    ap.add_argument("--dry-run", action="store_true", help="只统计，不写库")
    ap.add_argument("--replay", action="store_true",
                    help="忽略水位，从头上重算（会把计数再加一遍，只在库被清空后该用）")
    ap.add_argument("--reset", action="store_true", help="清掉回填水位后退出")
    ap.add_argument("--fix-time", action="store_true",
                    help="按 meta 里的原始时间重写 created_at（老库导入时全写成了导入时刻）")
    ap.add_argument("--rebuild", action="store_true",
                    help="先删掉这个群的画像再重算（配合 --fix-time，让「认识多久」变对）")
    ap.add_argument("--scrub", action="store_true",
                    help="清掉词表里混进去的群昵称、@ 和引用块残渣（不重跑回填）")
    ap.add_argument("--fix-count", action="store_true",
                    help="把「说话 N 条」从记忆块数改成真实消息条数（不重跑回填）")
    ap.add_argument("--mine-alias", action="store_true",
                    help="从历史 @ 共现里挖「群里怎么叫某人」，写进称呼表（可配 --dry-run）")
    ap.add_argument("--alias-min", type=int, default=3,
                    help="挖称呼时，同一个人对同一个叫法至少几次才算（默认 3）")
    ap.add_argument("--embed", action="store_true", help="顺带给记忆生成向量")
    ap.add_argument("--embed-only", action="store_true",
                    help="只补向量，不碰画像（补向量时用这个，别用 --embed）")
    ap.add_argument("--embed-limit", type=int, default=2000,
                    help="最多给多少条生成向量（每条一次 API，按需调）")
    ap.add_argument("--embed-batch", type=int, default=32)
    a = ap.parse_args(argv)

    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import bot_config as BC
    import memory as M
    from portrait import Portrait

    cfg = BC.Config.load(a.config)
    cdir = _data_dir(a.config)
    db = a.db or os.path.join(cdir, "qq_memory.db")
    if not os.path.exists(db):
        print(f"找不到记忆库 {db}（用 --db 指定）")
        return 2
    # ── 修时间：只动 created_at，不碰正文 ─────────────────
    # 必须用可写连接，所以放在只读的 src 之前；也不该先加载成员库——
    # 这一步跟谁说过话无关，多打一行「成员库是空的」只会让人以为出错了。
    if a.fix_time:
        n, fixed = _fix_time(db, a.dry_run)
        if a.dry_run:
            print(f"--dry-run：{n} 条 note 里 {fixed} 条的 created_at 和真实时间不符")
        else:
            print(f"修完：{n} 条 note，改了 {fixed} 条的 created_at")
            print("接着跑 --rebuild 重算画像，「认识 N 天」才会变成真实跨度")
        return 0

    members = a.members or (db + ".members.db")
    uid2qq, uid2nick, nick2qq = _members(members)
    print(f"记忆库 {db}")
    print(f"成员库 {members}（{len(uid2qq)} 个成员）")
    if not uid2qq:
        print("警告：成员库是空的，历史消息里的 A/B/C 反查不到 QQ 号，回填会几乎没有效果")
    # 学词前要按昵称表把 @昵称 剥干净，否则被 @ 的人名会顶掉真口癖。
    # 一次算好传下去：四十万条消息逐条查库查不动。frozenset 是为了让
    # strip_noise 直接拿它当缓存键，不必每条消息重建一遍。
    all_nicks = frozenset(_all_nicks(members))
    if all_nicks:
        print(f"历史昵称 {len(all_nicks)} 个（含曾用名，用来剥 @）")

    since = 0.0
    if a.since:
        try:
            since = time.mktime(time.strptime(a.since, "%Y-%m-%d"))
        except ValueError:
            print(f"--since 格式要像 2025-01-01，你给的是「{a.since}」")
            return 2

    # 只读打开记忆库：回填绝不能改正文，连 WAL 都不该碰
    src = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    src.row_factory = sqlite3.Row

    # ── 纯补向量：不碰画像，也就不需要 scopes ──────────────
    # 这条分支是为「已经回填过、只想补向量」准备的。原来的写法只给 --embed，
    # 会把画像全量重算一遍，用户的「说过 N 句」当场翻倍（实测 2000→4000）。
    if a.embed_only:
        need = max(1, int(a.embed_limit))
        em = (cfg.llm().get("embed_model") or "").strip()
        if not em:
            print("没有配 llm.embed_model，跳过向量回填")
            src.close()
            return 1
        if a.dry_run:
            left = src.execute(
                "SELECT COUNT(*) c FROM memories WHERE embed IS NULL AND kind='note'"
            ).fetchone()["c"]
            print(f"--dry-run：库里还有 {left} 条没有向量，"
                  f"本次最多处理 {need} 条")
            src.close()
            return 0
        _embed(a, cfg, db, need, M)
        src.close()
        return 0

    pf = Portrait(os.path.join(cdir, "profiles.db"), _ForcePortraitCfg(cfg),
                  self_qq=getattr(cfg, "self_qq", "") or "")
    if not pf.enabled:
        print("画像库打不开，退出")
        return 2

    # 改名只需要画像库：把挂错门牌的数据挪到运行时真正会查的 gid 上。
    # 放在 reset 之前——改了名但水位留着，下次回填才不会从头重算。
    if a.regid:
        old, _, new = a.regid.partition(":")
        rc = _regid(pf, old, new)
        pf.close()
        src.close()
        return rc

    # 清洗只需要画像库 + 成员库，不读记忆库。放在回填之前：先洗干净，
    # 后面无论是补词还是重算，起点都是干净的。
    if a.scrub:
        nicks = _all_nicks(members)
        try:
            nicks |= {r[0] for r in pf.conn.execute(
                "SELECT DISTINCT nick FROM members_profile WHERE nick<>''")}
        except Exception:
            pass
        print(f"用 {len(nicks)} 个昵称（含历史曾用名）比对词表…")
        rc = _scrub(pf, nicks, a.dry_run)
        pf.close()
        src.close()
        return rc

    # 清水位只需要画像库，所以放在「记忆库有没有数据」之前：库格式错乱时
    # 恰恰最需要这个出口。
    if a.reset:
        # 水位现在按真实群号存，清的时候也得用同一个 gid，否则清了等于没清
        print(pf.backfill_reset(_pick_gid(a.scope or "", cfg, a.gid)))
        pf.close()
        src.close()
        return 0

    scopes = [a.scope] if a.scope else [r[0] for r in src.execute(
        "SELECT DISTINCT scope FROM memories WHERE scope LIKE 'group:%' ORDER BY scope")]
    if not scopes:
        print("记忆库里没有 group:* 的数据")
        src.close()
        return 1

    # 只改计数口径（块 → 条），不重跑回填：重跑要一个多小时，而这个几秒钟。
    if a.fix_count:
        rc = _fix_count(pf, src, uid2qq, scopes, cfg, a.gid, a.dry_run)
        pf.close()
        src.close()
        return rc

    # 挖称呼：纯字符串统计，几分钟，不调模型。挖出来的只是候选，会标「挖出来的」。
    if a.mine_alias:
        gid = _pick_gid(scopes[0], cfg, a.gid)
        rc = _mine_alias(pf, src, scopes[0], gid, _nick2qq(members),
                         dry_run=a.dry_run, min_n=a.alias_min)
        pf.close()
        src.close()
        return rc

    terms_cut = 0.0
    if a.terms_all:
        terms_cut = 0.0
    elif a.terms_days > 0:
        terms_cut = time.time() - a.terms_days * 86400
    if a.dry_run:
        terms_cut = 0.0        # dry-run 只数数，不学词

    t_all = time.time()
    for scope in scopes:
        gid = _pick_gid(scope, cfg, a.gid)
        # 重算：先把这人的历史画像删干净。first_at 只会「为 0 时写入」，
        # 不删的话时间戳修好了、画像里还是「认识 3 天」。
        if a.rebuild and not a.dry_run:
            print(pf.wipe(gid))
            if a.limit:
                print(f"  注意：带 --limit {a.limit} 只重算这么多条，画像会只剩这部分的统计")
        # 水位：上次处理到哪条就接着往下走。这是防重复计数的唯一手段——
        # 没有它，换个参数再跑一次（比如补 --embed）就把 msg_n 全加一遍。
        water = 0 if (a.replay or a.rebuild) else pf.backfill_mark(gid)
        sql = ("SELECT id, text, created_at, meta FROM memories WHERE scope=?"
               " AND kind='note' AND created_at>=? AND id>?")
        args = [scope, since, water]
        # 按 id 排序而不是 created_at：水位存的是 id，两者实测同序（前 5 万条
        # 零倒退），按 id 走才能保证「水位之后的都还没处理」。
        if a.limit:
            sql += " ORDER BY id ASC LIMIT ?"
            args.append(int(a.limit))
        else:
            sql += " ORDER BY id ASC"
        if water:
            print(f"── {gid}：从 id>{water} 接着跑（水位来自上次回填）")

        rows = src.execute(sql, args)
        n = kept = skipped = terms_n = 0
        last_id = water
        t0 = time.time()
        for r in rows:
            n += 1
            last_id = max(last_id, int(r["id"] or 0))
            m = UID_RE.match(r["text"] or "")
            if not m:
                skipped += 1
                continue
            uid, body = m.group(1), m.group(2).strip()
            qq = uid2qq.get(uid, "")
            # 反查不到 QQ 的（成员表被重建过、或那条是系统提示）直接跳过：
            # 用 uid 当主键会在画像里造出一批「不存在的人」，比不记更糟。
            if not qq or not body:
                skipped += 1
                continue
            if a.self_id and qq == a.self_id:
                skipped += 1
                continue
            ts = _row_ts(r)
            ats = CQ_AT_RE.findall(body)
            for nm in AT_NICK_RE.findall(body):
                t = nick2qq.get(nm)
                if t and t not in ats:
                    ats.append(t)
            use_terms = terms_cut == 0.0 and not a.dry_run
            if terms_cut and ts >= terms_cut:
                use_terms = True
                terms_n += 1
            if not a.dry_run:
                # ats 已经从原文的 @昵称 反查出来了（关系要用），body 交给
                # observe 时会按 all_nicks 剥掉 @ 和引用块，两件事互不干扰。
                # n_msg 传块内真实句数：一条记忆是「这个人连着说的几句」拼的，
                # 不传的话「说话 N 条」永远只是块数，比真实发言少两成。
                pf.observe(gid, qq, uid2nick.get(uid, ""), body, ts,
                           at_list=ats, to_qq="", terms=use_terms, nicks=all_nicks,
                           n_msg=body.count(" / ") + 1)
            kept += 1
            if a.batch and n % a.batch == 0:
                # 水位跟着进度走：中途 Ctrl-C 或者断网，下次不用从头上重来。
                # 断在一条没跳过的消息上最稳——跳过的消息不写库，但水位推过去
                # 也没损失（它们本来就该忽略）。
                if not a.dry_run:
                    pf.flush()
                    pf.backfill_advance(gid, last_id, commit=False)
                    pf.flush()
                rate = n / max(0.001, time.time() - t0)
                # terms_n 数的是「有多少条消息参与了学词」，不是学到了多少个词。
                # 原来写成「词表 399500 条」，看着像学会了四十万个词，实际是
                # 四十万条消息各学了一批——数字对但意思完全是另一回事。
                print(f"  {gid}: {n} 条已读（{rate:.0f}/s，学词 {terms_n} 条消息）")
        pf.flush()
        if not a.dry_run and last_id > water:
            pf.backfill_advance(gid, last_id)
        print(f"── {gid}：读 {n} 条，有效 {kept}，跳过 {skipped}，"
              f"其中 {terms_n} 条消息学了词表，{time.time() - t0:.1f}s"
              + (f"，水位 {water}→{last_id}" if not a.dry_run else ""))

    src.close()

    if not a.dry_run:
        # 回填留下的长尾必须当场清掉：两万条消息就能产生十万个「只出现过一次」
        # 的短语，四十万条会到两百万——注入时用不上，查询时全表扫，只会拖慢。
        if a.prune:
            print("\n清理长尾词：")
            for scope in scopes:
                gid = _pick_gid(scope, cfg, a.gid)
                print(f"  {gid}: {pf.prune(gid)}")
        print("\n画像规模：")
        for scope in scopes:
            gid = _pick_gid(scope, cfg, a.gid)
            print(f"  {gid}: {pf.stats(gid)}")

    # ── 向量回填 ──────────────────────────────────────
    if a.embed:
        need = max(1, min(int(a.embed_limit), 200000))
        em = (cfg.llm().get("embed_model") or "").strip()
        if not em:
            print("\n没有配 llm.embed_model，跳过向量回填")
        elif a.dry_run:
            print("\n--dry-run 不生成向量")
        else:
            _embed(a, cfg, db, need, M)

    print(f"\n总耗时 {time.time() - t_all:.1f}s")
    pf.close()
    return 0


def _embed(a, cfg, db, need: int, M):
    """给还没有向量的记忆补向量。

    只处理 embed IS NULL 的，所以可以反复跑、断点续跑。每批 32 条，
    失败就停（多半是 key 或模型名不对，继续跑只会刷一堆同样的报错）。
    """
    llm = cfg.llm()
    args = type("A", (), {
        "base_url": llm["base_url"], "api_key": llm["api_key"],
        "model": llm["model"], "embed_model": llm["embed_model"]})()
    if not llm["api_key"]:
        print("缺少 api_key，跳过向量回填")
        return
    store = M.Store(db)
    todo = store.conn.execute(
        "SELECT id, text FROM memories WHERE embed IS NULL AND kind='note'"
        " ORDER BY created_at DESC LIMIT ?", (int(need),)).fetchall()
    print(f"\n向量回填：待处理 {len(todo)} 条（模型 {llm['embed_model']}）")
    if not todo:
        return
    done = 0
    t0 = time.time()
    for i in range(0, len(todo), int(a.embed_batch)):
        chunk = todo[i:i + int(a.embed_batch)]
        # 去掉 "123456: " 前缀再算向量：检索时查的是人的原话，不带号码
        texts = [UID_RE.sub(r"\2", r["text"]) or r["text"] for r in chunk]
        try:
            vecs = M.embed(texts, args)
        except Exception as e:
            print(f"  第 {i // int(a.embed_batch) + 1} 批失败，停止："
                  f"{type(e).__name__}: {e}")
            break
        if not vecs:
            print("  模型没返回向量，停止")
            break
        for r, v in zip(chunk, vecs):
            store.conn.execute("UPDATE memories SET embed=? WHERE id=?",
                               (M._pack(v), r["id"]))
        store.conn.commit()
        done += len(chunk)
        if done % (int(a.embed_batch) * 10) == 0 or done >= len(todo):
            rate = done / max(0.001, time.time() - t0)
            print(f"  {done}/{len(todo)}（{rate:.1f}/s）")
    print(f"向量回填完成：{done} 条，{time.time() - t0:.1f}s")
    store.conn.close()


if __name__ == "__main__":
    sys.exit(main())
