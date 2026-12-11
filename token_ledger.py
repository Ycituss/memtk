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
  · 官方只有 GET /user/balance（余额），没有用量明细 API。所以余额只做对账：
    查询时存快照，拿「上次快照 - 本次余额」跟本地估算比，校准单价表。
"""

from __future__ import annotations

import contextvars
from contextlib import contextmanager
import json
import sqlite3
import time
import urllib.error
import urllib.request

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
        con.execute("""CREATE TABLE IF NOT EXISTS balance_snapshot (
            id       INTEGER PRIMARY KEY AUTOINCREMENT,
            ts       REAL    NOT NULL,
            total    REAL    NOT NULL DEFAULT 0,   -- 总可用余额（元）
            granted  REAL    NOT NULL DEFAULT 0,   -- 赠金
            topped   REAL    NOT NULL DEFAULT 0,   -- 充值
            currency TEXT    NOT NULL DEFAULT 'CNY'
        )""")
        con.execute("CREATE INDEX IF NOT EXISTS ix_token_ts ON token_usage(ts)")
        con.execute("CREATE INDEX IF NOT EXISTS ix_token_gid ON token_usage(gid)")
        con.execute("CREATE INDEX IF NOT EXISTS ix_balance_ts ON balance_snapshot(ts)")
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
HOUR_SEGS = {0: "凌晨 0-6", 1: "上午 6-12", 2: "下午 12-18", 3: "晚上 18-24"}


# ── 官方余额对账 ─────────────────────────────────────────
# DeepSeek 公开 API 只有一个账户接口：GET /user/balance。
# 它在根路径，不在 /v1 下；网传的 /v1/usage 官方没有，实测 404。

def _balance_url(base_url: str) -> str:
    u = (base_url or "https://api.deepseek.com/v1").strip().rstrip("/")
    if u.endswith("/v1"):
        u = u[:-3]
    return u + "/user/balance"


def fetch_balance(base_url: str = "", api_key: str = "",
                  timeout: float = 5.0) -> dict:
    """拉一次官方余额。失败返回 {"ok": False, "error": ...}，绝不抛异常。"""
    key = (api_key or "").strip()
    if not key:
        return {"ok": False, "error": "没配模型 key"}
    try:
        req = urllib.request.Request(
            _balance_url(base_url),
            headers={"Authorization": "Bearer " + key, "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
        infos = data.get("balance_infos") or []
        item = next((x for x in infos
                     if str(x.get("currency") or "").upper() == "CNY"), None)
        if item is None:
            item = infos[0] if infos else None
        if not isinstance(item, dict):
            return {"ok": False, "error": "返回里没有 balance_infos"}
        f = lambda k: float(item.get(k) or 0)
        return {"ok": True, "total": f("total_balance"),
                "granted": f("granted_balance"), "topped": f("topped_up_balance"),
                "currency": str(item.get("currency") or "CNY"),
                "available": bool(data.get("is_available"))}
    except urllib.error.HTTPError as e:
        # 错误体里可能回显请求信息，截断，别把东西刷进日志
        return {"ok": False, "error": f"HTTP {e.code}"}
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {str(e)[:80]}"}


def save_balance(db_path: str, bal: dict, ts: float | None = None) -> None:
    """存一条余额快照。失败吞掉。"""
    if not db_path or not bal.get("ok"):
        return
    try:
        init_db(db_path)
        con = sqlite3.connect(db_path, timeout=5)
        try:
            con.execute(
                "INSERT INTO balance_snapshot(ts,total,granted,topped,currency) "
                "VALUES(?,?,?,?,?)",
                (ts if ts is not None else time.time(), bal["total"],
                 bal.get("granted", 0), bal.get("topped", 0),
                 bal.get("currency", "CNY")))
            con.commit()
        finally:
            con.close()
    except Exception as e:
        print(f"  [bill] 余额快照失败：{type(e).__name__}: {e}")


def reconcile(db_path: str, t0: float | None = None, base_url: str = "",
              api_key: str = "", cfg=None, now: float | None = None) -> dict:
    """拉余额 + 和区间起点前的快照比对，给出官方实扣。

    t0 是账单区间起点：拿它之前最近的一条快照当基线，这样「实扣」和本地
    估算覆盖同一段时间。找不到基线就退到最早一条快照，并在 since 里告诉
    界面真实起点；一条都没有就只报余额，delta 留空。
    """
    if cfg is not None and not bool(cfg.get("billing.balance_check", True)):
        return {"ok": False, "disabled": True, "error": "对账关着"}
    cur = fetch_balance(base_url, api_key)
    if not cur.get("ok"):
        return cur
    now = now if now is not None else time.time()
    save_balance(db_path, cur, now)
    out = dict(cur)
    out.update({"delta": None, "since": None})
    if not db_path:
        return out
    try:
        con = sqlite3.connect(db_path, timeout=5)
        try:
            # 排除刚写的那条，不然 delta 永远是 0
            row = None
            if t0 is not None:
                row = con.execute(
                    "SELECT ts,total FROM balance_snapshot "
                    "WHERE ts < ? AND ts <= ? ORDER BY ts DESC LIMIT 1",
                    (now - 1, t0 + 60)).fetchone()
            if row is None:
                row = con.execute(
                    "SELECT ts,total FROM balance_snapshot "
                    "WHERE ts < ? ORDER BY ts ASC LIMIT 1", (now - 1,)).fetchone()
            if row:
                out["delta"] = round(float(row[1] or 0) - cur["total"], 4)
                out["since"] = float(row[0])
        finally:
            con.close()
    except Exception as e:
        print(f"  [bill] 余额对账失败：{type(e).__name__}: {e}")
    return out


def summary(db_path: str, days: float = 0, gid: str | None = None,
            t0: float | None = None, t1: float | None = None,
            hours: tuple[int, int] | None = None) -> dict:
    """按用途汇总。days=0 表示全部；gid=None 表示所有群。"""
    empty = {"total": 0, "fresh": 0, "cached": 0, "out": 0, "cost": 0.0,
             "by_tag": [], "by_day": [], "by_peak": [], "by_hour": []}
    if not db_path:
        return empty
    try:
        con = sqlite3.connect(db_path, timeout=5)
        try:
            where, args = [], []
            if days > 0 and t0 is None:
                t0 = time.time() - days * 86400
            if t0 is not None:
                where.append("ts >= ?")
                args.append(float(t0))
            if t1 is not None:
                where.append("ts < ?")
                args.append(float(t1))
            if hours:
                h = "CAST(strftime('%H', ts, 'unixepoch', 'localtime') AS INTEGER)"
                where.append(h + " >= ?")
                args.append(int(hours[0]))
                where.append(h + " < ?")
                args.append(int(hours[1]))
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
                "SELECT date(ts,'unixepoch','localtime') d,COALESCE(SUM(fresh)+SUM(cached),0),"
                "COALESCE(SUM(out),0),COALESCE(SUM(cost),0) "
                "FROM token_usage" + w + " GROUP BY d ORDER BY d DESC LIMIT 10",
                args).fetchall()
            peak_rows = con.execute(
                "SELECT peak,COUNT(*),COALESCE(SUM(fresh)+SUM(cached),0),"
                "COALESCE(SUM(out),0),COALESCE(SUM(cost),0) "
                "FROM token_usage" + w + " GROUP BY peak", args).fetchall()
            seg = ("CASE WHEN CAST(strftime('%H', ts, 'unixepoch', 'localtime') AS INTEGER) < 6 THEN 0 "
                   "WHEN CAST(strftime('%H', ts, 'unixepoch', 'localtime') AS INTEGER) < 12 THEN 1 "
                   "WHEN CAST(strftime('%H', ts, 'unixepoch', 'localtime') AS INTEGER) < 18 THEN 2 "
                   "ELSE 3 END")
            hour_rows = con.execute(
                f"SELECT {seg} seg,COUNT(*),COALESCE(SUM(fresh)+SUM(cached),0),"
                "COALESCE(SUM(out),0),COALESCE(SUM(cost),0) "
                "FROM token_usage" + w + " GROUP BY seg", args).fetchall()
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
                       for d, i, o, c in days_rows],
            "by_peak": [{"peak": int(p), "label": "高峰" if p else "空闲",
                         "n": n, "in": i, "out": o, "cost": c}
                        for p, n, i, o, c in peak_rows],
            "by_hour": [{"seg": int(s), "label": HOUR_SEGS.get(int(s), "?"),
                         "n": n, "in": i, "out": o, "cost": c}
                        for s, n, i, o, c in sorted(hour_rows)]}
