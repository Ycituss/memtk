#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""token 账单：把每次模型调用的真实 usage 落库，供 #账单 查。

零第三方依赖（标准库 + SQLite），跟项目其它模块一个路子。

设计要点：
  · 只记 API 返回的 usage，不自己数 token——估算再准也是错的。
  · 记账失败绝不影响回复：所有写库都包在 try 里，异常只打一行日志。
  · 单价不写死：DeepSeek 官方价会变，还分峰谷和缓存命中。配置在 billing 组，
    默认值只是 2026-12-11 查到的官方参考价，请按实际账单校对。
  · 用 ContextVar 给每次调用打「群号 + 用途」标签，不改 chat() 的签名——
    tests 里有一批 mock 写死了 chat(msgs, args, temperature, max_tokens)，
    加参数会把它们全打挂。
"""

from __future__ import annotations

import contextvars
from contextlib import contextmanager
import sqlite3
import time

# (gid, tag)。没打标签的调用记为 ("", "other")，不丢账。
CTX = contextvars.ContextVar("memtk_bill", default=("", "other"))


@contextmanager
def mark(gid: str, tag: str):
    """给这一小段里的模型调用打标签：哪个群、干什么用的。

    用 with 保证异常时也还原——判定失败抛异常是常事，标签串到下一次调用
    就会把账记到别人头上。
    """
    tok = CTX.set((str(gid or ""), tag))
    try:
        yield
    finally:
        CTX.reset(tok)

# 官方峰谷：北京时间工作日 9:00-12:00 / 14:00-18:00 为高峰，其余为空闲。
# 中国法定节假日官方按空闲算，这里没有节假日表，只按周末近似——账单是估算，
# 真要精确请对平台账单。
def is_peak(ts: float) -> bool:
    lt = time.localtime(ts)
    if lt.tm_wday >= 5:
        return False
    h = lt.tm_hour + lt.tm_min / 60.0
    return (9.0 <= h < 12.0) or (14.0 <= h < 18.0)


class Bill:
    """一次模型调用的价格口径。从 bot_config 的 billing 组读。"""

    def __init__(self, cfg=None):
        g = (lambda k, d: cfg.get("billing." + k, d)) if cfg else (lambda k, d: d)
        self.enabled = bool(g("enabled", True))
        self.price_in = float(g("price_in", 1.05))       # 元/百万，缓存未命中·空闲
        self.price_out = float(g("price_out", 4.2))      # 元/百万，输出·空闲
        self.price_cached = float(g("price_cached", 0.021))  # 元/百万，缓存命中·空闲
        self.peak_x = float(g("peak_x", 2.0))            # 高峰倍数（官方=2）

    def calc(self, usage: dict, ts: float) -> dict:
        """usage → 各token数 + 花费（元）。reasoning 已含在输出里，不重复计费。"""
        p = int(usage.get("prompt_tokens") or 0)
        c = int(usage.get("completion_tokens") or 0)
        det_p = usage.get("prompt_tokens_details") or {}
        cached = int(det_p.get("cached_tokens") or 0)
        cached = min(cached, p)
        fresh = p - cached
        x = self.peak_x if is_peak(ts) else 1.0
        cost = (fresh * self.price_in + cached * self.price_cached
                + c * self.price_out) * x / 1_000_000.0
        return {"prompt": p, "completion": c, "cached": cached,
                "fresh": fresh, "cost": round(cost, 6)}


def init_db(db_path: str) -> None:
    if not db_path:
        return
    con = sqlite3.connect(db_path)
    try:
        con.execute("""CREATE TABLE IF NOT EXISTS token_usage (
            id       INTEGER PRIMARY KEY AUTOINCREMENT,
            ts       REAL    NOT NULL,
            gid      TEXT    NOT NULL DEFAULT '',
            tag      TEXT    NOT NULL DEFAULT 'other',
            model    TEXT    NOT NULL DEFAULT '',
            fresh    INTEGER NOT NULL DEFAULT 0,   -- 输入·缓存未命中
            cached   INTEGER NOT NULL DEFAULT 0,   -- 输入·缓存命中
            out      INTEGER NOT NULL DEFAULT 0,   -- 输出（含 reasoning）
            cost     REAL    NOT NULL DEFAULT 0,   -- 元
            peak     INTEGER NOT NULL DEFAULT 0
        )""")
        con.execute("CREATE INDEX IF NOT EXISTS ix_token_ts ON token_usage(ts)")
        con.execute("CREATE INDEX IF NOT EXISTS ix_token_gid ON token_usage(gid)")
        con.commit()
    finally:
        con.close()


def record(db_path: str, usage: dict | None, model: str,
           cfg=None, ts: float | None = None) -> None:
    """落一条账。任何异常都吞掉——记账是附加价值，回复才是主流程。"""
    if not db_path or not usage:
        return
    bill = Bill(cfg)
    if not bill.enabled:
        return
    ts = ts if ts is not None else time.time()
    gid, tag = CTX.get()
    try:
        v = bill.calc(usage, ts)
        if not (v["prompt"] or v["completion"]):
            return
        init_db(db_path)
        con = sqlite3.connect(db_path, timeout=5)
        try:
            con.execute(
                "INSERT INTO token_usage(ts,gid,tag,model,fresh,cached,out,cost,peak) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (ts, str(gid or ""), str(tag or "other"), str(model or ""),
                 v["fresh"], v["cached"], v["completion"], v["cost"],
                 1 if is_peak(ts) else 0))
            con.commit()
        finally:
            con.close()
    except Exception as e:
        print(f"  [bill] 记账失败（不影响回复）：{type(e).__name__}: {e}")


TAG_CN = {
    "reply": "回复", "join": "插话", "follow": "接话", "chatter": "主动接话",
    "idle": "冒泡", "judge": "判定", "describe": "读图描述", "reflect": "自我总结",
    "learn": "离线学", "other": "其它",
}


def summary(db_path: str, days: float = 0, gid: str | None = None) -> dict:
    """按用途汇总。days=0 表示全部；gid=None 表示所有群。"""
    empty = {"total": 0, "fresh": 0, "cached": 0, "out": 0, "cost": 0.0,
             "by_tag": [], "by_day": []}
    if not db_path:
        return empty
    try:
        con = sqlite3.connect(db_path, timeout=5)
        try:
            where, args = [], []
            if days > 0:
                where.append("ts >= ?")
                args.append(time.time() - days * 86400)
            if gid is not None:
                where.append("gid = ?")
                args.append(str(gid))
            w = (" WHERE " + " AND ".join(where)) if where else ""
            row = con.execute(
                "SELECT COUNT(*),COALESCE(SUM(fresh),0),COALESCE(SUM(cached),0),"
                "COALESCE(SUM(out),0),COALESCE(SUM(cost),0) FROM token_usage" + w,
                args).fetchone()
            tags = con.execute(
                "SELECT tag,COUNT(*),COALESCE(SUM(fresh)+SUM(cached),0),"
                "COALESCE(SUM(out),0),COALESCE(SUM(cost),0) "
                "FROM token_usage" + w + " GROUP BY tag ORDER BY SUM(cost) DESC",
                args).fetchall()
            days_rows = con.execute(
                "SELECT date(ts,'localtime') d,COALESCE(SUM(fresh)+SUM(cached),0),"
                "COALESCE(SUM(out),0),COALESCE(SUM(cost),0) "
                "FROM token_usage" + w + " GROUP BY d ORDER BY d DESC LIMIT 7",
                args).fetchall()
        finally:
            con.close()
    except Exception as e:
        print(f"  [bill] 读账失败：{type(e).__name__}: {e}")
        return empty
    return {"total": row[0], "fresh": row[1], "cached": row[2],
            "out": row[3], "cost": row[4],
            "by_tag": [{"tag": t, "n": n, "in": i, "out": o, "cost": c}
                       for t, n, i, o, c in tags],
            "by_day": [{"day": d, "in": i, "out": o, "cost": c}
                       for d, i, o, c in days_rows]}
