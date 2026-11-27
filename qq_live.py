#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""qq_live.py — 群实时对话回写记忆库（memtk 独立项目专用）

职责：把 NapCat 上报的群消息（含机器人自己的回复）写进 qq_memory.db，
让「新聊的内容」和「2022-2026 的历史记录」变成同一个可检索整体。

与批量导入的分工：
    qq_import.py / qce_import.py   一次性灌历史（sessions + chunks）
    qq_live.py                     流式写新消息（live_sessions + live_chunks）

为什么另开两张表：导入段的唯一索引是 (date,start_time,end_time,n_msg)，而实时段是
「开放」的——每条新消息都在改 end_time 和 n_msg，混进同一张表迟早撞唯一索引，而且
将来统计「历史段数」会分不清哪些是导进来的、哪些是聊出来的。

边界（独立项目，不接受跨项目数据）：
    · 只写 group:* 作用域，绝不允许落进 global
    · 不读也不写 WorkBuddy 的任何全局记忆（~/.workbuddy/ 下的东西）
    · 机器人自己的回复也写入（用户明确要求），但 importance 压低，
      避免它靠字面相似度挤掉真人的话
"""

import json
import os
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import memory as M
from qq_import import QQIndex

# 时区不靠系统设置：容器里常常是 UTC，而 python:slim 镜像不一定带 tzdata。
# 群聊记忆的时间一旦记错 8 小时，之后很难回改，所以这里把偏移写死成可配置常量。
TZ_OFFSET_H = float(os.environ.get("QQ_TZ_OFFSET", "8"))
TZ = timezone(timedelta(hours=TZ_OFFSET_H))

# 与批量导入保持一致的切段参数：5 分钟断段，单段 1200 token 封顶
GAP_SEC = 300
MAX_SEG_TOK = 1200

IMP_HUMAN = 0.50        # 真人在群里说的话
IMP_BOT = 0.30          # 机器人自己的回复：能检索到，但排序天然靠后

LIVE_SCHEMA = """
CREATE TABLE IF NOT EXISTS live_sessions(
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    date       TEXT NOT NULL,
    start_time TEXT NOT NULL,
    end_time   TEXT NOT NULL,
    n_msg      INTEGER NOT NULL,
    n_user     INTEGER NOT NULL,
    text       TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS live_chunks(
    mem_id INTEGER PRIMARY KEY,
    sid    INTEGER NOT NULL,
    seq    INTEGER NOT NULL,
    uid    TEXT    NOT NULL,
    ts     TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_live_chunks_sid ON live_chunks(sid, seq);
"""


class ScopeError(RuntimeError):
    """作用域非法——直接拒绝启动，而不是写脏数据。"""


def guard_scope(scope: str) -> str:
    """只允许 group:* 作用域。

    memory.py 的默认 scope 是 "global"，一旦哪次配置手滑把群聊写进 global，
    这份数据和「全局记忆」就再也分不开了。这里做硬拦截。
    """
    scope = (scope or "").strip()
    if not scope.startswith("group:"):
        raise ScopeError(
            f"scope={scope!r} 不合法：群聊记忆必须挂在 group:* 下，"
            f"不能用 global / 空值（那是全局记忆的位置）")
    return scope


def guard_db(path: str) -> str:
    """拒绝把群聊库放在 WorkBuddy 的全局记忆目录里。"""
    p = os.path.abspath(path).replace("\\", "/").lower()
    if "/.workbuddy/" in p or p.endswith("/.workbuddy"):
        raise ScopeError(
            f"db={path!r} 指向 WorkBuddy 全局记忆目录，拒绝写入。"
            f"群聊记忆必须是本项目的独立库（默认 qq_memory.db）")
    return path


class LiveWriter:
    """流式回写。所有调用都必须发生在持有 Store 的那个线程里。"""

    def __init__(self, store: M.Store, idx: QQIndex, scope: str,
                 self_qq: str = "", self_nick: str = "", enabled: bool = True):
        self.store = store
        self.idx = idx
        self.scope = guard_scope(scope)
        self.enabled = enabled
        self.self_qq = str(self_qq or "")
        self.self_uid = ""
        self.self_nick = self_nick or ""
        self.written = 0
        self.dups = 0
        self.dropped = 0
        # 当前开放的段
        self._seg: dict | None = None
        # stats() 的结果缓存：主线程退出收尾时不能碰 sqlite 连接，只能读这份
        self._stat = ""

        idx.conn.executescript(LIVE_SCHEMA)
        idx.conn.commit()
        if self.self_qq:
            self._bind_self()

    # ── 机器人自己的身份 ──
    def _bind_self(self):
        """把机器人号挂进成员表，复用历史 uid（2082207556 在库里已经是 GT）。

        count=False 很关键：这个号此刻并没有「发言」，不该让 msg_count 凭白 +1，
        否则成员活跃度统计会被自己的绑定动作污染一次。
        """
        row = self.idx.conn.execute(
            "SELECT uid, nick_last FROM members WHERE qq=?", (self.self_qq,)).fetchone()
        if row:
            self.self_uid = row["uid"]
            self.self_nick = self.self_nick or (row["nick_last"] or "")
        else:
            self.self_uid = self.idx.uid_for(
                self.self_qq, self.self_nick or "机器人", time.time(), count=False)
        self.idx.commit()

    # ── 统计 ──
    def stats(self) -> str:
        """查库算统计，成功就把结果缓存成字符串。

        boot() 是在 worker 线程里跑的（见 qq_chat.worker），所以 idx.conn 绑定
        在那一线程。主线程在退出收尾时也会调本函数打 [stat] 那行，跨线程复用
        sqlite 连接会抛 ProgrammingError——表现是 docker stop 时打一屏 traceback、
        容器退出码变成 1，看着像崩溃。所以这里查成功就存一份，跨线程时用缓存。
        """
        try:
            n = self.idx.conn.execute(
                "SELECT COUNT(*) c FROM live_chunks").fetchone()["c"]
            seg = self.idx.conn.execute(
                "SELECT COUNT(*) c FROM live_sessions").fetchone()["c"]
        except sqlite3.OperationalError:
            return "实时回写：表未建立"
        except sqlite3.ProgrammingError:
            # 跨线程：用 worker 退出前刷新的那份缓存
            return self._stat or "实时回写：统计不可用（跨线程）"
        self._stat = f"实时回写：{n} 条记忆 / {seg} 段（scope={self.scope}）"
        return self._stat

    # ── 段管理 ──
    def _roll(self, dt: datetime) -> dict:
        """取当前应挂靠的段；跨天 / 超时 / 超长就关掉旧段另起一个。"""
        seg = self._seg
        need_new = (
            seg is None
            or (dt - seg["last"]).total_seconds() > GAP_SEC
            or seg["tok"] >= MAX_SEG_TOK
            or dt.date() != seg["dt"].date()      # 跨天必须断段，date 字段是段的身份
        )
        if need_new:
            if seg is not None:
                self._persist(seg)                # 旧段做最后一次落定
            date, hms = dt.strftime("%Y-%m-%d"), dt.strftime("%H:%M:%S")
            cur = self.idx.conn.execute(
                "INSERT INTO live_sessions(date,start_time,end_time,n_msg,n_user,text)"
                " VALUES(?,?,?,0,0,'')", (date, hms, hms))
            seg = {"sid": cur.lastrowid, "dt": dt, "last": dt, "start": hms,
                   "end": hms, "msgs": [], "tok": 0, "seq": 0}
            self._seg = seg
        return seg

    def _persist(self, seg: dict):
        body = " | ".join(f'{m["uid"]}: {m["text"]}' for m in seg["msgs"])
        n_user = len({m["uid"] for m in seg["msgs"]})
        self.idx.conn.execute(
            "UPDATE live_sessions SET end_time=?, n_msg=?, n_user=?, text=? WHERE id=?",
            (seg["end"], len(seg["msgs"]), n_user, body, seg["sid"]))

    def flush(self):
        """进程退出前把开放段落定，避免最后几条只存在内存里。"""
        if self._seg is not None:
            self._persist(self._seg)
            self.idx.commit()
            self._seg = None

    # ── 写入 ──
    def record(self, qq: str, nick: str, text: str, ts: float | None = None,
               msg_id: str = "", src: str = "human") -> int | None:
        """写一条群消息进记忆库。返回 mem_id；被跳过（空文本/重复）时返回 None。

        src: "human" 真人发言 | "bot" 机器人回复
        """
        if not self.enabled:
            return None
        text = " ".join((text or "").split())
        if not text:
            self.dropped += 1                      # 纯图片/表情被 parse 成正文字空
            return None

        ts = float(ts if ts is not None else time.time())
        dt = datetime.fromtimestamp(ts, TZ)      # 显式时区：不受容器默认 UTC 影响
        date, hms = dt.strftime("%Y-%m-%d"), dt.strftime("%H:%M:%S")

        if src == "bot":
            uid = self.self_uid or ""
            if not uid:
                self.dropped += 1
                return None
        else:
            uid = self.idx.uid_for(str(qq), nick or "", ts)

        # 幂等键：meta 里带消息 id，同一条被 NapCat 重推时算出的 salt 不变 → 不重复入库。
        # 带上 text 是既有约定（qce_import 踩过坑：只按 uid+ts 算会把同秒的两条不同
        # 消息判成重复），这里沿用 store.add 内部的做法，meta 只放稳定定位信息。
        meta = json.dumps(
            {"uid": uid, "ts": f"{date} {hms}", "src": src, "mid": str(msg_id or "")},
            ensure_ascii=False)
        imp = IMP_BOT if src == "bot" else IMP_HUMAN
        mid, new = self.store.add(f"{uid}: {text}", "note", self.scope, imp,
                                  meta=meta, dedup=False)

        # 幂等命中就到此为止：段原文和 live_chunks 都不能动，否则重推的消息会
        # 混进段里（n_msg 比实际记忆多一条），还会把 seg.end 倒推回更早的时间。
        if not new:
            self.dups += 1
            self.store.flush()
            return None
        self.written += 1

        seg = self._roll(dt)
        seg["last"] = dt
        seg["end"] = hms
        seg["msgs"].append({"uid": uid, "text": text})
        seg["tok"] += M.est_tokens(text) + 4       # 4 ≈ "UID: " 前缀开销
        seq = seg["seq"]
        seg["seq"] += 1

        self.idx.conn.execute(
            "INSERT OR REPLACE INTO live_chunks(mem_id,sid,seq,uid,ts) VALUES(?,?,?,?,?)",
            (mid, seg["sid"], seq, uid, f"{date} {hms}"))
        self._persist(seg)
        self.store.flush()
        self.idx.commit()
        return mid
