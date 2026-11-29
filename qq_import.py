#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""qq_import.py —— QQ 群记录预处理层：QQ号建索引 → 极简 uid → 会话段 → 段内定位。

设计要点（基于真实数据校准）：
  1. 身份永远用 QQ 号（实测 66.9% 账号换过昵称，最多换过 69 个）
  2. 昵称只作显示，检索与注入一律用极简 uid（A/B/.../AA）
  3. 三层结构：会话段（时间边界）→ 定位单元 chunk（段内按人切）→ 原文留档
  4. 段内定位解决「整段当一条记忆」导致的 BM25 分数塌缩：
     长段里 token 种类太多，任何查询都能匹配一堆，分数全挤在 0.87~0.89。

用法：
  python qq_import.py --start 2023-04-02 --end 2023-04-08 --dry-run --show 4
  python qq_import.py --start 2023-04-02 --end 2023-04-08
  python qq_import.py --ctx 12345 -n 2          # 回溯某条命中的上下文
"""

import argparse
import json
import os
import sqlite3
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import memory as M
from qq_analyze import est_tokens, is_noise, parse  # noqa: F401

UID_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"


def make_uid(n: int) -> str:
    """0→A, 25→Z, 26→AA ... 极短但足够用。"""
    s = ""
    n += 1
    while n > 0:
        n -= 1
        s = UID_ALPHABET[n % 26] + s
        n //= 26
    return s


class QQIndex:
    """QQ号 ↔ uid ↔ 昵称历史，外加会话段与 chunk 定位表。身份锚点永远是 QQ 号。"""

    def __init__(self, path: str):
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript("""
            CREATE TABLE IF NOT EXISTS members(
                qq        TEXT PRIMARY KEY,
                uid       TEXT UNIQUE NOT NULL,
                nick_last TEXT NOT NULL DEFAULT '',
                first_seen REAL NOT NULL,
                last_seen  REAL NOT NULL,
                msg_count  INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS nick_history(
                qq     TEXT NOT NULL,
                nick   TEXT NOT NULL,
                seen_at REAL NOT NULL,
                cnt    INTEGER NOT NULL DEFAULT 1,
                PRIMARY KEY(qq, nick)
            );
            CREATE INDEX IF NOT EXISTS ix_uid ON members(uid);

            -- 段原文留档：检索命中 chunk 后可回溯整段
            CREATE TABLE IF NOT EXISTS sessions(
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                date       TEXT NOT NULL,
                start_time TEXT NOT NULL,
                end_time   TEXT NOT NULL,
                n_msg      INTEGER NOT NULL,
                n_user     INTEGER NOT NULL,
                text       TEXT NOT NULL
            );
            CREATE UNIQUE INDEX IF NOT EXISTS ux_sessions
                ON sessions(date, start_time, end_time, n_msg);

            -- chunk → 记忆id 的定位表，用于 ±N 上下文回溯
            CREATE TABLE IF NOT EXISTS chunks(
                mem_id INTEGER PRIMARY KEY,
                sid    INTEGER NOT NULL,
                seq    INTEGER NOT NULL,
                uid    TEXT    NOT NULL,
                ts     TEXT    NOT NULL
            );
            CREATE INDEX IF NOT EXISTS ix_chunks_sid ON chunks(sid, seq);
        """)
        self._n = self.conn.execute("SELECT COUNT(*) c FROM members").fetchone()["c"]

    def uid_for(self, qq: str, nick: str, ts: float = 0.0, count: bool = True) -> str:
        """取（或分配）uid。count=False 时不累加 msg_count——用于「只是登记这个号
        存在，并没有发言」的场景（例如把机器人自己的号预先挂进成员表）。"""
        row = self.conn.execute("SELECT uid FROM members WHERE qq=?", (qq,)).fetchone()
        if row:
            uid = row["uid"]
            self.conn.execute(
                "UPDATE members SET nick_last=?, last_seen=MAX(last_seen,?),"
                " msg_count=msg_count+? WHERE qq=?",
                (nick, ts, 1 if count else 0, qq))
        else:
            uid = make_uid(self._n)
            self._n += 1
            self.conn.execute(
                "INSERT INTO members(qq,uid,nick_last,first_seen,last_seen,msg_count)"
                " VALUES(?,?,?,?,?,?)", (qq, uid, nick, ts, ts, 1 if count else 0))
        # 昵称历史单独留档：一个号换过 69 个名字也追溯得到
        self.conn.execute(
            "INSERT INTO nick_history(qq,nick,seen_at,cnt) VALUES(?,?,?,1)"
            " ON CONFLICT(qq,nick) DO UPDATE SET cnt=cnt+1, seen_at=MAX(seen_at,excluded.seen_at)",
            (qq, nick, ts))
        return uid

    def resolve(self, key: str) -> dict | None:
        """接受 uid 或 QQ 号或昵称片段，统一解析。

        中间那道查的是 nick_history（曾用名）：实测 66.9% 的号换过名，最多的
        换过 69 个，叫一个人三年前的名字是最常见的情形。只查当前昵称的话，
        「口口声声找他」却查不到，看起来像数据丢了，其实人一直在里面。
        曾用名用精确匹配、当前昵称用模糊匹配——精确的优先。
        """
        row = self.conn.execute(
            "SELECT * FROM members WHERE uid=? OR qq=?", (key.upper(), key)).fetchone()
        if row:
            return dict(row)
        row = self.conn.execute(
            "SELECT m.* FROM nick_history h JOIN members m ON m.qq=h.qq"
            " WHERE h.nick=? ORDER BY h.cnt DESC, m.last_seen DESC LIMIT 1",
            (key,)).fetchone()
        if row:
            return dict(row)
        row = self.conn.execute(
            "SELECT * FROM members WHERE nick_last LIKE ? ORDER BY last_seen DESC LIMIT 1",
            (f"%{key}%",)).fetchone()
        return dict(row) if row else None

    def names(self, qq: str) -> list[dict]:
        return [dict(r) for r in self.conn.execute(
            "SELECT nick,cnt,seen_at FROM nick_history WHERE qq=? ORDER BY cnt DESC", (qq,))]

    def save_session(self, sess) -> int:
        """段原文入库并返回 sid；同段重复导入幂等。"""
        text = " | ".join(f'{m.get("uid", "?")}: {m["text"].strip()}' for m in sess)
        d, st, et = sess[0]["date"], sess[0]["time"], sess[-1]["time"]
        n_user = len({m.get("uid") for m in sess})
        row = self.conn.execute(
            "SELECT id FROM sessions WHERE date=? AND start_time=? AND end_time=? AND n_msg=?",
            (d, st, et, len(sess))).fetchone()
        if row:
            return row["id"]
        return self.conn.execute(
            "INSERT INTO sessions(date,start_time,end_time,n_msg,n_user,text)"
            " VALUES(?,?,?,?,?,?)", (d, st, et, len(sess), n_user, text)).lastrowid

    def link_chunk(self, mem_id: int, sid: int, seq: int, uid: str, ts: str):
        self.conn.execute(
            "INSERT OR REPLACE INTO chunks(mem_id,sid,seq,uid,ts) VALUES(?,?,?,?,?)",
            (mem_id, sid, seq, uid, ts))

    def commit(self):
        self.conn.commit()


def split_seg_by_tokens(sess, max_tok: int = 1200):
    """段的二次切分：只按 token 上限切，不关心发言人。
    段只是「上下文容器」，切碎了会破坏语义完整性，所以这里不做 uid 归并。"""
    out, cur, acc = [], [], 0
    for m in sess:
        t = est_tokens(m["text"]) + 4
        if cur and acc + t > max_tok:
            out.append(cur)
            cur, acc = [], 0
        cur.append(m)
        acc += t
    if cur:
        out.append(cur)
    return out


def chunk_session(sess, max_tok: int = 400):
    """段内定位：按发言人切片，同一人连续发言合并为一个定位单元。
    返回 [(uid, [msg,...]), ...]，每个元素即一条可独立检索的记忆。"""
    out, cur_uid, buf, acc = [], None, [], 0
    for m in sess:
        t = est_tokens(m["text"]) + 4      # 4 ≈ uid 前缀开销
        if buf and (m.get("uid") != cur_uid or acc + t > max_tok):
            out.append((cur_uid, buf))
            buf, acc = [], 0
        cur_uid = m.get("uid")
        buf.append(m)
        acc += t
    if buf:
        out.append((cur_uid, buf))
    return out


TZ_CN = 8 * 3600     # 群里说的时间都是北京时间，落库统一成 UTC 时间戳


def msg_ts(msg) -> float:
    """把一条消息的 date/time 换成时间戳，失败返回 0。

    导入历史时必须带上它。原来 memory.add() 只会写 time.time()，于是 2022~2024
    的四十万条聊天记录 created_at 全等于「导入那一刻」：画像说「认识 3 天」，
    半衰期衰减也算不出谁早谁晚。
    """
    import datetime as dt
    try:
        t = dt.datetime.strptime(f'{msg["date"]} {msg["time"][:8]}',
                                 "%Y-%m-%d %H:%M:%S")
        return t.replace(tzinfo=dt.timezone(dt.timedelta(seconds=TZ_CN))).timestamp()
    except Exception:
        return 0.0


def sessionize(msgs, gap_sec=300, max_tok=1200):
    """按时间间隔切会话段；超长段按 token 上限二次切。"""
    import datetime as dt
    sessions, cur, last = [], [], None
    for m in msgs:
        t = dt.datetime.strptime(f'{m["date"]} {m["time"]}', "%Y-%m-%d %H:%M:%S")
        if last and (t - last).total_seconds() > gap_sec:
            if cur:
                sessions.append(cur)
            cur = []
        cur.append(m)
        last = t
    if cur:
        sessions.append(cur)

    final = []
    for s in sessions:
        final.extend(split_seg_by_tokens(s, max_tok))
    return final


def attach_uid(sess, idx: QQIndex):
    """整段一次性 uid 化。只在这里 +1 计数，避免重复累加。
    必须传真实时间戳，否则 members.first_seen/last_seen 会全是 1970（活跃期统计失真）。"""
    import datetime as _dt
    for m in sess:
        try:
            ts = _dt.datetime.strptime(f'{m["date"]} {m["time"]}',
                                       "%Y-%m-%d %H:%M:%S").timestamp()
        except ValueError:
            ts = 0.0
        m["uid"] = idx.uid_for(m["qq"], m["nick"], ts)
    return sess


def build_chunk_text(uid: str, msgs) -> str:
    """chunk 正文：uid 前缀 + 该人的连续发言。
    uid 在每篇里都有，IDF 极低，对 BM25 排序几乎零影响，但让人知道是谁说的。"""
    body = " / ".join(m["text"].strip() for m in msgs if m["text"].strip())
    return f"{uid}: {body}"


def chunk_label(msgs) -> str:
    """注入时显示的紧凑时间标签。uid 已经在正文前缀里，这里不重复。
    带年份：群历史跨年度，只给 MM-DD 分不清 03-15 是哪一年。"""
    return f'[{msgs[0]["date"]} {msgs[0]["time"][:5]}] '


def show_context(idx: QQIndex, store: M.Store, mem_id: int, n: int = 2):
    """回溯：打印命中记忆所在段的前后 n 个 chunk。

    实时回写的消息落在 live_chunks / live_sessions 两张独立表里（不碰导入数据的
    唯一索引），所以这里先查 chunks，查不到再落回 live_*。
    """
    row = idx.conn.execute("SELECT sid,seq,uid,ts FROM chunks WHERE mem_id=?",
                           (mem_id,)).fetchone()
    ctab = "chunks"
    if not row:
        try:
            row = idx.conn.execute(
                "SELECT sid,seq,uid,ts FROM live_chunks WHERE mem_id=?",
                (mem_id,)).fetchone()
            ctab = "live_chunks"
        except sqlite3.OperationalError:
            pass
    if not row:
        print(f"未找到 mem_id={mem_id} 的定位信息（可能是手工 add 的记忆，没有 sid）")
        return 1
    stab = "live_sessions" if ctab == "live_chunks" else "sessions"
    s = idx.conn.execute(f"SELECT * FROM {stab} WHERE id=?", (row["sid"],)).fetchone()
    if not s:
        print(f"定位表里有 sid={row['sid']}，但 {stab} 里没有这一行")
        return 1
    tag = "（实时回写）" if ctab == "live_chunks" else ""
    print(f"段 #{row['sid']}{tag}  {s['date']} {s['start_time']}~{s['end_time']}  "
          f"{s['n_msg']}条/{s['n_user']}人")
    print("─" * 60)
    for r in idx.conn.execute(
            f"SELECT mem_id,seq,uid,ts FROM {ctab} WHERE sid=? AND seq BETWEEN ? AND ? "
            "ORDER BY seq", (row["sid"], row["seq"] - n, row["seq"] + n)):
        m = store.conn.execute("SELECT text FROM memories WHERE id=?",
                               (r["mem_id"],)).fetchone()
        mark = "→" if r["mem_id"] == mem_id else " "
        print(f"{mark} [{r['ts'][11:]} {r['uid']}] {m['text'] if m else '<缺失>'}")
    print("─" * 60)
    print(f"整段原文 {est_tokens(s['text'])} token，可用 {stab}.text 全文取出")
    return 0


def main():
    ap = argparse.ArgumentParser(description="QQ群记录预处理与导入（段内定位）")
    # 现在有两份源文件（2022-02~2023-04 与 2023-04~08），留默认值太容易导错，改为必填
    ap.add_argument("--file", default=None, help="源记录路径；--ctx 回溯时可省略")
    ap.add_argument("--start")
    ap.add_argument("--end")
    ap.add_argument("--db", default=os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                                 "qq_memory.db"))
    ap.add_argument("--index", default=None, help="成员索引库，默认 <db>.members.db")
    ap.add_argument("--scope", default="group:bt",
                    help="同一社群跨多份导出统一用同一个 scope，才可跨期检索")
    ap.add_argument("--gap", type=int, default=300, help="会话段间隔秒数")
    ap.add_argument("--max-session-tok", type=int, default=1200, help="单段 token 上限")
    ap.add_argument("--max-chunk-tok", type=int, default=400, help="单 chunk token 上限")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--show", type=int, default=3, help="展示前 N 条生成的记忆")
    ap.add_argument("--ctx", type=int, help="回溯指定 mem_id 的上下文")
    ap.add_argument("-n", type=int, default=2, help="--ctx 的前后条数")
    a = ap.parse_args()

    idx_path = a.index or (a.db + ".members.db")
    idx = QQIndex(idx_path)
    store = M.Store(a.db)
    store.batch = 2000          # 大批量导入：每 2000 条提交一次

    try:
        if a.ctx:
            return show_context(idx, store, a.ctx, a.n)

        if not (a.start and a.end):
            print("需要 --start 与 --end（或用 --ctx 回溯）", file=sys.stderr)
            return 2
        if not a.file:
            print("需要 --file 指定源记录，例如：\n"
                  "  --file \"C:/Ycitus/b服BT交流会所，壶？那.txt\"   # 2022-02 ~ 2023-04\n"
                  "  --file \"C:/Ycitus/全员bt.txt\"                  # 2023-04 ~ 2023-08",
                  file=sys.stderr)
            return 2

        msgs = parse(a.file, a.start, a.end)
        print(f"解析 {len(msgs):,} 条")

        # 去噪；系统消息不算成员，直接剔除
        prev, clean, sys_dropped = None, [], 0
        for m in msgs:
            if m["qq"] == "system" or m["nick"].startswith("系统消息"):
                sys_dropped += 1
                prev = m["text"]
                continue
            if not is_noise(m["text"], prev):
                clean.append(m)
            prev = m["text"]
        print(f"去噪后 {len(clean):,} 条 (丢弃 {len(msgs)-len(clean):,}，"
              f"其中系统消息 {sys_dropped:,})")

        sessions = sessionize(clean, a.gap, a.max_session_tok)
        print(f"切分 {len(sessions):,} 个会话段 (间隔>{a.gap}s, 上限{a.max_session_tok}tok)")

        written = merged = n_chunk = 0
        samples = []
        for sess in sessions:
            attach_uid(sess, idx)
            sid = None if a.dry_run else idx.save_session(sess)
            for seq, (uid, cmsgs) in enumerate(chunk_session(sess, a.max_chunk_tok)):
                text = build_chunk_text(uid, cmsgs)
                if not text.strip():
                    continue
                # meta 只放「跨导入范围稳定」的定位信息：uid + 该 chunk 首条消息时间。
                # 不要把 sid/seq 放进来——它们依赖导入窗口的边界，换个日期范围重导
                # 就会变，导致幂等键失效、重复写入。sid/seq 另存 chunks 表。
                meta = json.dumps({"uid": uid,
                                   "ts": f'{cmsgs[0]["date"]} {cmsgs[0]["time"]}'},
                                  ensure_ascii=False)
                n_chunk += 1
                if a.dry_run:
                    written += 1
                    if len(samples) < a.show:
                        samples.append(chunk_label(cmsgs) + text)
                    continue
                # 短 chunk 重要度略低，但区间收窄，让词法分主导排序
                imp = min(0.65, 0.45 + 0.03 * len(cmsgs))
                mid, new = store.add(text, "note", a.scope, imp, meta=meta, dedup=False,
                                     created_at=msg_ts(cmsgs[0]))
                if new:
                    written += 1
                else:
                    merged += 1
                idx.link_chunk(mid, sid, seq, uid, f'{cmsgs[0]["date"]} {cmsgs[0]["time"]}')
                if len(samples) < a.show:
                    samples.append(chunk_label(cmsgs) + text)
            if sid is not None:
                idx.commit()        # 每段提交一次，避免事务无限堆积

        idx.commit()
        store.flush()
        print(f"\n{'[dry-run] ' if a.dry_run else ''}生成记忆 {written:,} 条"
              f"（来自 {len(sessions):,} 段 / {n_chunk:,} 个定位单元）"
              + (f", 幂等命中 {merged}" if merged else ""))
        print(f"成员索引: {idx_path}  |  记忆库: {a.db}")

        print(f"\n=== 前 {min(a.show, len(samples))} 条 chunk ===")
        for s in samples:
            print(f"  {s[:200]}{'…' if len(s) > 200 else ''}")
            print(f"     [{est_tokens(s)} token]")
    finally:
        idx.conn.commit()
        idx.conn.close()
        store.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
